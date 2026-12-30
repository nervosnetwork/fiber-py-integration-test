//! Deterministic V2 channel and settlement transaction builder for standalone Watchtower tests.
use std::io::{self, Read};

use anyhow::{bail, ensure, Context, Result};
use ckb_hash::blake2b_256;
use ckb_types::{
    packed::{Bytes, BytesVecBuilder, Transaction},
    prelude::*,
};
use clap::{Parser, Subcommand};
use fiber_json_types::{
    CreateWatchChannelParams, SettlementData as JsonSettlementData,
    SettlementTlc as JsonSettlementTlc, SubmitWatchtowerSignatureParams, TLCId as JsonTlcId,
};
use fiber_types::{
    channel_v2_validation::XUDT_COMPATIBLE_WITNESS,
    watchtower::{blake160, settlement_data_witness},
    ChannelFeatures, Hash256, HashAlgorithm, Pubkey, SettlementData, SettlementTlc, TLCId,
};
use musig2::{
    aggregate_partial_signatures, secp::Point, sign_partial, AggNonce, CompactSignature,
    KeyAggContext, PartialSignature, SecNonceBuilder,
};
use secp256k1::{
    schnorr::Signature as SchnorrSignature, Message, SecretKey, XOnlyPublicKey, SECP256K1,
};
use serde::Deserialize;
use serde_json::json;

const V2_TLC_ENTRY_LEN: usize = 97;
const BALANCE_SLOTS_LEN: usize = 72;

#[derive(Parser)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Derive deterministic V2 funding/commitment locks and create_watch_channel params.
    DeriveChannel,
    /// Sign a commitment transaction spending a sorted 2-of-2 funding-lock output (112B witness).
    SignFundingSpend,
    /// Sign a single-unlock settlement transaction with a recoverable secp256k1 signature.
    SignSettlement,
}

#[derive(Deserialize)]
struct TlcSpec {
    tlc_id_kind: String,
    tlc_id: u64,
    hash_algorithm: String,
    payment_amount: u128,
    payment_hash: Hash256,
    expiry_ms: u64,
}

#[derive(Deserialize)]
struct DeriveChannelInput {
    seed: u8,
    channel_id: Hash256,
    funding_lock_template: ckb_jsonrpc_types::Script,
    commitment_lock_template: ckb_jsonrpc_types::Script,
    delay_epoch: u64,
    commitment_number: u64,
    for_remote: bool,
    local_amount: u128,
    remote_amount: u128,
    #[serde(default)]
    tlcs: Vec<TlcSpec>,
    funding_udt_type_script: Option<ckb_jsonrpc_types::Script>,
}

fn default_true() -> bool {
    true
}

#[derive(Deserialize)]
struct SignFundingSpendInput {
    local_funding_sk: String,
    remote_funding_sk: String,
    transaction: ckb_jsonrpc_types::Transaction,
    #[serde(default = "default_true")]
    sort_keys: bool,
}

#[derive(Deserialize)]
struct SignSettlementInput {
    secret_key: String,
    transaction: ckb_jsonrpc_types::Transaction,
    channel_id: Option<Hash256>,
    request_id: Option<Hash256>,
}

fn derive_secret(seed: u8, label: &str) -> Result<SecretKey> {
    let mut material = vec![seed];
    material.extend_from_slice(label.as_bytes());
    let digest = blake2b_256(&material);
    Ok(SecretKey::from_byte_array(&digest)?)
}

fn pubkey_of(sk: &SecretKey) -> Pubkey {
    Pubkey(sk.public_key(SECP256K1).serialize())
}

fn to_hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn parse_secret(hex_str: &str) -> Result<SecretKey> {
    let stripped = hex_str.trim().trim_start_matches("0x");
    ensure!(stripped.len() == 64, "expected 32-byte hex secret key");
    let mut out = [0u8; 32];
    for (idx, slot) in out.iter_mut().enumerate() {
        *slot = u8::from_str_radix(&stripped[idx * 2..idx * 2 + 2], 16)
            .with_context(|| format!("invalid hex byte at {idx}"))?;
    }
    Ok(SecretKey::from_byte_array(&out)?)
}

fn xonly_agg_pubkey(keys: [Pubkey; 2]) -> Result<[u8; 32]> {
    let ctx = KeyAggContext::new(keys).map_err(|e| anyhow::anyhow!("musig2 key agg: {e}"))?;
    let point: Point = ctx.aggregated_pubkey();
    Ok(point.serialize_xonly())
}

