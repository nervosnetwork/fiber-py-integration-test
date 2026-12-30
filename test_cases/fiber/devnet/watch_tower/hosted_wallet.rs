//! Application-side wallet for the hosted Watchtower devnet regression.
use std::{
    collections::HashMap,
    fs,
    io::{self, BufRead, Write},
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use anyhow::{ensure, Context, Result};
use ckb_types::{
    core::ScriptHashType,
    packed::{CellDep, CellInput, CellOutput, OutPoint, OutPointVec, Script, Transaction},
    prelude::*,
};
use clap::Parser;
use fiber_json_types::{
    CreatePreimageParams, OpenChannelWithExternalFundingParams, SubscriptionEvent,
    WatchtowerSigningStatus,
};
use fiber_lsp_sdk::{
    ChainVerifier, ChannelKeyId, HostedSession, HostedSessionState, OnchainSpendAuthorization,
    OpeningNetwork, ProcessOutcome, RootKey, RootSigner, SignerError, SubmitParams, VerifiedCell,
};
use fiber_lsp_sdk_agent::{
    Agent, AgentConfig, DevChain, FiberRpc, FileSignerStore, FixtureAuthorization, HttpFiberRpc,
};
use fiber_types::{ChannelFeatures, Hash256};
use serde::{de::DeserializeOwned, Deserialize};
use serde_json::{json, Value};

#[derive(Parser)]
struct Args {
    #[arg(long)]
    rpc: String,
    #[arg(long)]
    ckb_rpc: String,
    #[arg(long)]
    operator_token_file: PathBuf,
    #[arg(long)]
    lsp_node_id: String,
    #[arg(long)]
    store: PathBuf,
    #[arg(long, default_value = "source/contract/fiber")]
    contracts_dir: PathBuf,
}

#[derive(Deserialize)]
struct NetworkConfig {
    funding_lock: ckb_jsonrpc_types::Script,
    commitment_lock: ckb_jsonrpc_types::Script,
    funding_deps: Vec<ckb_jsonrpc_types::CellDep>,
    settlement_deps: Vec<ckb_jsonrpc_types::CellDep>,
    udt: Option<SimpleUdt>,
    epoch_duration_ms: Option<u64>,
}

#[derive(Deserialize)]
struct SimpleUdt {
    script: ckb_jsonrpc_types::Script,
    dep: ckb_jsonrpc_types::CellDep,
}

#[derive(Clone)]
struct TrustedChain {
    delegate: DevChain,
    ckb_rpc: String,
    client: reqwest::Client,
    funding_deps: Vec<CellDep>,
    settlement_deps: Vec<CellDep>,
    udt: Option<Script>,
}

impl TrustedChain {
    async fn call(&self, method: &str, params: Value) -> Result<Value> {
        let reply: Value = self
            .client
            .post(&self.ckb_rpc)
            .json(&json!({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))
            .send()
            .await?
            .error_for_status()?
            .json()
            .await?;
        ensure!(
            reply.get("error").is_none(),
            "CKB {method}: {}",
            reply["error"]
        );
        Ok(reply["result"].clone())
    }

    async fn check_contract(
        &self,
        dep: &CellDep,
        script: Option<&Script>,
        binary: &Path,
    ) -> Result<()> {
        ensure!(dep.dep_type() == 0u8.into(), "expected a code dependency");
        let cell = self.live_cell(&dep.out_point()).await?;
        ensure!(
            cell.data == fs::read(binary)?,
            "unexpected deployed contract: {}",
            binary.display()
        );
        if let Some(script) = script {
            let code_hash = match ScriptHashType::try_from(script.hash_type())? {
                ScriptHashType::Type => cell
                    .output
                    .type_()
                    .to_opt()
                    .context("missing contract Type ID")?
                    .calc_script_hash(),
                ScriptHashType::Data2 => CellOutput::calc_data_hash(&cell.data),
                _ => anyhow::bail!("unexpected hash type for the trusted script"),
            };
            ensure!(
                script.code_hash() == code_hash,
                "deployed code hash mismatch"
            );
        }
        Ok(())
    }

    async fn check_wallet_dep(&self, destination: &Script) -> Result<()> {
        let group = self
            .settlement_deps
            .last()
            .context("missing wallet dep-group")?;
        ensure!(group.dep_type() == 1u8.into(), "expected wallet dep-group");
        let group = self.live_cell(&group.out_point()).await?;
        let points = OutPointVec::from_slice(&group.data)?;
        for point in points {
            let cell = self.live_cell(&point).await?;
            if cell.output.type_().to_opt().is_some_and(|type_script| {
                type_script.calc_script_hash() == destination.code_hash()
                    && destination.hash_type() == ckb_types::core::ScriptHashType::Type.into()
            }) {
                return Ok(());
            }
        }
        anyhow::bail!("wallet lock is absent from the trusted dep-group");
    }

    async fn committed_tx(&self, tx_hash: &ckb_types::packed::Byte32) -> Result<Transaction> {
        let hash: ckb_types::H256 = tx_hash.unpack();
        let result = self.call("get_transaction", json!([hash])).await?;
        ensure!(
            result["tx_status"]["status"] == "committed",
            "commitment is not confirmed"
        );
        let header = self
            .call("get_header", json!([result["tx_status"]["block_hash"]]))
            .await?;
        let canonical = self
            .call("get_header_by_number", json!([header["number"]]))
            .await?;
        ensure!(
            canonical["hash"].is_string() && canonical["hash"] == header["hash"],
            "commitment is outside the canonical chain"
        );
        let tx: ckb_jsonrpc_types::TransactionView =
            serde_json::from_value(result["transaction"].clone())?;
        let packed: Transaction = tx.inner.into();
        ensure!(
            tx.hash == hash && packed.calc_tx_hash() == *tx_hash,
            "CKB returned a different commitment transaction"
        );
        Ok(packed)
    }

    async fn confirmed_commitment(&self, outpoint: &OutPoint) -> Result<Transaction> {
        ensure!(
            outpoint.index() == 0u32.pack(),
            "expected the commitment output"
        );
        let mut packed = self.committed_tx(&outpoint.tx_hash()).await?;
        // A fixture cap bounds RPC work. Longer histories fail closed.
        for _ in 0..128 {
            let output = packed
                .raw()
                .outputs()
                .get(0)
                .context("missing commitment output")?;
            let args = output.lock().args().raw_data();
            ensure!(
                args.len() == ChannelFeatures::LOCK_ARGS_LEN,
                "invalid V2 commitment args"
            );
            ChannelFeatures::from_bits(args[57]).map_err(anyhow::Error::msg)?;
            match args[56] {
                0 => {
                    ensure!(
                        packed.raw().cell_deps().into_iter().collect::<Vec<_>>()
                            == self.funding_deps,
                        "commitment dependencies differ from the approved funding dependencies"
                    );
                    return Ok(packed);
                }
                1 => {
                    let parent = packed
                        .raw()
                        .inputs()
                        .get(0)
                        .context("missing ancestor")?
                        .previous_output();
                    ensure!(
                        parent.index() == 0u32.pack(),
                        "ancestor must be output zero"
                    );
                    let previous_tx = self.committed_tx(&parent.tx_hash()).await?;
                    let previous = previous_tx
                        .raw()
                        .outputs()
                        .get(0)
                        .context("missing ancestor output")?;
                    let previous_args = previous.lock().args().raw_data();
                    ensure!(
                        output.lock().code_hash() == previous.lock().code_hash()
                            && output.lock().hash_type() == previous.lock().hash_type()
                            && output.type_() == previous.type_()
                            && args.len() == previous_args.len()
                            && args[57..] == previous_args[57..]
                            && args[..36] == previous_args[..36],
                        "not a commitment descendant"
                    );
                    packed = previous_tx;
                }
                flag => anyhow::bail!("unexpected commitment state flag: {flag}"),
            }
        }
        anyhow::bail!("commitment ancestry exceeds fixture limit")
    }
}

#[async_trait::async_trait]
impl ChainVerifier for TrustedChain {
    async fn live_cell(&self, outpoint: &OutPoint) -> Result<VerifiedCell, SignerError> {
        self.delegate.live_cell(outpoint).await
    }

    async fn verify_commitment_lineage(
        &self,
        source: Hash256,
        outpoint: &OutPoint,
    ) -> Result<(), SignerError> {
        let commitment = self
            .confirmed_commitment(outpoint)
            .await
            .map_err(|error| SignerError::InvalidContent(format!("independent CKB: {error:#}")))?;
        if !commitment_matches(&commitment, source) {
            return Err(SignerError::InvalidContent(
                "commitment does not match the wallet recovery record".into(),
            ));
        }
        Ok(())
    }

    async fn verify_maturity(&self, inputs: &[CellInput]) -> Result<(), SignerError> {
        self.delegate.verify_maturity(inputs).await
    }

    async fn median_time_ms(&self) -> Result<u64, SignerError> {
        self.delegate.median_time_ms().await
    }
}

#[derive(Deserialize)]
struct Preimage {
    channel_id: Hash256,
    payment_hash: Hash256,
    preimage: Hash256,
}

fn default_true() -> bool {
    true
}

#[derive(Deserialize)]
struct Claim {
    channel_id: Hash256,
    request_id: Hash256,
    transaction: ckb_jsonrpc_types::Transaction,
    destination: ckb_jsonrpc_types::Script,
    funding_input: Option<ckb_jsonrpc_types::OutPoint>,
    max_fee: u64,
    #[serde(default = "default_true")]
    submit: bool,
}

struct Wallet {
    args: Args,
    secret: [u8; 32],
    rpc: HttpFiberRpc,
    agent: Option<Agent<HttpFiberRpc, FileSignerStore>>,
    session_state: Option<(String, HashMap<Hash256, ChannelKeyId>)>,
    chain: Option<(OpeningNetwork, TrustedChain)>,
}

impl Wallet {
    async fn new(args: Args) -> Result<Self> {
        fs::create_dir_all(&args.store)?;
        // Give the upstream lifecycle agent this fixture's own wallet identity.
        let created = RootSigner::create_random(FileSignerStore::open(&args.store)?).await?;
        let secret = created.root_key_backup.expose_secret();
        drop(created.root_signer);
        fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(args.store.join("root.key"))?
            .write_all(&secret)?;
        let operator = fs::read_to_string(&args.operator_token_file)?;
        let rpc = HttpFiberRpc::new(&args.rpc, operator.trim().to_owned())?;
        let public_key: ckb_jsonrpc_types::JsonBytes = serde_json::from_value(json!(format!(
            "0x{}",
            args.lsp_node_id.trim_start_matches("0x")
        )))?;
        let agent = Agent::open(
            rpc.clone(),
            AgentConfig {
                store_dir: args.store.clone(),
                status_file: None,
                lsp_node_id: fiber_types::Pubkey::from_slice(public_key.as_bytes())?,
            },
        )
        .await?;
        Ok(Self {
            args,
            secret,
            rpc,
            agent: Some(agent),
            session_state: None,
            chain: None,
        })
    }

    async fn configure(&mut self, config: NetworkConfig) -> Result<()> {
        let mut chain = TrustedChain {
            delegate: DevChain::new(&self.args.ckb_rpc)?,
            ckb_rpc: self.args.ckb_rpc.clone(),
            client: reqwest::Client::builder()
                .no_proxy()
                .timeout(Duration::from_secs(10))
                .build()?,
            funding_deps: config.funding_deps.into_iter().map(Into::into).collect(),
            settlement_deps: config.settlement_deps.into_iter().map(Into::into).collect(),
            udt: None,
        };
        ensure!(
            chain.funding_deps.len() == 2
                && chain.settlement_deps.len() == 3
                && chain.funding_deps[1] == chain.settlement_deps[1],
            "expected base funding and settlement dependencies"
        );
        let funding_lock: Script = config.funding_lock.into();
        let commitment_lock: Script = config.commitment_lock.into();
        for (dep, script, name) in [
            (&chain.funding_deps[0], Some(&funding_lock), "funding-lock"),
            (
                &chain.settlement_deps[0],
                Some(&commitment_lock),
                "commitment-lock",
            ),
            (&chain.funding_deps[1], None, "auth"),
        ] {
            chain
                .check_contract(dep, script, &self.args.contracts_dir.join(name))
                .await?;
        }
        if let Some(udt) = config.udt {
            let dep = udt.dep.into();
            let script: Script = udt.script.into();
            ensure!(
                script.hash_type() == ScriptHashType::Data2.into(),
                "expected a data2 Simple UDT"
            );
            chain
                .check_contract(
                    &dep,
                    Some(&script),
                    &self.args.contracts_dir.join("simple_udt"),
                )
                .await?;
            chain.funding_deps.push(dep.clone());
            // FNN adds the type script dep to the template before the wallet adds secp256k1.
            chain.settlement_deps.insert(2, dep);
            chain.udt = Some(script);
        }
        let network = OpeningNetwork {
            funding_lock,
            commitment_lock,
            commitment_cell_deps: chain.funding_deps.len(),
            epoch_duration_ms: config.epoch_duration_ms.unwrap_or(2_000),
            minimum_shutdown_fee: 100_000_000,
        };
        self.chain = Some((network, chain));
        Ok(())
    }

    async fn run(&mut self, value: Value) -> Result<Value> {
        let operation = value["operation"].as_str().context("missing operation")?;
        if operation == "configure" {
            self.configure(serde_json::from_value(value.clone())?)
                .await?;
            return Ok(Value::Null);
        }
        if operation == "claim" {
            return self.claim(serde_json::from_value(value.clone())?).await;
        }
        let agent = self
            .agent
            .as_mut()
            .context("wallet claim already started")?;
        match operation {
            "initialize" => {
                agent.initialize().await?;
                let material = agent.prepare_channel().await?;
                Ok(json!({
                    "tenant_token": agent.tenant_token()?,
                    "tenant_id": agent.tenant_id().as_str(),
                    "channel_open_signer_material": fiber_lsp_sdk::json::open_material_to_rpc(&material)
                }))
            }
            "open" => {
                let params: OpenChannelWithExternalFundingParams = field(&value, "params")?;
                let (network, chain) = self.chain.as_ref().context("wallet is not configured")?;
                ensure!(
                    params.funding_udt_type_script.clone().map(Into::into) == chain.udt,
                    "channel asset differs from the trusted wallet configuration"
                );
                let opened = agent
                    .open_tenant_channel(params, network, &self.args.ckb_rpc)
                    .await?;
                agent
                    .wait_for_opening_commitment(opened.channel_id.into())
                    .await?;
                Ok(serde_json::to_value(opened)?)
            }
            "poll" => {
                let channel_id = field(&value, "channel_id")?;
                let status = self
                    .rpc
                    .get_channel_signing_status(&agent.tenant_token()?, channel_id)
                    .await?;
                agent
                    .handle_event(SubscriptionEvent::ChannelSigning(Box::new(status)))
                    .await?;
                Ok(Value::Null)
            }
            "authorize_invoice" | "authorize_payment" | "authorize_fulfillment" => {
                let mut authorization = value.clone();
                authorization["type"] = json!(match operation {
                    "authorize_invoice" => "Invoice",
                    "authorize_payment" => "Payment",
                    _ => "Fulfillment",
                });
                let authorization: FixtureAuthorization = serde_json::from_value(authorization)?;
                agent.authorize(authorization).await?;
                Ok(Value::Null)
            }
            "release_preimage" | "authorize_preimage_release_only" => {
                let request: Preimage = serde_json::from_value(value.clone())?;
                let (_, chain) = self.chain.as_ref().context("wallet is not configured")?;
                let signer = agent
                    .open_channel(
                        agent
                            .binding(request.channel_id)
                            .context("unknown channel")?,
                    )
                    .await?;
                signer
                    .authorize_preimage_release(
                        request.payment_hash,
                        request.preimage,
                        now_ms()?,
                        chain,
                    )
                    .await?;
                if operation == "release_preimage" {
                    self.rpc
                        .create_preimage(
                            &agent.tenant_token()?,
                            CreatePreimageParams {
                                payment_hash: request.payment_hash.into(),
                                preimage: request.preimage.into(),
                            },
                        )
                        .await?;
                }
                Ok(Value::Null)
            }
            "recovery_commitments" => {
                let channel_id = field(&value, "channel_id")?;
                let signer = agent
                    .open_channel(agent.binding(channel_id).context("unknown channel")?)
                    .await?;
                let records = signer
                    .recovery_records()
                    .await?
                    .into_iter()
                    .map(|record| {
                        let args = record
                            .transaction
                            .raw()
                            .outputs()
                            .get(0)
                            .context("missing commitment output in recovery record")?
                            .lock()
                            .args()
                            .raw_data();
                        ensure!(args.len() >= 20, "recovery commitment args too short");
                        let prefix: String =
                            args[..20].iter().map(|b| format!("{b:02x}")).collect();
                        Ok(json!({
                            "for_remote": record.reference.for_remote,
                            "version": record.reference.version,
                            "tx_hash": format!("{:#x}", record.reference.tx_hash),
                            "lock_args_prefix_20": format!("0x{prefix}"),
                        }))
                    })
                    .collect::<Result<Vec<_>>>()?;
                Ok(Value::Array(records))
            }
            _ => anyhow::bail!("unknown wallet operation {operation}"),
        }
    }

    async fn claim(&mut self, claim: Claim) -> Result<Value> {
        let (token, key_id) = match self.session_state.as_ref() {
            Some((token, bindings)) => {
                let key_id = bindings
                    .get(&claim.channel_id)
                    .copied()
                    .context("unknown channel")?;
                (token.clone(), key_id)
            }
            None => {
                let agent = self
                    .agent
                    .as_ref()
                    .context("wallet claim already started")?;
                let key_id = agent.binding(claim.channel_id).context("unknown channel")?;
                let token = agent.tenant_token()?;
                drop(self.agent.take());
                self.session_state =
                    Some((token.clone(), HashMap::from([(claim.channel_id, key_id)])));
                (token, key_id)
            }
        };
        // Only one owner has the wallet store open while the SDK updates its signer state.
        let root = RootSigner::open(
            RootKey::import(self.secret)?,
            FileSignerStore::open(&self.args.store)?,
        )
        .await?;
        let session = HostedSession::new(root).with_state(HostedSessionState {
            tenant_token: Some(token.clone()),
            bindings: HashMap::from([(claim.channel_id, key_id)]),
            ..Default::default()
        });
        let (_, chain) = self.chain.as_ref().context("wallet is not configured")?;
        let status = self
            .rpc
            .get_watchtower_signing_status(&token, claim.channel_id.into())
            .await?
            .status;
        let WatchtowerSigningStatus::ExternalFundingRequired { request_id, .. } = status else {
            anyhow::bail!("no external funding request");
        };
        ensure!(
            Hash256::from(request_id) == claim.request_id,
            "request changed"
        );
        let tx: Transaction = claim.transaction.clone().into();
        let inputs: Vec<_> = tx.raw().inputs().into_iter().collect();
        ensure!(!inputs.is_empty(), "expected the commitment input");
        let destination: Script = claim.destination.into();
        let commitment_input = inputs[0].previous_output();
        let commitment = chain.live_cell(&commitment_input).await?;
        ensure!(
            commitment.output.type_().to_opt() == chain.udt,
            "commitment asset differs from the trusted wallet configuration"
        );
        let commitment_capacity: u64 = commitment.output.capacity().unpack();
        let (input_capacity, additional_inputs, cell_deps) =
            if let Some(funding_input) = claim.funding_input {
                let funding_input: OutPoint = funding_input.into();
                ensure!(
                    inputs.len() == 2 && inputs[1].previous_output() == funding_input,
                    "expected the approved wallet input"
                );
                chain.check_wallet_dep(&destination).await?;
                let reserve = chain.live_cell(&funding_input).await?;
                ensure!(
                    reserve.output.lock() == destination,
                    "wallet input lock mismatch"
                );
                ensure!(
                    reserve.output.type_().is_none() && reserve.data.is_empty(),
                    "wallet input is not plain CKB"
                );
                let input_capacity = commitment_capacity
                    .checked_add(reserve.output.capacity().unpack())
                    .context("input capacity overflow")?;
                (
                    input_capacity,
                    vec![funding_input],
                    chain.settlement_deps.clone(),
                )
            } else {
                ensure!(
                    inputs.len() == 1,
                    "expected a single-input self-funded settlement"
                );
                let mut cell_deps = chain.settlement_deps.clone();
                cell_deps.pop().context("missing wallet dep-group")?;
                (commitment_capacity, Vec::new(), cell_deps)
            };
        let fee = tx
            .raw()
            .outputs()
            .into_iter()
            .try_fold(input_capacity, |sum, output| {
                sum.checked_sub(output.capacity().unpack())
                    .context("negative transaction fee")
            })?;
        ensure!(
            fee > 0 && fee <= claim.max_fee,
            "fee exceeds wallet authorization"
        );
        let signer = session.open_channel(key_id).await?;
        let confirmed = chain.confirmed_commitment(&commitment_input).await?;
        let source = signer
            .recovery_records()
            .await?
            .into_iter()
            .find(|record| commitment_matches(&confirmed, record.reference.tx_hash))
            .context("commitment is missing from the wallet recovery records")?;
        let for_remote = source.reference.for_remote;
        let authorization = OnchainSpendAuthorization {
            source: source.reference,
            destination,
            fee_sponsor_lock: None,
            fee,
            additional_inputs,
            cell_deps,
        };
        let ProcessOutcome::NeedConfirmation(pending) = session
            .handle_external_funding_watchtower_status(
                claim.channel_id,
                status,
                claim.transaction,
                authorization,
                chain,
                now_ms()?,
            )
            .await?
        else {
            anyhow::bail!("watchtower request was not prepared");
        };
        let SubmitParams::Watchtower(params) = session
            .confirm_external_funding_onchain(pending, chain, now_ms()?)
            .await?
        else {
            anyhow::bail!("SDK returned the wrong signature type");
        };
        let submitted: Transaction = params.signed_transaction.clone().into();
        let submit_params = serde_json::to_value(&params)?;
        let signature = submit_params["signature"].clone();
        let result = if claim.submit {
            serde_json::to_value(self.rpc.submit_watchtower_signature(&token, params).await?)?
        } else {
            Value::Null
        };
        Ok(json!({
            "status": result,
            "signature": signature,
            "tx_hash": format!("{:#x}", Hash256::from(submitted.calc_tx_hash())),
            "submit_params": submit_params,
            "for_remote": for_remote,
        }))
    }
}

fn commitment_matches(transaction: &Transaction, source: Hash256) -> bool {
    // Fiber signs the template before adding its funding dependencies for broadcast.
    Hash256::from(transaction.calc_tx_hash()) == source
        || Hash256::from(fiber_lsp_sdk::compute_tx_message(
            &transaction.clone().into_view(),
        )) == source
}

fn field<T: DeserializeOwned>(value: &Value, name: &str) -> Result<T> {
    serde_json::from_value(value[name].clone()).with_context(|| format!("invalid {name}"))
}

fn now_ms() -> Result<u64> {
    Ok(SystemTime::now()
        .duration_since(UNIX_EPOCH)?
        .as_millis()
        .try_into()?)
}

#[tokio::main]
async fn main() -> Result<()> {
    let mut wallet = Wallet::new(Args::parse()).await?;
    let mut stdout = io::stdout().lock();
    for line in io::stdin().lock().lines() {
        let parsed = serde_json::from_str(&line?).context("decode wallet command")?;
        let response = match wallet.run(parsed).await {
            Ok(result) => json!({"result": result}),
            Err(error) => json!({"error": format!("{error:#}")}),
        };
        writeln!(stdout, "{response}")?;
        stdout.flush()?;
    }
    Ok(())
}