fn derive_channel(input: DeriveChannelInput) -> Result<serde_json::Value> {
    let local_funding_sk = derive_secret(input.seed, "local_funding")?;
    let remote_funding_sk = derive_secret(input.seed, "remote_funding")?;
    let local_settlement_sk = derive_secret(input.seed, "local_settlement")?;
    let remote_settlement_sk = derive_secret(input.seed, "remote_settlement")?;

    let local_funding_pk = pubkey_of(&local_funding_sk);
    let remote_funding_pk = pubkey_of(&remote_funding_sk);
    let local_settlement_pk = pubkey_of(&local_settlement_sk);
    let remote_settlement_pk = pubkey_of(&remote_settlement_sk);

    // funding-lock uses sorted [local_funding, remote_funding] (watchtower/store.rs:247).
    let mut sorted_funding = [local_funding_pk, remote_funding_pk];
    sorted_funding.sort();
    let funding_pkh = blake160(&xonly_agg_pubkey(sorted_funding)?);
    let mut funding_lock = input.funding_lock_template;
    funding_lock.args = ckb_jsonrpc_types::JsonBytes::from_vec(funding_pkh.to_vec());

    // commitment-lock per channel_v2_validation.rs:360-382:
    // for_remote = false aggregates [remote_funding, local_funding];
    // for_remote = true aggregates [local_funding, remote_funding].
    let commitment_keys = if input.for_remote {
        [local_funding_pk, remote_funding_pk]
    } else {
        [remote_funding_pk, local_funding_pk]
    };
    let commitment_pkh = blake160(&xonly_agg_pubkey(commitment_keys)?);

    let mut tlcs = Vec::with_capacity(input.tlcs.len());
    let mut json_tlcs = Vec::with_capacity(input.tlcs.len());
    for (idx, spec) in input.tlcs.iter().enumerate() {
        let tlc_local_sk = derive_secret(input.seed, &format!("tlc_local_{idx}"))?;
        let tlc_remote_sk = derive_secret(input.seed, &format!("tlc_remote_{idx}"))?;
        let tlc_local_pk = pubkey_of(&tlc_local_sk);
        let tlc_remote_pk = pubkey_of(&tlc_remote_sk);
        let (tlc_id, json_tlc_id) = match spec.tlc_id_kind.as_str() {
            "offered" => (TLCId::Offered(spec.tlc_id), JsonTlcId::Offered(spec.tlc_id)),
            "received" => (
                TLCId::Received(spec.tlc_id),
                JsonTlcId::Received(spec.tlc_id),
            ),
            other => bail!("unknown tlc_id_kind: {other}"),
        };
        let hash_algorithm = match spec.hash_algorithm.as_str() {
            "ckb_hash" => HashAlgorithm::CkbHash,
            "sha256" => HashAlgorithm::Sha256,
            other => bail!("unknown hash_algorithm: {other}"),
        };
        tlcs.push(SettlementTlc {
            tlc_id,
            hash_algorithm,
            payment_amount: spec.payment_amount,
            payment_hash: spec.payment_hash,
            expiry: spec.expiry_ms,
            local_key: None,
            local_key_pubkey: Some(tlc_local_pk),
            local_key_commitment_number: Some(0),
            remote_key: tlc_remote_pk,
        });
        json_tlcs.push(JsonSettlementTlc {
            tlc_id: json_tlc_id,
            hash_algorithm: hash_algorithm.into(),
            payment_amount: spec.payment_amount,
            payment_hash: spec.payment_hash.into(),
            expiry: spec.expiry_ms,
            local_key: None,
            local_key_pubkey: Some(tlc_local_pk.into()),
            local_key_commitment_number: Some(0),
            remote_key: tlc_remote_pk.into(),
        });
    }

    let settlement_data = SettlementData {
        local_amount: input.local_amount,
        remote_amount: input.remote_amount,
        tlcs,
    };
    let body = settlement_data_witness(
        &settlement_data,
        input.for_remote,
        local_settlement_pk,
        remote_settlement_pk,
    )
    .map_err(anyhow::Error::msg)?;
    let body_hash = blake160(&body);

    let mut commitment_args = Vec::with_capacity(ChannelFeatures::LOCK_ARGS_LEN);
    commitment_args.extend_from_slice(&commitment_pkh);
    commitment_args.extend_from_slice(&(input.delay_epoch | 0xa000_0000_0000_0000).to_le_bytes());
    commitment_args.extend_from_slice(&input.commitment_number.to_be_bytes());
    commitment_args.extend_from_slice(&body_hash);
    commitment_args.push(0x00);
    commitment_args.push(ChannelFeatures::V2.bits());
    ensure!(commitment_args.len() == ChannelFeatures::LOCK_ARGS_LEN);

    let mut commitment_lock = input.commitment_lock_template;
    commitment_lock.args = ckb_jsonrpc_types::JsonBytes::from_vec(commitment_args);

    let params = CreateWatchChannelParams {
        channel_id: input.channel_id.into(),
        funding_udt_type_script: input.funding_udt_type_script,
        local_settlement_key: None,
        local_settlement_key_pubkey: Some(local_settlement_pk.into()),
        remote_settlement_key: remote_settlement_pk.into(),
        local_funding_pubkey: local_funding_pk.into(),
        remote_funding_pubkey: remote_funding_pk.into(),
        settlement_data: JsonSettlementData {
            local_amount: input.local_amount,
            remote_amount: input.remote_amount,
            tlcs: json_tlcs,
        },
        channel_features: ChannelFeatures::V2.into(),
    };

    let local_pkh = blake160(&local_settlement_pk.0);
    let remote_pkh = blake160(&remote_settlement_pk.0);
    Ok(json!({
        "funding_lock": funding_lock,
        "commitment_lock": commitment_lock,
        "settlement_body_hex": format!("0x{}", to_hex(&body)),
        "create_watch_channel_params": params,
        "keys": {
            "local_funding_sk": to_hex(&local_funding_sk.secret_bytes()),
            "remote_funding_sk": to_hex(&remote_funding_sk.secret_bytes()),
            "local_settlement_sk": to_hex(&local_settlement_sk.secret_bytes()),
            "remote_settlement_sk": to_hex(&remote_settlement_sk.secret_bytes()),
            "local_funding_pk": to_hex(&local_funding_pk.0),
            "remote_funding_pk": to_hex(&remote_funding_pk.0),
            "local_settlement_pk": to_hex(&local_settlement_pk.0),
            "remote_settlement_pk": to_hex(&remote_settlement_pk.0),
            "local_settlement_pkh": format!("0x{}", to_hex(&local_pkh)),
            "remote_settlement_pkh": format!("0x{}", to_hex(&remote_pkh)),
        }
    }))
}

fn replace_witness_zero(tx: &Transaction, witness_zero: Vec<u8>) -> Transaction {
    let mut builder = BytesVecBuilder::default();
    let packed_w0: Bytes = witness_zero.pack();
    builder = builder.push(packed_w0);
    for witness in tx.witnesses().into_iter().skip(1) {
        builder = builder.push(witness);
    }
    tx.clone().as_builder().witnesses(builder.build()).build()
}

fn sign_funding_spend(input: SignFundingSpendInput) -> Result<serde_json::Value> {
    let local_sk = parse_secret(&input.local_funding_sk)?;
    let remote_sk = parse_secret(&input.remote_funding_sk)?;
    let mut pairs = [
        (pubkey_of(&local_sk), local_sk),
        (pubkey_of(&remote_sk), remote_sk),
    ];
    if input.sort_keys {
        pairs.sort_by_key(|(pk, _)| *pk);
    }
    let ctx = KeyAggContext::new([pairs[0].0, pairs[1].0])
        .map_err(|e| anyhow::anyhow!("musig2 key agg: {e}"))?;
    let packed: Transaction = input.transaction.into();
    let msg = fiber_types::compute_tx_message(&packed);

    let mut seed0 = Vec::with_capacity(33);
    seed0.extend_from_slice(&msg);
    seed0.push(0x01);
    let mut seed1 = Vec::with_capacity(33);
    seed1.extend_from_slice(&msg);
    seed1.push(0x02);
    let sec0 = SecNonceBuilder::new(blake2b_256(&seed0))
        .with_seckey(pairs[0].1)
        .with_message(&msg)
        .build();
    let sec1 = SecNonceBuilder::new(blake2b_256(&seed1))
        .with_seckey(pairs[1].1)
        .with_message(&msg)
        .build();
    let agg_nonce = AggNonce::sum([sec0.public_nonce(), sec1.public_nonce()]);
    let p0: PartialSignature = sign_partial(&ctx, pairs[0].1, sec0, &agg_nonce, msg)
        .map_err(|e| anyhow::anyhow!("musig2 partial 0: {e}"))?;
    let p1: PartialSignature = sign_partial(&ctx, pairs[1].1, sec1, &agg_nonce, msg)
        .map_err(|e| anyhow::anyhow!("musig2 partial 1: {e}"))?;
    let sig: CompactSignature = aggregate_partial_signatures(&ctx, &agg_nonce, [p0, p1], msg)
        .map_err(|e| anyhow::anyhow!("musig2 aggregate: {e}"))?;
    let sig_bytes = sig.serialize();

    let agg_point: Point = ctx.aggregated_pubkey();
    let xonly = agg_point.serialize_xonly();
    let xonly_pk = XOnlyPublicKey::from_byte_array(&xonly)?;
    let schnorr_sig = SchnorrSignature::from_byte_array(sig_bytes);
    SECP256K1
        .verify_schnorr(&schnorr_sig, &msg, &xonly_pk)
        .context("self-check schnorr verify failed")?;

    let mut witness = Vec::with_capacity(112);
    witness.extend_from_slice(&XUDT_COMPATIBLE_WITNESS);
    witness.extend_from_slice(&xonly);
    witness.extend_from_slice(&sig_bytes);
    let signed = replace_witness_zero(&packed, witness);
    let tx_hash = Hash256::from(signed.calc_tx_hash());
    let json_tx: ckb_jsonrpc_types::Transaction = signed.into();
    Ok(json!({
        "transaction": json_tx,
        "tx_hash": format!("{:#x}", tx_hash),
    }))
}

fn settlement_sig_range(witness: &[u8]) -> Result<(usize, usize)> {
    ensure!(witness.len() >= 18, "settlement witness too short");
    ensure!(
        witness[..16] == XUDT_COMPATIBLE_WITNESS,
        "missing XUDT_COMPATIBLE_WITNESS prefix"
    );
    let unlock_count = witness[16];
    let tlc_count = usize::from(witness[17]);
    ensure!(unlock_count == 1, "expected exactly 1 unlock entry");
    let unlock_offset = 18 + tlc_count * V2_TLC_ENTRY_LEN + BALANCE_SLOTS_LEN;
    ensure!(
        witness.len() >= unlock_offset + 67,
        "truncated settlement unlock"
    );
    let with_preimage = witness[unlock_offset + 1];
    let expected_len = match with_preimage {
        0 => unlock_offset + 67,
        1 => unlock_offset + 99,
        other => bail!("invalid with_preimage flag: {other}"),
    };
    ensure!(
        witness.len() == expected_len,
        "unexpected settlement witness length: {} != {}",
        witness.len(),
        expected_len
    );
    Ok((unlock_offset + 2, unlock_offset + 67))
}

fn sign_settlement(input: SignSettlementInput) -> Result<serde_json::Value> {
    let sk = parse_secret(&input.secret_key)?;
    let packed: Transaction = input.transaction.clone().into();
    let msg = fiber_types::compute_tx_message(&packed);
    let rec_sig = SECP256K1.sign_ecdsa_recoverable(&Message::from_digest(msg), &sk);
    let (rec_id, compact) = rec_sig.serialize_compact();
    let mut sig_bytes = [0u8; 65];
    sig_bytes[..64].copy_from_slice(&compact);
    sig_bytes[64] = i32::from(rec_id) as u8;

    let mut w0 = packed
        .witnesses()
        .get(0)
        .context("missing witnesses[0]")?
        .raw_data()
        .to_vec();
    let (sig_start, sig_end) = settlement_sig_range(&w0)?;
    w0[sig_start..sig_end].copy_from_slice(&sig_bytes);
    let spliced = replace_witness_zero(&packed, w0);
    let tx_hash = Hash256::from(spliced.calc_tx_hash());
    let spliced_json: ckb_jsonrpc_types::Transaction = spliced.into();

    let submit_params = match (input.channel_id, input.request_id) {
        (Some(channel_id), Some(request_id)) => {
            serde_json::to_value(SubmitWatchtowerSignatureParams {
                channel_id: channel_id.into(),
                request_id: request_id.into(),
                signature: sig_bytes.to_vec(),
                signed_transaction: input.transaction,
            })?
        }
        (None, None) => serde_json::Value::Null,
        _ => bail!("channel_id and request_id must either both be set or both omitted"),
    };

    Ok(json!({
        "signature": format!("0x{}", to_hex(&sig_bytes)),
        "tx_hash": format!("{:#x}", tx_hash),
        "signed_transaction": spliced_json,
        "submit_params": submit_params,
    }))
}

fn main() -> Result<()> {
    let cli = Cli::parse();
    let mut buf = String::new();
    io::stdin().read_to_string(&mut buf)?;
    let output = match cli.command {
        Command::DeriveChannel => derive_channel(serde_json::from_str(&buf)?)?,
        Command::SignFundingSpend => sign_funding_spend(serde_json::from_str(&buf)?)?,
        Command::SignSettlement => sign_settlement(serde_json::from_str(&buf)?)?,
    };
    println!("{output}");
    Ok(())
}
