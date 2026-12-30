"""托管 Watchtower 防止过早余额结算（0xFE/0xFF）与 SDK 签名守卫回归。

覆盖 WTPS-01、WTPS-02、WTPS-03、WTPS-04、WTPS-05、WTPS-06、WTPS-09、WTPS-11；
来源：Fiber PR #1851（e03cdb09c1）；评审文档见
reviews/lsp/watchtower-prevent-premature-party-settlement.md。
"""

from fractions import Fraction
import time

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH
from framework.ckb_rpc_proxy import CkbRpcProxy
from framework.cluster_clock import resolve_faketime_library
from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.helper.channel_settlement import ChannelSettlement
from framework.helper.channel_upgrade import pool_spend
from framework.helper.fiber_ops import calculate_payment_hash, wait_for_result
from framework.helper.settlement_witness import (
    CKB,
    SettlementWitness,
    assert_commitment_args,
    assert_commitment_args_prefix,
)
from test_cases.fiber.devnet.watch_tower._hosted_wallet import (
    HostedWallet,
    WatchtowerStatusProxy,
    fund_ckb_claim,
    fund_ckb_self_funded,
    rpc,
    sign_wallet_funding,
    start_hosted_public_node,
)
from test_cases.fiber.devnet.watch_tower._hosted_watchtower import (
    HostedWatchtowerTestBase,
    assert_complete_submit_params,
    assert_external_funding_expiry_since,
    assert_successor_settlement_hash,
    build_premature_settlement_template,
    plain_ckb_cells,
    proxy_entries_in_range,
    proxy_prefix_get_cells_count,
    proxy_scan_activity_counts,
    proxy_send_tx_for_unlock,
    proxy_send_tx_matching_raw,
    sweep_plain_ckb,
    wait_for_indexer_tip,
)

DAY_MS = 24 * 60 * 60 * 1000
MAX_FEE = 10_000
NOT_FOUND_ERR = "signature request id not found in pending requests"
ERR_CLAIMABLE_INBOUND = (
    "settlement attempted with signer-claimable inbound TLCs "
    "while counterparty balance is unsettled"
)
ERR_REFUNDABLE_OUTBOUND = (
    "settlement attempted with signer-refundable TLCs "
    "while counterparty balance is unsettled"
)
ERR_LAYER1_ABS_SINCE = (
    "externally funded non-timeout watchtower transaction "
    "must not carry an absolute timestamp since"
)
ERR_LAYER2_ABS_SINCE = (
    "TLC preimage fulfillment must not carry an absolute timestamp input"
)


class TestHostedWatchtowerPreventPrematurePartySettlement(HostedWatchtowerTestBase):
    tmp_path_name = "tmp/hosted-watchtower-party-settlement-guard"
    ckb_rpc_port = 27901
    ckb_p2p_port = 27902
    fiber1_rpc_port = 27903
    fiber2_rpc_port = 27904
    extra_fiber_rpc_port = 27905
    _BASE_FIBER1_P2P_PORT = 27910
    _BASE_FIBER2_P2P_PORT = 27940
    _BASE_EXTRA_P2P_PORT = 27970
    fiber1_p2p_port = _BASE_FIBER1_P2P_PORT
    fiber2_p2p_port = _BASE_FIBER2_P2P_PORT
    extra_fiber_p2p_port = _BASE_EXTRA_P2P_PORT
    _p2p_offset = 0
    _next_extra_p2p_port = _BASE_EXTRA_P2P_PORT

    @classmethod
    def setup_class(cls):
        cls.virtual_clock_library = resolve_faketime_library()
        cls._p2p_offset = 0
        cls._next_extra_p2p_port = cls._BASE_EXTRA_P2P_PORT
        super().setup_class()

    @classmethod
    def _alloc_extra_p2p_port(cls):
        port = cls._next_extra_p2p_port
        assert port <= 28049, f"extra P2P port overflow: {port}"
        cls._next_extra_p2p_port += 1
        return port

    def setup_method(self, method):
        offset = type(self)._p2p_offset
        type(self)._p2p_offset += 1
        self.fiber1_p2p_port = self._BASE_FIBER1_P2P_PORT + offset
        self.fiber2_p2p_port = self._BASE_FIBER2_P2P_PORT + offset
        super().setup_method(method)

    def _create_wallet_roles(self, public_t):
        alice_key = self.generate_account(900)
        alice = self.Ckb_cli.util_key_info_by_private_key(alice_key)
        alice_lock = self._wallet_lock(alice)
        operator = public_t.get_account()
        operator_lock = self._wallet_lock(operator)
        recharge_lock = self.get_account_script(self.account1_private_key)
        treasury_lock = self.get_account_script(self.account2_private_key)
        assert all(
            alice_lock != other
            for other in (operator_lock, recharge_lock, treasury_lock)
        )
        assert all(operator_lock != other for other in (recharge_lock, treasury_lock))
        return alice_key, alice, alice_lock, operator, operator_lock, treasury_lock

    @staticmethod
    def _wait_node_announcement(payer, pubkey):
        wait_for_result(
            "付款节点收到 Public T 的节点公告",
            lambda: any(
                node["pubkey"] == pubkey
                for node in payer.get_client().graph_nodes()["nodes"]
            ),
        )

    def _wait_for_outbound_tlc(
        self, wallet, public_t, operator_token, channel_id, payment_hash, amount
    ):
        def committed():
            wallet.call("poll", channel_id=channel_id)
            inv = rpc(
                public_t.get_client().url,
                "get_invoice",
                [{"payment_hash": payment_hash}],
                token=operator_token,
            )
            assert inv["status"] != "Paid", inv
            if inv["status"] != "Received":
                return None
            return next(
                (
                    tlc
                    for tlc in self._hosted_channel(wallet, channel_id)["pending_tlcs"]
                    if tlc["payment_hash"] == payment_hash
                    and tlc["status"] == {"Outbound": "Committed"}
                ),
                None,
            )

        tlc = wait_for_result("出账 TLC 已承诺，运营方发票为 Received", committed)
        assert int(tlc["amount"], 16) == amount, tlc
        assert int(tlc["expiry"], 16) > self._now_ms(), tlc
        return tlc

    def _confirm_and_inspect_commitment(
        self, ckb, wallet, channel_id, funding, commitment_hash, proxy
    ):
        commitment = self.Miner.miner_until_tx_committed(self.node, commitment_hash)
        outpoint = {"tx_hash": commitment_hash, "index": "0x0"}
        tx = commitment["transaction"]
        output = tx["outputs"][0]
        lock = output["lock"]
        assert lock["code_hash"] == COMMIT_LOCK_CODE_HASH
        assert output["type"] is None and tx["outputs_data"][0] == "0x"
        args = bytes.fromhex(lock["args"][2:])
        assert_commitment_args(args, "v1", derived=False)
        chain = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)
        funding_out = chain.get_output(funding)
        funding_cap = int(funding_out["capacity"], 16)
        assert funding_cap == 1000 * CKB, funding_cap
        commit_cap = int(output["capacity"], 16)
        commit_fee = funding_cap - commit_cap
        assert 0 < commit_fee <= MAX_FEE, commit_fee
        origin = self._epoch(
            ckb.get_block(commitment["tx_status"]["block_hash"])["header"]
        )
        assert self._epoch(ckb.get_tip_header()) < origin + Fraction(1, 3)
        early = wallet.tenant_rpc(
            "get_watchtower_signing_status", {"channel_id": channel_id}
        )["status"]
        assert early == {"type": "NoSignatureRequired"}, early
        return {
            "commitment": commitment,
            "outpoint": outpoint,
            "tx": tx,
            "lock": lock,
            "args": args,
            "args_prefix": "0x" + args[:36].hex(),
            "funding_lock": funding_out["lock"],
            "funding_cap": funding_cap,
            "commit_cap": commit_cap,
            "commit_fee": commit_fee,
            "origin": origin,
            "cursor": proxy.request_cursor(),
            "chain": chain,
        }

    def _observe_status_window(
        self,
        wallet,
        channel_id,
        proxy,
        commit_lock,
        args_prefix,
        *,
        min_seconds,
        expected_type,
        expected_purpose=None,
        expected_request_id=None,
        expected_status=None,
        timeout=60,
    ):
        cursor = proxy.request_cursor()
        start = time.monotonic()
        deadline = start + timeout
        polls = 0
        while True:
            status = wallet.tenant_rpc(
                "get_watchtower_signing_status", {"channel_id": channel_id}
            )["status"]
            polls += 1
            assert status["type"] == expected_type, status
            if expected_purpose is not None:
                assert status["content"]["key_purpose"]["type"] == expected_purpose, (
                    expected_purpose,
                    status,
                )
            if expected_request_id is not None:
                assert status["request_id"] == expected_request_id, (
                    expected_request_id,
                    status,
                )
            if expected_status is not None:
                assert_external_funding_expiry_since(
                    status, expected_status.get("required_expiry_since")
                )
                assert status == expected_status, (expected_status, status)
            samples = proxy_prefix_get_cells_count(
                proxy,
                cursor,
                commit_lock["code_hash"],
                commit_lock["hash_type"],
                args_prefix,
            )
            elapsed = time.monotonic() - start
            if elapsed >= min_seconds and samples >= 1:
                return elapsed, polls, samples, cursor
            assert (
                time.monotonic() < deadline
            ), f"观察窗口超时: elapsed={elapsed:.2f}s samples={samples}"
            time.sleep(0.5)

    def _top_up_wallet(self, ckb, address, lock, amount_ckb):
        tx_hash = self.Ckb_cli.wallet_transfer_by_private_key(
            self.account1_private_key, address, amount_ckb, ckb.url
        )
        return self._confirmed_wallet_output(tx_hash, lock, amount_ckb * CKB)

    @staticmethod
    def _wait_replacement_request(
        wallet,
        channel_id,
        expected_outpoint,
        *,
        old_request_id,
        expected_purpose,
        timeout,
    ):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = wallet.tenant_rpc(
                "get_watchtower_signing_status", {"channel_id": channel_id}
            )["status"]
            assert status["type"] != "Backoff", status
            if (
                status["type"] == "ExternalFundingRequired"
                and status["request_id"] != old_request_id
                and status["content"]["key_purpose"]["type"] == expected_purpose
            ):
                assert [
                    item["previous_output"]
                    for item in status["content"]["transaction"]["inputs"]
                ] == [expected_outpoint]
                return status
            time.sleep(0.5)
        raise AssertionError(
            f"{timeout} 秒内未切为 {expected_purpose} 新请求（old={old_request_id}）"
        )

    @staticmethod
    def _send_tx_spending_outpoint(proxy, since, outpoint):
        matches = []
        for entry in proxy_entries_in_range(proxy, since, method="send_transaction"):
            params = entry.get("params") or []
            if not params or not isinstance(params[0], dict):
                continue
            inputs = params[0].get("inputs") or []
            if any(item.get("previous_output") == outpoint for item in inputs):
                matches.append(entry)
        return matches

    @staticmethod
    def _hosted_open_params(
        public_pubkey, alice_lock, wallet, *, funding_amount, public
    ):
        return {
            "pubkey": public_pubkey,
            "public": public,
            "funding_amount": hex(funding_amount),
            "commitment_fee_rate": hex(1000),
            "commitment_delay_epoch": "0x10000000001",
            "tlc_expiry_delta": hex(4 * 60 * 60 * 1000),
            "shutdown_script": alice_lock,
            "funding_lock_script": alice_lock,
            "external_channel_signer": wallet.status["channel_open_signer_material"],
        }

    # TEST-MAP: WTPS-01
    def test_mature_balance_does_not_bypass_claimable_small_inbound_tlc(self):
        """
        1. 启动独占只读 CkbRpcProxy、Public T 与共享 ClusterClock 的 hosted_wallet，建立两段 500 CKB 私有通道。
        2. 付款节点向 Alice 的 1 CKB 持单发票付款并确认入账 TLC 已承诺，随后清空双方备用纯 CKB。
        3. 停挖矿后由 Public T 强关（for_remote=true），待承诺入池且 funding 仍 live、恢复窗口充裕时释放原像。
        4. 确认承诺（< 1/3 延迟且 NoSignatureRequired），前跳时钟至 tlc_expiry_ms + 30_000 并出块至 >= 1x 延迟且中位时间 >= tlc_expiry_ms + 10_000。
        5. 在 Alice 0 备用 CKB 下持续观察 >= 10 秒且记录到目标承诺前缀 get_cells 样本，验证始终仅暴露 1 CKB Tlc 请求且零广播 0xFF。
        6. 向 Alice 充值 100 CKB 补资领取 TLC，核对后继承诺容量、剩余 HTLC 为 0 及 Alice 净增 1 CKB - fee_tlc。
        7. 等待 0xFF 出现后以 0 附加输入自付提交并确认，核对 Alice 净增 500 CKB - fee_bal 与 Public T 499 CKB 余额槽保留。
        8. 向 Public T 补资 100 CKB 并等待其独立终态扫尾确认，核对双方精确净到账与全局 Shannon 守恒。
        """
        # 拓扑：payer (fiber1) --[500 CKB 私有]--> public_t (经 CkbRpcProxy) <--[500 CKB 私有 V2 托管]-- alice (hosted_wallet)。
        # 1. 启动代理、Public T 与托管钱包，建立两段 500 CKB 私有通道。
        ckb = self.node.getClient()
        payer = self.fiber1
        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            public_key = self.generate_account(2500)
            public_t, operator_token = start_hosted_public_node(
                self,
                public_key,
                ckb_rpc_url=proxy.url,
                watchtower_check_interval_seconds=3,
                p2p_port=self._alloc_extra_p2p_port(),
            )
            public_pubkey = public_t.get_pubkey()
            payer.connect_peer(public_t)
            self._wait_node_announcement(payer, public_pubkey)
            payer.get_client().open_channel(
                {
                    "pubkey": public_pubkey,
                    "funding_amount": hex(500 * CKB),
                    "public": False,
                }
            )
            self.wait_for_channel_state(
                payer.get_client(), public_pubkey, "ChannelReady"
            )
            (
                alice_key,
                alice,
                alice_lock,
                operator,
                operator_lock,
                treasury_lock,
            ) = self._create_wallet_roles(public_t)
            reserve = 100 * CKB
            amount = CKB
            preimage = "0x" + "51" * 32
            payment_hash = calculate_payment_hash(preimage, "ckb_hash")

            with HostedWallet(
                public_t,
                ckb.url,
                operator_token,
                self.hosted_wallet_assets,
                clock_env=self.cluster_clock.process_env(),
            ) as wallet:
                wallet.configure_chain(self)
                opened = wallet.call(
                    "open",
                    timeout=120,
                    params=self._hosted_open_params(
                        public_pubkey,
                        alice_lock,
                        wallet,
                        funding_amount=500 * CKB,
                        public=False,
                    ),
                )
                channel_id = opened["channel_id"]
                funding_hash = wallet.tenant_rpc(
                    "submit_signed_funding_tx",
                    {
                        "channel_id": channel_id,
                        "signed_funding_tx": sign_wallet_funding(
                            self, opened["unsigned_funding_tx"], alice_key
                        ),
                    },
                )["funding_tx_hash"]
                channel, funding = self._wait_for_hosted_channel(
                    wallet, channel_id, funding_hash
                )
                expected_liquid = 500 * CKB - DEFAULT_MIN_DEPOSIT_CKB
                assert int(channel["local_balance"], 16) == expected_liquid, channel
                assert int(channel["remote_balance"], 16) == expected_liquid, channel

                # 2. 向 Alice 的 1 CKB 持单发票付款并确认入账 TLC 已承诺，随后清空双方备用纯 CKB。
                now_ms = self.cluster_clock.now_ms()
                wallet.call(
                    "authorize_invoice",
                    channel_id=channel_id,
                    preimage=preimage,
                    terms={
                        "payment_hash": payment_hash,
                        "hash_algorithm": "ckb_hash",
                        "inbound": True,
                        "amount": amount,
                        "expires_at_ms": now_ms + 3_600_000,
                        "min_tlc_expiry_delta_ms": DAY_MS,
                        "max_tlc_expiry_ms": now_ms + 7 * DAY_MS + 3_600_000,
                    },
                )
                invoice = wallet.tenant_rpc(
                    "new_invoice",
                    {
                        "amount": hex(amount),
                        "currency": "Fibd",
                        "expiry": hex(3600),
                        "final_expiry_delta": hex(DAY_MS),
                        "allow_trampoline_routing": True,
                        "payment_hash": payment_hash,
                    },
                )
                payment = payer.get_client().send_payment(
                    {
                        "invoice": invoice["invoice_address"],
                        "max_fee_amount": hex(CKB),
                        "tlc_expiry_limit": hex(7 * DAY_MS),
                    }
                )
                assert payment["payment_hash"] == payment_hash, payment
                tlc = self._wait_for_inbound_tlc(
                    wallet, channel_id, payment_hash, amount
                )
                tlc_expiry_ms = int(tlc["expiry"], 16)
                sweep_plain_ckb(self, ckb, alice_key, alice_lock, treasury_lock)
                sweep_plain_ckb(self, ckb, public_key, operator_lock, treasury_lock)

                # 3. 停挖矿，Public T 强关（for_remote=true），核实 funding 仍 live 与恢复窗口充裕后释放原像。
                self.node.stop_miner()
                assert plain_ckb_cells(ckb, alice_lock) == []
                assert plain_ckb_cells(ckb, operator_lock) == []
                rpc(
                    public_t.get_client().url,
                    "shutdown_channel",
                    [{"channel_id": channel_id, "force": True}],
                    token=operator_token,
                )
                commitment_hash = self._wait_for_pending_commitment(ckb, funding)
                assert (
                    ckb.get_live_cell(funding["index"], funding["tx_hash"])["status"]
                    == "live"
                )
                epoch_duration_ms = (
                    int(ckb.get_consensus()["epoch_duration_target"], 16) * 1000
                )
                assert tlc_expiry_ms - self.cluster_clock.now_ms() > max(
                    epoch_duration_ms, 18 * 60 * 60 * 1000
                )
                wallet.call(
                    "release_preimage",
                    channel_id=channel_id,
                    payment_hash=payment_hash,
                    preimage=preimage,
                )

                # 4. 确认承诺（< 1/3 延迟且 NoSignatureRequired），前跳时钟并出块至完整延迟且 TLC 已过期。
                info = self._confirm_and_inspect_commitment(
                    ckb, wallet, channel_id, funding, commitment_hash, proxy
                )
                commit_op = info["outpoint"]
                commit_fee = info["commit_fee"]
                self.cluster_clock.advance_to_ms(tlc_expiry_ms + 30_000)
                self._advance_to_epoch_and_median_time(
                    ckb, info["origin"] + 1, tlc_expiry_ms + 10_000
                )

                # 5. 在 Alice 0 备用 CKB 下持续观察 >= 10 秒，验证仅暴露 1 CKB Tlc 请求且零广播 0xFF。
                req_tlc = self._wait_for_watchtower_request(
                    wallet,
                    channel_id,
                    commit_op,
                    key_purpose_type="Tlc",
                    reject_purpose_types=("Settlement",),
                    reject_backoff=True,
                    timeout=60,
                )
                assert_external_funding_expiry_since(req_tlc, None)
                req_tlc_tx = req_tlc["content"]["transaction"]
                assert int(req_tlc_tx["outputs"][-1]["capacity"], 16) == amount
                SettlementWitness.from_hex(
                    req_tlc_tx["witnesses"][0], version="v1"
                ).assert_single_tlc_claim([(payment_hash, amount)], preimage)
                assert plain_ckb_cells(ckb, alice_lock) == []
                assert plain_ckb_cells(ckb, operator_lock) == []
                obs_elapsed, obs_polls, get_cells_samples, obs_cursor = (
                    self._observe_status_window(
                        wallet,
                        channel_id,
                        proxy,
                        info["lock"],
                        info["args_prefix"],
                        min_seconds=10.0,
                        expected_type="ExternalFundingRequired",
                        expected_purpose="Tlc",
                        expected_request_id=req_tlc["request_id"],
                        expected_status=req_tlc,
                    )
                )
                assert (
                    proxy_send_tx_for_unlock(proxy, obs_cursor, commit_op, 0xFF) == []
                )
                assert (
                    proxy_send_tx_for_unlock(proxy, info["cursor"], commit_op, 0xFF)
                    == []
                )
                assert (
                    ckb.get_live_cell(commit_op["index"], commit_op["tx_hash"])[
                        "status"
                    ]
                    == "live"
                )

                # 6. 向 Alice 充值 100 CKB 补资领取 1 CKB TLC，核对后继承诺与净到账。
                alice_reserve = self._top_up_wallet(
                    ckb, alice["address"]["testnet"], alice_lock, 100
                )
                assert [c["out_point"] for c in plain_ckb_cells(ckb, alice_lock)] == [
                    alice_reserve
                ]
                assert self.cluster_clock.now_ms() < int(req_tlc["expires_at_ms"], 16)
                funded_tlc = fund_ckb_claim(
                    self,
                    req_tlc_tx,
                    alice_reserve,
                    reserve,
                    alice_lock,
                    alice_key,
                    1000,
                )
                accepted_tlc = wallet.call(
                    "claim",
                    channel_id=channel_id,
                    request_id=req_tlc["request_id"],
                    transaction=funded_tlc,
                    destination=alice_lock,
                    funding_input=alice_reserve,
                    max_fee=MAX_FEE,
                )
                assert accepted_tlc["status"]["type"] == "Applied", accepted_tlc
                tlc_tx = self._confirm_hosted_settlement(
                    accepted_tlc, funded_tlc, [commit_op, alice_reserve]
                )
                assert (
                    proxy_send_tx_for_unlock(proxy, info["cursor"], commit_op, 0xFF)
                    == []
                )
                assert len(tlc_tx["outputs"]) == 2
                derived1_op = {"tx_hash": tlc_tx["hash"], "index": "0x0"}
                derived1_args = bytes.fromhex(tlc_tx["outputs"][0]["lock"]["args"][2:])
                assert_commitment_args(derived1_args, "v1", derived=True)
                assert_commitment_args_prefix(derived1_args, info["args"])
                assert int(tlc_tx["outputs"][0]["capacity"], 16) == (
                    999 * CKB - commit_fee
                )
                tlc_w = SettlementWitness.from_hex(tlc_tx["witnesses"][0], version="v1")
                tlc_w.assert_single_tlc_claim([(payment_hash, amount)], preimage)
                assert tlc_w.remote_pubkey_hash != bytes(20)
                assert tlc_w.remote_amount == 499 * CKB
                assert tlc_w.local_pubkey_hash != bytes(20)
                assert tlc_w.local_amount == 500 * CKB
                assert_successor_settlement_hash(
                    derived1_args, tlc_w, remove_tlc_index=0
                )
                alice_net_tlc, fee_tlc = info["chain"].net_amounts(
                    tlc_tx, commit_op, [alice_lock]
                )
                assert 0 < fee_tlc <= MAX_FEE
                assert alice_net_tlc == [amount - fee_tlc]
                alice_change_op = {"tx_hash": tlc_tx["hash"], "index": "0x1"}

                # 7. 等待 0xFF 出现后以 0 附加输入自付提交并确认，核对 Alice 与 Public T 槽位。
                req_bal = self._wait_for_watchtower_request(
                    wallet,
                    channel_id,
                    derived1_op,
                    key_purpose_type="Settlement",
                    reject_purpose_types=("Tlc",),
                    reject_backoff=True,
                    timeout=60,
                )
                assert req_bal["request_id"] != req_tlc["request_id"]
                assert_external_funding_expiry_since(req_bal, None)
                req_bal_tx = req_bal["content"]["transaction"]
                assert (
                    len(req_bal_tx["inputs"]) == 1 and len(req_bal_tx["outputs"]) == 2
                )
                funded_bal = fund_ckb_self_funded(req_bal_tx, alice_lock, fee=1000)
                accepted_bal = wallet.call(
                    "claim",
                    channel_id=channel_id,
                    request_id=req_bal["request_id"],
                    transaction=funded_bal,
                    destination=alice_lock,
                    funding_input=None,
                    max_fee=MAX_FEE,
                )
                assert accepted_bal["status"]["type"] == "Applied", accepted_bal
                bal_tx = self._confirm_hosted_settlement(
                    accepted_bal, funded_bal, [derived1_op]
                )
                assert len(bal_tx["inputs"]) == 1 and len(bal_tx["outputs"]) == 2
                assert (
                    ckb.get_live_cell(
                        alice_change_op["index"], alice_change_op["tx_hash"]
                    )["status"]
                    == "live"
                )
                bal_w = SettlementWitness.from_hex(bal_tx["witnesses"][0], version="v1")
                assert bal_w.tlcs == []
                assert len(bal_w.unlocks) == 1 and bal_w.unlocks[0].unlock_type == 0xFF
                assert bal_w.remote_pubkey_hash == tlc_w.remote_pubkey_hash
                assert bal_w.remote_amount == 499 * CKB
                derived2_op = {"tx_hash": bal_tx["hash"], "index": "0x0"}
                derived2_args = bytes.fromhex(bal_tx["outputs"][0]["lock"]["args"][2:])
                assert_commitment_args(derived2_args, "v1", derived=True)
                assert_commitment_args_prefix(derived2_args, info["args"])
                assert int(bal_tx["outputs"][0]["capacity"], 16) == (
                    499 * CKB - commit_fee
                )
                assert_successor_settlement_hash(derived2_args, bal_w, zero_slot=1)
                alice_net_bal, fee_bal = info["chain"].net_amounts(
                    bal_tx, derived1_op, [alice_lock]
                )
                assert 0 < fee_bal <= MAX_FEE
                assert alice_net_bal == [500 * CKB - fee_bal]

                # 8. 向 Public T 补资 100 CKB 并等待其独立终态扫尾确认，核对精确净到账与守恒。
                assert plain_ckb_cells(ckb, operator_lock) == []
                self._top_up_wallet(
                    ckb, operator["address"]["testnet"], operator_lock, 100
                )
                pub_tx_hash = wait_for_result(
                    "Public T Watchtower 广播终态扫尾交易",
                    lambda: pool_spend(ckb, derived2_op),
                    timeout=60,
                )
                pub_tx = self.Miner.miner_until_tx_committed(self.node, pub_tx_hash)[
                    "transaction"
                ]
                assert (
                    ckb.get_live_cell(derived2_op["index"], derived2_op["tx_hash"])[
                        "status"
                    ]
                    == "unknown"
                )
                assert not any(
                    out["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
                    for out in pub_tx["outputs"]
                )
                pub_w = SettlementWitness.from_hex(pub_tx["witnesses"][0], version="v1")
                assert pub_w.tlcs == [] and pub_w.unlocks[0].unlock_type == 0xFE
                assert pub_w.local_pubkey_hash == bytes(20) and pub_w.local_amount == 0
                assert pub_w.remote_pubkey_hash == tlc_w.remote_pubkey_hash
                assert pub_w.remote_amount == 499 * CKB
                pub_net, fee_pub = info["chain"].net_amounts(
                    pub_tx, derived2_op, [operator_lock]
                )
                assert 0 < fee_pub <= MAX_FEE
                assert pub_net == [499 * CKB - commit_fee - fee_pub]
                assert (
                    alice_net_tlc[0]
                    + alice_net_bal[0]
                    + pub_net[0]
                    + commit_fee
                    + fee_tlc
                    + fee_bal
                    + fee_pub
                    == info["funding_cap"]
                )
                self.logger.info(
                    "WTPS-01 commit_fee=%d fee_tlc=%d fee_bal=%d fee_pub=%d "
                    "obs_elapsed_s=%.2f obs_polls=%d get_cells_samples=%d bal_inputs=%d",
                    commit_fee,
                    fee_tlc,
                    fee_bal,
                    fee_pub,
                    obs_elapsed,
                    obs_polls,
                    get_cells_samples,
                    len(bal_tx["inputs"]),
                )
        finally:
            proxy.stop()

    # TEST-MAP: WTPS-02
    def test_stale_unsigned_settlement_retires_after_create_preimage(self):
        """
        1. 建立两段 500 CKB 私有通道，payer 向 Alice 付 50 CKB 持单发票（不授权释放、不注册原像），清空双方备用纯 CKB。
        2. 停挖矿，Public T 强关并确认承诺；采用例外时钟顺序，先在未过期且 >= 1x 延迟下持续观察 >= 7 秒，验证始终为 NoSignatureRequired。
        3. 再次核实 NoSignatureRequired 后前跳时钟至过期并推进中位时间，等待 0xFF 待签请求 req_bal。
        4. hosted_wallet 以 submit=false 预签 req_bal 并保存完整提交参数与 tx_hash。
        5. 经租户 RPC 调 create_preimage 注册原像，验证 30 秒内切为新 req_tlc（无退避），零 0xFF/req_bal 广播，重提旧参数被拒。
        6. 向 Alice 充值 100 CKB 补资领取 req_tlc，核对 Alice 净增 50 CKB - fee_tlc 与衍生容量 950 CKB - F。
        """
        # 拓扑：payer (fiber1) --[500 CKB 私有]--> public_t (经 CkbRpcProxy) <--[500 CKB 私有 V2 托管]-- alice (hosted_wallet)。
        # 1. 建立通道并锁定 50 CKB 入账持单 TLC（不释放原像），清空双方备用纯 CKB。
        ckb = self.node.getClient()
        payer = self.fiber1
        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            public_key = self.generate_account(2500)
            public_t, operator_token = start_hosted_public_node(
                self,
                public_key,
                ckb_rpc_url=proxy.url,
                watchtower_check_interval_seconds=3,
                p2p_port=self._alloc_extra_p2p_port(),
            )
            public_pubkey = public_t.get_pubkey()
            payer.connect_peer(public_t)
            self._wait_node_announcement(payer, public_pubkey)
            payer.get_client().open_channel(
                {
                    "pubkey": public_pubkey,
                    "funding_amount": hex(500 * CKB),
                    "public": False,
                }
            )
            self.wait_for_channel_state(
                payer.get_client(), public_pubkey, "ChannelReady"
            )
            (
                alice_key,
                alice,
                alice_lock,
                _,
                operator_lock,
                treasury_lock,
            ) = self._create_wallet_roles(public_t)
            amount = 50 * CKB
            preimage = "0x" + "52" * 32
            payment_hash = calculate_payment_hash(preimage, "ckb_hash")

            with HostedWallet(
                public_t,
                ckb.url,
                operator_token,
                self.hosted_wallet_assets,
                clock_env=self.cluster_clock.process_env(),
            ) as wallet:
                wallet.configure_chain(self)
                opened = wallet.call(
                    "open",
                    timeout=120,
                    params=self._hosted_open_params(
                        public_pubkey,
                        alice_lock,
                        wallet,
                        funding_amount=500 * CKB,
                        public=False,
                    ),
                )
                channel_id = opened["channel_id"]
                funding_hash = wallet.tenant_rpc(
                    "submit_signed_funding_tx",
                    {
                        "channel_id": channel_id,
                        "signed_funding_tx": sign_wallet_funding(
                            self, opened["unsigned_funding_tx"], alice_key
                        ),
                    },
                )["funding_tx_hash"]
                _, funding = self._wait_for_hosted_channel(
                    wallet, channel_id, funding_hash
                )
                now_ms = self.cluster_clock.now_ms()
                wallet.call(
                    "authorize_invoice",
                    channel_id=channel_id,
                    preimage=preimage,
                    terms={
                        "payment_hash": payment_hash,
                        "hash_algorithm": "ckb_hash",
                        "inbound": True,
                        "amount": amount,
                        "expires_at_ms": now_ms + 3_600_000,
                        "min_tlc_expiry_delta_ms": DAY_MS,
                        "max_tlc_expiry_ms": now_ms + 7 * DAY_MS + 3_600_000,
                    },
                )
                invoice = wallet.tenant_rpc(
                    "new_invoice",
                    {
                        "amount": hex(amount),
                        "currency": "Fibd",
                        "expiry": hex(3600),
                        "final_expiry_delta": hex(DAY_MS),
                        "allow_trampoline_routing": True,
                        "payment_hash": payment_hash,
                    },
                )
                payer.get_client().send_payment(
                    {
                        "invoice": invoice["invoice_address"],
                        "max_fee_amount": hex(CKB),
                        "tlc_expiry_limit": hex(7 * DAY_MS),
                    }
                )
                tlc = self._wait_for_inbound_tlc(
                    wallet, channel_id, payment_hash, amount
                )
                tlc_expiry_ms = int(tlc["expiry"], 16)
                sweep_plain_ckb(self, ckb, alice_key, alice_lock, treasury_lock)
                sweep_plain_ckb(self, ckb, public_key, operator_lock, treasury_lock)

                # 2. 停挖矿强关确认；先在未过期且 >= 1x 延迟下持续观察 >= 7 秒，验证始终 NoSignatureRequired。
                self.node.stop_miner()
                rpc(
                    public_t.get_client().url,
                    "shutdown_channel",
                    [{"channel_id": channel_id, "force": True}],
                    token=operator_token,
                )
                commitment_hash = self._wait_for_pending_commitment(ckb, funding)
                info = self._confirm_and_inspect_commitment(
                    ckb, wallet, channel_id, funding, commitment_hash, proxy
                )
                commit_op = info["outpoint"]
                commit_fee = info["commit_fee"]
                _, median_unexpired = self._advance_to_epoch_and_median_time(
                    ckb, info["origin"] + 1, 0
                )
                assert median_unexpired < tlc_expiry_ms - 30_000, (
                    median_unexpired,
                    tlc_expiry_ms,
                )
                quiet_elapsed, _, quiet_samples, _ = self._observe_status_window(
                    wallet,
                    channel_id,
                    proxy,
                    info["lock"],
                    info["args_prefix"],
                    min_seconds=7.0,
                    expected_type="NoSignatureRequired",
                )
                assert wallet.tenant_rpc(
                    "get_watchtower_signing_status", {"channel_id": channel_id}
                )["status"] == {"type": "NoSignatureRequired"}

                # 3. 前跳时钟至过期并推进中位时间，等待 0xFF 待签请求 req_bal。
                self.cluster_clock.advance_to_ms(tlc_expiry_ms + 30_000)
                self._advance_to_epoch_and_median_time(
                    ckb, info["origin"] + 1, tlc_expiry_ms + 10_000
                )
                req_bal = self._wait_for_watchtower_request(
                    wallet,
                    channel_id,
                    commit_op,
                    key_purpose_type="Settlement",
                    reject_purpose_types=("Tlc",),
                    reject_backoff=True,
                    timeout=60,
                )
                assert_external_funding_expiry_since(req_bal, None)

                # 4. 以 submit=false 预签 req_bal 并保存完整提交参数与 tx_hash。
                funded_bal = fund_ckb_self_funded(
                    req_bal["content"]["transaction"], alice_lock, fee=1000
                )
                presigned = wallet.call(
                    "claim",
                    channel_id=channel_id,
                    request_id=req_bal["request_id"],
                    transaction=funded_bal,
                    destination=alice_lock,
                    funding_input=None,
                    max_fee=MAX_FEE,
                    submit=False,
                )
                assert_complete_submit_params(
                    presigned, channel_id, req_bal["request_id"], funded_bal
                )
                saved_params = presigned["submit_params"]
                req_bal_tx_hash = presigned["tx_hash"]

                # 5. 注册原像，验证 30 秒内切为新 req_tlc（无退避）、零广播且旧参数重提被拒。
                wallet.tenant_rpc(
                    "create_preimage",
                    {"payment_hash": payment_hash, "preimage": preimage},
                )
                req_tlc = self._wait_replacement_request(
                    wallet,
                    channel_id,
                    commit_op,
                    old_request_id=req_bal["request_id"],
                    expected_purpose="Tlc",
                    timeout=30,
                )
                assert_external_funding_expiry_since(req_tlc, None)
                req_tlc_tx = req_tlc["content"]["transaction"]
                SettlementWitness.from_hex(
                    req_tlc_tx["witnesses"][0], version="v1"
                ).assert_single_tlc_claim([(payment_hash, amount)], preimage)
                assert (
                    proxy_send_tx_for_unlock(proxy, info["cursor"], commit_op, 0xFF)
                    == []
                )
                assert (
                    proxy_send_tx_matching_raw(
                        proxy, info["cursor"], saved_params["signed_transaction"]
                    )
                    == []
                )
                self._assert_tx_absent_on_chain(ckb, req_bal_tx_hash)
                retry_err = wallet.tenant_rpc(
                    "submit_watchtower_signature", saved_params, allow_error=True
                )
                assert NOT_FOUND_ERR in retry_err.get("message", ""), retry_err

                # 6. 充值 100 CKB 补资领 req_tlc，核对净到账与衍生 Cell。
                alice_reserve = self._top_up_wallet(
                    ckb, alice["address"]["testnet"], alice_lock, 100
                )
                funded_tlc = fund_ckb_claim(
                    self,
                    req_tlc_tx,
                    alice_reserve,
                    100 * CKB,
                    alice_lock,
                    alice_key,
                    1000,
                )
                accepted = wallet.call(
                    "claim",
                    channel_id=channel_id,
                    request_id=req_tlc["request_id"],
                    transaction=funded_tlc,
                    destination=alice_lock,
                    funding_input=alice_reserve,
                    max_fee=MAX_FEE,
                )
                assert accepted["status"]["type"] == "Applied", accepted
                tlc_tx = self._confirm_hosted_settlement(
                    accepted, funded_tlc, [commit_op, alice_reserve]
                )
                assert (
                    proxy_send_tx_for_unlock(proxy, info["cursor"], commit_op, 0xFF)
                    == []
                )
                assert (
                    proxy_send_tx_matching_raw(
                        proxy, info["cursor"], saved_params["signed_transaction"]
                    )
                    == []
                )
                self._assert_tx_absent_on_chain(ckb, req_bal_tx_hash)
                derived1_args = bytes.fromhex(tlc_tx["outputs"][0]["lock"]["args"][2:])
                assert_commitment_args(derived1_args, "v1", derived=True)
                assert_commitment_args_prefix(derived1_args, info["args"])
                assert int(tlc_tx["outputs"][0]["capacity"], 16) == (
                    950 * CKB - commit_fee
                )
                tlc_w = SettlementWitness.from_hex(tlc_tx["witnesses"][0], version="v1")
                tlc_w.assert_single_tlc_claim([(payment_hash, amount)], preimage)
                assert tlc_w.remote_pubkey_hash != bytes(20)
                assert tlc_w.remote_amount == 450 * CKB
                assert tlc_w.local_pubkey_hash != bytes(20)
                assert tlc_w.local_amount == 500 * CKB
                assert_successor_settlement_hash(
                    derived1_args, tlc_w, remove_tlc_index=0
                )
                alice_net, fee_tlc = info["chain"].net_amounts(
                    tlc_tx, commit_op, [alice_lock]
                )
                assert 0 < fee_tlc <= MAX_FEE
                assert alice_net == [amount - fee_tlc]
                self.logger.info(
                    "WTPS-02 quiet_s=%.2f quiet_samples=%d req_bal=%s req_tlc=%s "
                    "commit_fee=%d fee_tlc=%d",
                    quiet_elapsed,
                    quiet_samples,
                    req_bal["request_id"],
                    req_tlc["request_id"],
                    commit_fee,
                    fee_tlc,
                )
        finally:
            proxy.stop()

    # TEST-MAP: WTPS-03
    def test_stale_signed_settlement_retires_without_broadcast_or_restart(self):
        """
        1. 启动 watchtower_check_interval_seconds=30 的 Public T（全程不重启），锁定 50 CKB 入账持单（不释放原像），清空双方备用纯 CKB。
        2. 强关确认承诺（< 1/3 且 NoSignatureRequired），按常规时钟顺序推进至过期且 >= 1x 延迟，紧轮询等待 0xFF req_bal 并记录首次出现时间。
        3. 以 submit=false 预签 req_bal；等待目标扫描请求静默 >= 2 秒且距 req_bal 首次出现 < 10 秒完成调度对齐。
        4. 记录游标 c0，连续执行：(1) 提交返回 Applied；(2) 同参数重提返回 AlreadyApplied；(3) create_preimage；记录游标 c1 并断言 [c0, c1) 内扫描与广播均为 0。
        5. 90 秒内等待切为新 req_tlc（无退避），验证零 req_bal/0xFF 广播、链上不存在、重提 req_bal 被拒。
        6. 充值 100 CKB 补资领 req_tlc，验证代理记录广播并确认，Alice 净增 50 CKB - fee_tlc，衍生容量 950 CKB - F。
        """
        # 拓扑：payer (fiber1) --[500 CKB 私有]--> public_t (interval=30s, 不重启, 经 CkbRpcProxy) <--[500 CKB 私有 V2 托管]-- alice (hosted_wallet)。
        # 1. 启动 interval=30s 的 Public T，锁定 50 CKB 入账持单，清空双方备用纯 CKB。
        ckb = self.node.getClient()
        payer = self.fiber1
        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            public_key = self.generate_account(2500)
            public_t, operator_token = start_hosted_public_node(
                self,
                public_key,
                ckb_rpc_url=proxy.url,
                watchtower_check_interval_seconds=30,
                p2p_port=self._alloc_extra_p2p_port(),
            )
            public_pubkey = public_t.get_pubkey()
            payer.connect_peer(public_t)
            self._wait_node_announcement(payer, public_pubkey)
            payer.get_client().open_channel(
                {
                    "pubkey": public_pubkey,
                    "funding_amount": hex(500 * CKB),
                    "public": False,
                }
            )
            self.wait_for_channel_state(
                payer.get_client(), public_pubkey, "ChannelReady"
            )
            (
                alice_key,
                alice,
                alice_lock,
                _,
                operator_lock,
                treasury_lock,
            ) = self._create_wallet_roles(public_t)
            amount = 50 * CKB
            preimage = "0x" + "53" * 32
            payment_hash = calculate_payment_hash(preimage, "ckb_hash")

            with HostedWallet(
                public_t,
                ckb.url,
                operator_token,
                self.hosted_wallet_assets,
                clock_env=self.cluster_clock.process_env(),
            ) as wallet:
                wallet.configure_chain(self)
                opened = wallet.call(
                    "open",
                    timeout=120,
                    params=self._hosted_open_params(
                        public_pubkey,
                        alice_lock,
                        wallet,
                        funding_amount=500 * CKB,
                        public=False,
                    ),
                )
                channel_id = opened["channel_id"]
                funding_hash = wallet.tenant_rpc(
                    "submit_signed_funding_tx",
                    {
                        "channel_id": channel_id,
                        "signed_funding_tx": sign_wallet_funding(
                            self, opened["unsigned_funding_tx"], alice_key
                        ),
                    },
                )["funding_tx_hash"]
                _, funding = self._wait_for_hosted_channel(
                    wallet, channel_id, funding_hash
                )
                now_ms = self.cluster_clock.now_ms()
                wallet.call(
                    "authorize_invoice",
                    channel_id=channel_id,
                    preimage=preimage,
                    terms={
                        "payment_hash": payment_hash,
                        "hash_algorithm": "ckb_hash",
                        "inbound": True,
                        "amount": amount,
                        "expires_at_ms": now_ms + 3_600_000,
                        "min_tlc_expiry_delta_ms": DAY_MS,
                        "max_tlc_expiry_ms": now_ms + 7 * DAY_MS + 3_600_000,
                    },
                )
                invoice = wallet.tenant_rpc(
                    "new_invoice",
                    {
                        "amount": hex(amount),
                        "currency": "Fibd",
                        "expiry": hex(3600),
                        "final_expiry_delta": hex(DAY_MS),
                        "allow_trampoline_routing": True,
                        "payment_hash": payment_hash,
                    },
                )
                payer.get_client().send_payment(
                    {
                        "invoice": invoice["invoice_address"],
                        "max_fee_amount": hex(CKB),
                        "tlc_expiry_limit": hex(7 * DAY_MS),
                    }
                )
                tlc = self._wait_for_inbound_tlc(
                    wallet, channel_id, payment_hash, amount
                )
                tlc_expiry_ms = int(tlc["expiry"], 16)
                sweep_plain_ckb(self, ckb, alice_key, alice_lock, treasury_lock)
                sweep_plain_ckb(self, ckb, public_key, operator_lock, treasury_lock)

                # 2. 强关确认承诺，按常规时钟顺序推进至过期且 >= 1x 延迟，等待 req_bal。
                self.node.stop_miner()
                rpc(
                    public_t.get_client().url,
                    "shutdown_channel",
                    [{"channel_id": channel_id, "force": True}],
                    token=operator_token,
                )
                commitment_hash = self._wait_for_pending_commitment(ckb, funding)
                info = self._confirm_and_inspect_commitment(
                    ckb, wallet, channel_id, funding, commitment_hash, proxy
                )
                commit_op = info["outpoint"]
                commit_fee = info["commit_fee"]
                self.cluster_clock.advance_to_ms(tlc_expiry_ms + 30_000)
                self._advance_to_epoch_and_median_time(
                    ckb, info["origin"] + 1, tlc_expiry_ms + 10_000
                )

                wait_deadline = time.monotonic() + 90
                req_bal = None
                while time.monotonic() < wait_deadline:
                    status = wallet.tenant_rpc(
                        "get_watchtower_signing_status", {"channel_id": channel_id}
                    )["status"]
                    assert status["type"] != "Backoff", status
                    if status["type"] == "ExternalFundingRequired":
                        assert (
                            status["content"]["key_purpose"]["type"] == "Settlement"
                        ), status
                        req_bal = status
                        break
                    time.sleep(0.2)
                assert req_bal is not None, "90 秒内未出现 0xFF req_bal"
                req_bal_seen_at = time.monotonic()
                assert_external_funding_expiry_since(req_bal, None)

                # 3. 预签 req_bal，并在距首次出现 < 10 秒内等待目标扫描静默 >= 2 秒。
                funded_bal = fund_ckb_self_funded(
                    req_bal["content"]["transaction"], alice_lock, fee=1000
                )
                presigned = wallet.call(
                    "claim",
                    channel_id=channel_id,
                    request_id=req_bal["request_id"],
                    transaction=funded_bal,
                    destination=alice_lock,
                    funding_input=None,
                    max_fee=MAX_FEE,
                    submit=False,
                )
                assert_complete_submit_params(
                    presigned, channel_id, req_bal["request_id"], funded_bal
                )
                saved_params = presigned["submit_params"]
                req_bal_tx_hash = presigned["tx_hash"]

                scan_cursor = proxy.request_cursor()
                quiet_since = time.monotonic()
                while True:
                    now_mono = time.monotonic()
                    cur = proxy.request_cursor()
                    counts = proxy_scan_activity_counts(
                        proxy,
                        scan_cursor,
                        cur,
                        info["lock"],
                        info["args_prefix"],
                        info["funding_lock"],
                    )
                    scan_cursor = cur
                    if (
                        counts["get_cells"]
                        + counts["get_block_median_time"]
                        + counts["get_transactions"]
                        > 0
                    ):
                        quiet_since = now_mono
                    elif now_mono - quiet_since >= 2.0:
                        align_age = now_mono - req_bal_seen_at
                        assert align_age < 10.0, f"调度对齐超时: age={align_age:.2f}s"
                        break
                    assert now_mono - req_bal_seen_at < 10.0, (
                        f"距 req_bal 首次出现已达 {now_mono - req_bal_seen_at:.2f}s，"
                        f"未获得 2 秒静默窗口: last_counts={counts}"
                    )
                    time.sleep(0.1)

                # 4. [c0, c1) 内连续执行 Applied -> AlreadyApplied -> create_preimage，并核实屏障计数全为 0。
                c0 = proxy.request_cursor()
                res1 = wallet.tenant_rpc("submit_watchtower_signature", saved_params)
                res2 = wallet.tenant_rpc("submit_watchtower_signature", saved_params)
                wallet.tenant_rpc(
                    "create_preimage",
                    {"payment_hash": payment_hash, "preimage": preimage},
                )
                c1 = proxy.request_cursor()
                barrier = proxy_scan_activity_counts(
                    proxy,
                    c0,
                    c1,
                    info["lock"],
                    info["args_prefix"],
                    info["funding_lock"],
                )
                assert barrier == {
                    "get_cells": 0,
                    "get_block_median_time": 0,
                    "get_transactions": 0,
                    "send_transaction": 0,
                }, barrier
                assert res1["type"] == "Applied", res1
                assert res2["type"] == "AlreadyApplied", res2

                # 5. 90 秒内等待切为新 req_tlc（无退避），验证零广播且旧参数重提被拒。
                req_tlc = self._wait_replacement_request(
                    wallet,
                    channel_id,
                    commit_op,
                    old_request_id=req_bal["request_id"],
                    expected_purpose="Tlc",
                    timeout=90,
                )
                assert_external_funding_expiry_since(req_tlc, None)
                assert (
                    proxy_send_tx_matching_raw(
                        proxy, c0, saved_params["signed_transaction"]
                    )
                    == []
                )
                assert proxy_send_tx_for_unlock(proxy, c0, commit_op, 0xFF) == []
                self._assert_tx_absent_on_chain(ckb, req_bal_tx_hash)
                retry_err = wallet.tenant_rpc(
                    "submit_watchtower_signature", saved_params, allow_error=True
                )
                assert NOT_FOUND_ERR in retry_err.get("message", ""), retry_err

                # 6. 充值 100 CKB 补资领 req_tlc，验证代理记录广播并确认，核对净到账。
                alice_reserve = self._top_up_wallet(
                    ckb, alice["address"]["testnet"], alice_lock, 100
                )
                funded_tlc = fund_ckb_claim(
                    self,
                    req_tlc["content"]["transaction"],
                    alice_reserve,
                    100 * CKB,
                    alice_lock,
                    alice_key,
                    1000,
                )
                tlc_submit_cursor = proxy.request_cursor()
                assert (
                    proxy_send_tx_matching_raw(
                        proxy,
                        c0,
                        saved_params["signed_transaction"],
                        until=tlc_submit_cursor,
                    )
                    == []
                )
                assert (
                    proxy_send_tx_for_unlock(
                        proxy, c0, commit_op, 0xFF, until=tlc_submit_cursor
                    )
                    == []
                )
                accepted = wallet.call(
                    "claim",
                    channel_id=channel_id,
                    request_id=req_tlc["request_id"],
                    transaction=funded_tlc,
                    destination=alice_lock,
                    funding_input=alice_reserve,
                    max_fee=MAX_FEE,
                )
                assert accepted["status"]["type"] == "Applied", accepted
                tlc_tx = self._confirm_hosted_settlement(
                    accepted, funded_tlc, [commit_op, alice_reserve]
                )
                assert (
                    proxy_send_tx_matching_raw(
                        proxy, c0, saved_params["signed_transaction"]
                    )
                    == []
                )
                assert proxy_send_tx_for_unlock(proxy, c0, commit_op, 0xFF) == []
                self._assert_tx_absent_on_chain(ckb, req_bal_tx_hash)
                assert (
                    len(
                        proxy_send_tx_matching_raw(proxy, tlc_submit_cursor, funded_tlc)
                    )
                    >= 1
                )
                derived1_args = bytes.fromhex(tlc_tx["outputs"][0]["lock"]["args"][2:])
                assert_commitment_args(derived1_args, "v1", derived=True)
                assert_commitment_args_prefix(derived1_args, info["args"])
                assert int(tlc_tx["outputs"][0]["capacity"], 16) == (
                    950 * CKB - commit_fee
                )
                tlc_w = SettlementWitness.from_hex(tlc_tx["witnesses"][0], version="v1")
                tlc_w.assert_single_tlc_claim([(payment_hash, amount)], preimage)
                assert tlc_w.remote_pubkey_hash != bytes(20)
                assert tlc_w.remote_amount == 450 * CKB
                assert tlc_w.local_pubkey_hash != bytes(20)
                assert tlc_w.local_amount == 500 * CKB
                assert_successor_settlement_hash(
                    derived1_args, tlc_w, remove_tlc_index=0
                )
                alice_net, fee_tlc = info["chain"].net_amounts(
                    tlc_tx, commit_op, [alice_lock]
                )
                assert 0 < fee_tlc <= MAX_FEE
                assert alice_net == [amount - fee_tlc]
                self.logger.info(
                    "WTPS-03 align_age_s=%.2f barrier=%s req_bal=%s req_tlc=%s "
                    "commit_fee=%d fee_tlc=%d",
                    align_age,
                    barrier,
                    req_bal["request_id"],
                    req_tlc["request_id"],
                    commit_fee,
                    fee_tlc,
                )
        finally:
            proxy.stop()

    # TEST-MAP: WTPS-04
    def test_expired_refundable_offered_tlc_not_bypassed_by_mature_balance(self):
        """
        1. 建立托管 500/500 CKB 私有通道，Public T 创建 50 CKB 持单发票（永不结算），Alice 授权出账付款至 Outbound: Committed。
        2. 清空双方备用纯 CKB，停挖矿，Public T 强关确认承诺，前跳时钟至过期并推进至 >= 1x 延迟且中位时间 >= tlc_expiry_ms + 10_000。
        3. 在 Alice 0 备用 CKB 下持续观察 >= 10 秒，验证仅返回 Tlc 超时退款模板、精确 required_expiry_since、with_preimage==0、request_id 不变且零 0xFF。
        4. 充值 100 CKB 并以 inputs[1].since = required_expiry_since 补资提交超时退款，核对 +50 CKB - fee_tlc、后继 950 CKB - F、HTLC=0。
        5. 自付提交 0xFF 余额结算并确认，核对 +450 CKB - fee_bal、后继 500 CKB - F、Public T 500 CKB 槽保留且发票未变 Paid。
        """
        # 拓扑：alice (hosted_wallet) --[500 CKB 私有 V2 托管]--> public_t (经 CkbRpcProxy)。
        # 1. 建立托管通道，Alice 向 Public T 付 50 CKB 持单发票（永不结算）。
        ckb = self.node.getClient()
        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            public_key = self.generate_account(2500)
            public_t, operator_token = start_hosted_public_node(
                self,
                public_key,
                ckb_rpc_url=proxy.url,
                watchtower_check_interval_seconds=3,
                p2p_port=self._alloc_extra_p2p_port(),
            )
            public_pubkey = public_t.get_pubkey()
            public_rpc = public_t.get_client().url
            (
                alice_key,
                alice,
                alice_lock,
                _,
                operator_lock,
                treasury_lock,
            ) = self._create_wallet_roles(public_t)
            amount = 50 * CKB
            payment_hash = calculate_payment_hash("0x" + "54" * 32, "ckb_hash")

            with HostedWallet(
                public_t,
                ckb.url,
                operator_token,
                self.hosted_wallet_assets,
                clock_env=self.cluster_clock.process_env(),
            ) as wallet:
                wallet.configure_chain(self)
                opened = wallet.call(
                    "open",
                    timeout=120,
                    params=self._hosted_open_params(
                        public_pubkey,
                        alice_lock,
                        wallet,
                        funding_amount=500 * CKB,
                        public=False,
                    ),
                )
                channel_id = opened["channel_id"]
                funding_hash = wallet.tenant_rpc(
                    "submit_signed_funding_tx",
                    {
                        "channel_id": channel_id,
                        "signed_funding_tx": sign_wallet_funding(
                            self, opened["unsigned_funding_tx"], alice_key
                        ),
                    },
                )["funding_tx_hash"]
                _, funding = self._wait_for_hosted_channel(
                    wallet, channel_id, funding_hash
                )
                inv = rpc(
                    public_rpc,
                    "new_invoice",
                    [
                        {
                            "amount": hex(amount),
                            "currency": "Fibd",
                            "expiry": hex(3600),
                            "final_expiry_delta": hex(DAY_MS),
                            "payment_hash": payment_hash,
                        }
                    ],
                    token=operator_token,
                )
                now_ms = self.cluster_clock.now_ms()
                wallet.call(
                    "authorize_payment",
                    channel_id=channel_id,
                    terms={
                        "payment_hash": payment_hash,
                        "hash_algorithm": "ckb_hash",
                        "inbound": False,
                        "amount": amount,
                        "expires_at_ms": now_ms + 3_600_000,
                        "min_tlc_expiry_delta_ms": 60_000,
                        "max_tlc_expiry_ms": now_ms + 7 * DAY_MS + 3_600_000,
                    },
                )
                wallet.tenant_rpc(
                    "send_payment",
                    {
                        "invoice": inv["invoice_address"],
                        "max_fee_amount": "0x0",
                        "tlc_expiry_limit": hex(7 * DAY_MS),
                    },
                )
                tlc = self._wait_for_outbound_tlc(
                    wallet, public_t, operator_token, channel_id, payment_hash, amount
                )
                tlc_expiry_ms = int(tlc["expiry"], 16)

                # 2. 清空双方备用纯 CKB，停挖矿强关确认，前跳时钟至过期且 >= 1x 延迟。
                sweep_plain_ckb(self, ckb, alice_key, alice_lock, treasury_lock)
                sweep_plain_ckb(self, ckb, public_key, operator_lock, treasury_lock)
                self.node.stop_miner()
                rpc(
                    public_rpc,
                    "shutdown_channel",
                    [{"channel_id": channel_id, "force": True}],
                    token=operator_token,
                )
                commitment_hash = self._wait_for_pending_commitment(ckb, funding)
                info = self._confirm_and_inspect_commitment(
                    ckb, wallet, channel_id, funding, commitment_hash, proxy
                )
                commit_op = info["outpoint"]
                commit_fee = info["commit_fee"]
                self.cluster_clock.advance_to_ms(tlc_expiry_ms + 30_000)
                self._advance_to_epoch_and_median_time(
                    ckb, info["origin"] + 1, tlc_expiry_ms + 10_000
                )

                # 3. 持续观察 >= 10 秒，验证仅返回 Tlc 超时退款模板与精确 required_expiry_since，零 0xFF。
                expected_since = hex(0x4000_0000_0000_0000 | (tlc_expiry_ms // 1000))
                req_tlc = self._wait_for_watchtower_request(
                    wallet,
                    channel_id,
                    commit_op,
                    key_purpose_type="Tlc",
                    reject_purpose_types=("Settlement",),
                    reject_backoff=True,
                    timeout=60,
                )
                assert_external_funding_expiry_since(req_tlc, expected_since)
                req_tlc_tx = req_tlc["content"]["transaction"]
                tmpl_w = SettlementWitness.from_hex(
                    req_tlc_tx["witnesses"][0], version="v1"
                )
                assert len(tmpl_w.unlocks) == 1 and tmpl_w.unlocks[0].preimage is None
                obs_elapsed, _, samples, obs_cursor = self._observe_status_window(
                    wallet,
                    channel_id,
                    proxy,
                    info["lock"],
                    info["args_prefix"],
                    min_seconds=10.0,
                    expected_type="ExternalFundingRequired",
                    expected_purpose="Tlc",
                    expected_request_id=req_tlc["request_id"],
                    expected_status=req_tlc,
                )
                assert (
                    proxy_send_tx_for_unlock(proxy, obs_cursor, commit_op, 0xFF) == []
                )
                assert (
                    proxy_send_tx_for_unlock(proxy, info["cursor"], commit_op, 0xFF)
                    == []
                )

                # 4. 充值 100 CKB 并附 inputs[1].since = required_expiry_since 提交超时退款。
                alice_reserve = self._top_up_wallet(
                    ckb, alice["address"]["testnet"], alice_lock, 100
                )
                funded_tlc = fund_ckb_claim(
                    self,
                    req_tlc_tx,
                    alice_reserve,
                    100 * CKB,
                    alice_lock,
                    alice_key,
                    1000,
                    input_since=expected_since,
                )
                accepted_tlc = wallet.call(
                    "claim",
                    channel_id=channel_id,
                    request_id=req_tlc["request_id"],
                    transaction=funded_tlc,
                    destination=alice_lock,
                    funding_input=alice_reserve,
                    max_fee=MAX_FEE,
                )
                assert accepted_tlc["status"]["type"] == "Applied", accepted_tlc
                tlc_tx = self._confirm_hosted_settlement(
                    accepted_tlc, funded_tlc, [commit_op, alice_reserve]
                )
                derived1_op = {"tx_hash": tlc_tx["hash"], "index": "0x0"}
                derived1_args = bytes.fromhex(tlc_tx["outputs"][0]["lock"]["args"][2:])
                assert_commitment_args(derived1_args, "v1", derived=True)
                assert_commitment_args_prefix(derived1_args, info["args"])
                assert int(tlc_tx["outputs"][0]["capacity"], 16) == (
                    950 * CKB - commit_fee
                )
                tlc_w = SettlementWitness.from_hex(tlc_tx["witnesses"][0], version="v1")
                assert len(tlc_w.tlcs) == 1 and tlc_w.unlocks[0].preimage is None
                assert_successor_settlement_hash(
                    derived1_args, tlc_w, remove_tlc_index=0
                )
                assert (
                    proxy_send_tx_for_unlock(proxy, info["cursor"], commit_op, 0xFF)
                    == []
                )
                alice_net_tlc, fee_tlc = info["chain"].net_amounts(
                    tlc_tx, commit_op, [alice_lock]
                )
                assert 0 < fee_tlc <= MAX_FEE
                assert alice_net_tlc == [amount - fee_tlc]

                # 5. 自付提交 0xFF 余额结算并核对双方结果。
                req_bal = self._wait_for_watchtower_request(
                    wallet,
                    channel_id,
                    derived1_op,
                    key_purpose_type="Settlement",
                    reject_purpose_types=("Tlc",),
                    reject_backoff=True,
                    timeout=60,
                )
                assert_external_funding_expiry_since(req_bal, None)
                funded_bal = fund_ckb_self_funded(
                    req_bal["content"]["transaction"], alice_lock, fee=1000
                )
                accepted_bal = wallet.call(
                    "claim",
                    channel_id=channel_id,
                    request_id=req_bal["request_id"],
                    transaction=funded_bal,
                    destination=alice_lock,
                    funding_input=None,
                    max_fee=MAX_FEE,
                )
                assert accepted_bal["status"]["type"] == "Applied", accepted_bal
                bal_tx = self._confirm_hosted_settlement(
                    accepted_bal, funded_bal, [derived1_op]
                )
                bal_w = SettlementWitness.from_hex(bal_tx["witnesses"][0], version="v1")
                assert bal_w.tlcs == [] and bal_w.unlocks[0].unlock_type == 0xFF
                assert bal_w.remote_amount == 500 * CKB
                assert bal_w.remote_pubkey_hash != bytes(20)
                derived2_args = bytes.fromhex(bal_tx["outputs"][0]["lock"]["args"][2:])
                assert_commitment_args(derived2_args, "v1", derived=True)
                assert_commitment_args_prefix(derived2_args, info["args"])
                assert_successor_settlement_hash(derived2_args, bal_w, zero_slot=1)
                assert int(bal_tx["outputs"][0]["capacity"], 16) == (
                    500 * CKB - commit_fee
                )
                alice_net_bal, fee_bal = info["chain"].net_amounts(
                    bal_tx, derived1_op, [alice_lock]
                )
                assert 0 < fee_bal <= MAX_FEE
                assert alice_net_bal == [450 * CKB - fee_bal]
                pub_inv = rpc(
                    public_rpc,
                    "get_invoice",
                    [{"payment_hash": payment_hash}],
                    token=operator_token,
                )
                assert pub_inv["status"] != "Paid", pub_inv
                self.logger.info(
                    "WTPS-04 obs_s=%.2f samples=%d commit_fee=%d fee_tlc=%d fee_bal=%d inv=%s",
                    obs_elapsed,
                    samples,
                    commit_fee,
                    fee_tlc,
                    fee_bal,
                    pub_inv["status"],
                )
        finally:
            proxy.stop()

    # TEST-MAP: WTPS-05
    def test_sdk_rejects_premature_settlement_inbound_for_remote_true(self):
        """
        1. 建立两段 500 CKB 私有通道，payer 向 Alice 付 50 CKB 入账持单，清空双方备用纯 CKB。
        2. 停挖矿，强关前核实 funding 仍 live 且恢复窗口充裕，仅调用 authorize_preimage_release_only（不调 create_preimage）。
        3. Public T 强关（for_remote=true）并确认承诺，前跳时钟至过期并推进至 >= 1x 延迟与中位时间达标。
        4. 将真实 Watchtower 发出的非终态 0xFF 模板送入 hosted_wallet，验证 SDK 拒签且零提交、零广播、承诺 Cell 仍 live。
        """
        # 拓扑：payer (fiber1) --[500 CKB 私有]--> public_t (经 CkbRpcProxy) <-- WatchtowerStatusProxy -- alice (hosted_wallet, --ckb-rpc 直连)。
        # 1. 建立两段 500 CKB 私有通道并锁定 50 CKB 入账持单，清空双方备用纯 CKB。
        ckb = self.node.getClient()
        payer = self.fiber1
        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            public_t = None
            try:
                public_key = self.generate_account(2500)
                public_t, operator_token = start_hosted_public_node(
                    self,
                    public_key,
                    ckb_rpc_url=proxy.url,
                    watchtower_check_interval_seconds=3,
                    p2p_port=self._alloc_extra_p2p_port(),
                )
                public_pubkey = public_t.get_pubkey()
                payer.connect_peer(public_t)
                self._wait_node_announcement(payer, public_pubkey)
                payer.get_client().open_channel(
                    {
                        "pubkey": public_pubkey,
                        "funding_amount": hex(500 * CKB),
                        "public": False,
                    }
                )
                self.wait_for_channel_state(
                    payer.get_client(), public_pubkey, "ChannelReady"
                )
                (
                    alice_key,
                    _,
                    alice_lock,
                    _,
                    operator_lock,
                    treasury_lock,
                ) = self._create_wallet_roles(public_t)
                amount = 50 * CKB
                preimage = "0x" + "5a" * 32
                payment_hash = calculate_payment_hash(preimage, "ckb_hash")

                with WatchtowerStatusProxy(public_t.get_client().url) as status_proxy:
                    with HostedWallet(
                        public_t,
                        ckb.url,
                        operator_token,
                        self.hosted_wallet_assets,
                        rpc_url=status_proxy.url,
                        clock_env=self.cluster_clock.process_env(),
                    ) as wallet:
                        wallet.configure_chain(self)
                        opened = wallet.call(
                            "open",
                            timeout=120,
                            params=self._hosted_open_params(
                                public_pubkey,
                                alice_lock,
                                wallet,
                                funding_amount=500 * CKB,
                                public=False,
                            ),
                        )
                        channel_id = opened["channel_id"]
                        funding_hash = wallet.tenant_rpc(
                            "submit_signed_funding_tx",
                            {
                                "channel_id": channel_id,
                                "signed_funding_tx": sign_wallet_funding(
                                    self, opened["unsigned_funding_tx"], alice_key
                                ),
                            },
                        )["funding_tx_hash"]
                        _, funding = self._wait_for_hosted_channel(
                            wallet, channel_id, funding_hash
                        )
                        now_ms = self.cluster_clock.now_ms()
                        wallet.call(
                            "authorize_invoice",
                            channel_id=channel_id,
                            preimage=preimage,
                            terms={
                                "payment_hash": payment_hash,
                                "hash_algorithm": "ckb_hash",
                                "inbound": True,
                                "amount": amount,
                                "expires_at_ms": now_ms + 3_600_000,
                                "min_tlc_expiry_delta_ms": DAY_MS,
                                "max_tlc_expiry_ms": now_ms + 7 * DAY_MS + 3_600_000,
                            },
                        )
                        invoice = wallet.tenant_rpc(
                            "new_invoice",
                            {
                                "amount": hex(amount),
                                "currency": "Fibd",
                                "expiry": hex(3600),
                                "final_expiry_delta": hex(DAY_MS),
                                "allow_trampoline_routing": True,
                                "payment_hash": payment_hash,
                            },
                        )
                        payer.get_client().send_payment(
                            {
                                "invoice": invoice["invoice_address"],
                                "max_fee_amount": hex(CKB),
                                "tlc_expiry_limit": hex(7 * DAY_MS),
                            }
                        )
                        tlc = self._wait_for_inbound_tlc(
                            wallet, channel_id, payment_hash, amount
                        )
                        tlc_expiry_ms = int(tlc["expiry"], 16)
                        sweep_plain_ckb(self, ckb, alice_key, alice_lock, treasury_lock)
                        sweep_plain_ckb(
                            self, ckb, public_key, operator_lock, treasury_lock
                        )

                        # 2. 强关前核实 funding 仍 live 且恢复窗口充裕，仅本地 authorize_preimage_release_only（不调 create_preimage）。
                        self.node.stop_miner()
                        assert (
                            ckb.get_live_cell(funding["index"], funding["tx_hash"])[
                                "status"
                            ]
                            == "live"
                        )
                        epoch_duration_ms = (
                            int(ckb.get_consensus()["epoch_duration_target"], 16) * 1000
                        )
                        assert tlc_expiry_ms - self.cluster_clock.now_ms() > max(
                            epoch_duration_ms, 18 * 60 * 60 * 1000
                        )
                        wallet.call(
                            "authorize_preimage_release_only",
                            channel_id=channel_id,
                            payment_hash=payment_hash,
                            preimage=preimage,
                        )

                        # 3. Public T 强关（for_remote=true）确认承诺，前跳时钟至过期并推进至 >= 1x 延迟。
                        rpc(
                            public_t.get_client().url,
                            "shutdown_channel",
                            [{"channel_id": channel_id, "force": True}],
                            token=operator_token,
                        )
                        commitment_hash = self._wait_for_pending_commitment(
                            ckb, funding
                        )
                        info = self._confirm_and_inspect_commitment(
                            ckb, wallet, channel_id, funding, commitment_hash, proxy
                        )
                        commit_op = info["outpoint"]
                        c0 = info["cursor"]
                        self.cluster_clock.advance_to_ms(tlc_expiry_ms + 30_000)
                        self._advance_to_epoch_and_median_time(
                            ckb, info["origin"] + 1, tlc_expiry_ms + 10_000
                        )

                        # 4. 校验 SDK 拒签真实 0xFF 模板，且零提交、零广播、承诺 Cell 仍 live。
                        req_bal = self._wait_for_watchtower_request(
                            wallet,
                            channel_id,
                            commit_op,
                            key_purpose_type="Settlement",
                            reject_purpose_types=("Tlc",),
                            reject_backoff=True,
                            timeout=60,
                        )
                        assert_external_funding_expiry_since(req_bal, None)
                        w = SettlementWitness.from_hex(
                            req_bal["content"]["transaction"]["witnesses"][0],
                            version="v1",
                        )
                        assert w.unlocks[0].unlock_type == 0xFF, w.unlocks
                        funded_bal = fund_ckb_self_funded(
                            req_bal["content"]["transaction"], alice_lock, fee=1000
                        )
                        err = wallet.call(
                            "claim",
                            channel_id=channel_id,
                            request_id=req_bal["request_id"],
                            transaction=funded_bal,
                            destination=alice_lock,
                            funding_input=None,
                            max_fee=MAX_FEE,
                            allow_error=True,
                        )
                        assert (
                            isinstance(err, str) and ERR_CLAIMABLE_INBOUND in err
                        ), err
                        assert status_proxy.submit_count() == 0
                        assert (
                            self._send_tx_spending_outpoint(proxy, c0, commit_op) == []
                        )
                        assert (
                            ckb.get_live_cell(commit_op["index"], commit_op["tx_hash"])[
                                "status"
                            ]
                            == "live"
                        )
                        self.logger.info(
                            "WTPS-05(A) for_remote=true commit=%s", commitment_hash
                        )
            finally:
                if public_t is not None:
                    public_t.stop()
        finally:
            proxy.stop()

    # TEST-MAP: WTPS-05
    def test_sdk_rejects_premature_settlement_inbound_for_remote_false(self):
        """
        1. 建立两段 500 CKB 私有通道，payer 向 Alice 付 50 CKB 入账持单，清空双方备用纯 CKB 并记录 for_remote=false 公钥哈希。
        2. 停挖矿，强关前核实 funding 仍 live 且恢复窗口充裕，仅调用 authorize_preimage_release_only（不调 create_preimage）。
        3. Alice 经租户 RPC 强关（for_remote=false）确认承诺并核实 args[0..20]，前跳时钟至过期并推进至 >= 1x 延迟。
        4. 将真实 Watchtower 发出的非终态 0xFE 模板送入 hosted_wallet，验证 SDK 拒签且零提交、零广播、承诺 Cell 仍 live。
        """
        # 拓扑：payer (fiber1) --[500 CKB 私有]--> public_t (经 CkbRpcProxy) <-- WatchtowerStatusProxy -- alice (hosted_wallet, 租户强关 for_remote=false)。
        # 1. 建立两段 500 CKB 私有通道并锁定 50 CKB 入账持单，清空双方备用纯 CKB。
        ckb = self.node.getClient()
        payer = self.fiber1
        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            public_t = None
            try:
                public_key = self.generate_account(2500)
                public_t, operator_token = start_hosted_public_node(
                    self,
                    public_key,
                    ckb_rpc_url=proxy.url,
                    watchtower_check_interval_seconds=3,
                    p2p_port=self._alloc_extra_p2p_port(),
                )
                public_pubkey = public_t.get_pubkey()
                payer.connect_peer(public_t)
                self._wait_node_announcement(payer, public_pubkey)
                payer.get_client().open_channel(
                    {
                        "pubkey": public_pubkey,
                        "funding_amount": hex(500 * CKB),
                        "public": False,
                    }
                )
                self.wait_for_channel_state(
                    payer.get_client(), public_pubkey, "ChannelReady"
                )
                (
                    alice_key,
                    _,
                    alice_lock,
                    _,
                    operator_lock,
                    treasury_lock,
                ) = self._create_wallet_roles(public_t)
                amount = 50 * CKB
                preimage = "0x" + "5b" * 32
                payment_hash = calculate_payment_hash(preimage, "ckb_hash")

                with WatchtowerStatusProxy(public_t.get_client().url) as status_proxy:
                    with HostedWallet(
                        public_t,
                        ckb.url,
                        operator_token,
                        self.hosted_wallet_assets,
                        rpc_url=status_proxy.url,
                        clock_env=self.cluster_clock.process_env(),
                    ) as wallet:
                        wallet.configure_chain(self)
                        opened = wallet.call(
                            "open",
                            timeout=120,
                            params=self._hosted_open_params(
                                public_pubkey,
                                alice_lock,
                                wallet,
                                funding_amount=500 * CKB,
                                public=False,
                            ),
                        )
                        channel_id = opened["channel_id"]
                        funding_hash = wallet.tenant_rpc(
                            "submit_signed_funding_tx",
                            {
                                "channel_id": channel_id,
                                "signed_funding_tx": sign_wallet_funding(
                                    self, opened["unsigned_funding_tx"], alice_key
                                ),
                            },
                        )["funding_tx_hash"]
                        _, funding = self._wait_for_hosted_channel(
                            wallet, channel_id, funding_hash
                        )
                        now_ms = self.cluster_clock.now_ms()
                        wallet.call(
                            "authorize_invoice",
                            channel_id=channel_id,
                            preimage=preimage,
                            terms={
                                "payment_hash": payment_hash,
                                "hash_algorithm": "ckb_hash",
                                "inbound": True,
                                "amount": amount,
                                "expires_at_ms": now_ms + 3_600_000,
                                "min_tlc_expiry_delta_ms": DAY_MS,
                                "max_tlc_expiry_ms": now_ms + 7 * DAY_MS + 3_600_000,
                            },
                        )
                        invoice = wallet.tenant_rpc(
                            "new_invoice",
                            {
                                "amount": hex(amount),
                                "currency": "Fibd",
                                "expiry": hex(3600),
                                "final_expiry_delta": hex(DAY_MS),
                                "allow_trampoline_routing": True,
                                "payment_hash": payment_hash,
                            },
                        )
                        payer.get_client().send_payment(
                            {
                                "invoice": invoice["invoice_address"],
                                "max_fee_amount": hex(CKB),
                                "tlc_expiry_limit": hex(7 * DAY_MS),
                            }
                        )
                        tlc = self._wait_for_inbound_tlc(
                            wallet, channel_id, payment_hash, amount
                        )
                        tlc_expiry_ms = int(tlc["expiry"], 16)
                        sweep_plain_ckb(self, ckb, alice_key, alice_lock, treasury_lock)
                        sweep_plain_ckb(
                            self, ckb, public_key, operator_lock, treasury_lock
                        )
                        records = wallet.call(
                            "recovery_commitments", channel_id=channel_id
                        )
                        local_pkh_20 = next(
                            r["lock_args_prefix_20"]
                            for r in records
                            if not r["for_remote"]
                        )
                        remote_pkh_20 = next(
                            r["lock_args_prefix_20"] for r in records if r["for_remote"]
                        )
                        assert local_pkh_20 != remote_pkh_20

                        # 2. 强关前核实 funding 仍 live 且恢复窗口充裕，仅本地 authorize_preimage_release_only（不调 create_preimage）。
                        self.node.stop_miner()
                        assert (
                            ckb.get_live_cell(funding["index"], funding["tx_hash"])[
                                "status"
                            ]
                            == "live"
                        )
                        epoch_duration_ms = (
                            int(ckb.get_consensus()["epoch_duration_target"], 16) * 1000
                        )
                        assert tlc_expiry_ms - self.cluster_clock.now_ms() > max(
                            epoch_duration_ms, 18 * 60 * 60 * 1000
                        )
                        wallet.call(
                            "authorize_preimage_release_only",
                            channel_id=channel_id,
                            payment_hash=payment_hash,
                            preimage=preimage,
                        )

                        # 3. Alice 经租户 RPC 强关（for_remote=false）确认承诺并核实 args[0..20]，前跳时钟至过期并推进至 >= 1x 延迟。
                        wallet.tenant_rpc(
                            "shutdown_channel",
                            {"channel_id": channel_id, "force": True},
                        )
                        commitment_hash = self._wait_for_pending_commitment(
                            ckb, funding
                        )
                        info = self._confirm_and_inspect_commitment(
                            ckb, wallet, channel_id, funding, commitment_hash, proxy
                        )
                        assert "0x" + info["args"][:20].hex() == local_pkh_20
                        commit_op = info["outpoint"]
                        c0 = info["cursor"]
                        self.cluster_clock.advance_to_ms(tlc_expiry_ms + 30_000)
                        self._advance_to_epoch_and_median_time(
                            ckb, info["origin"] + 1, tlc_expiry_ms + 10_000
                        )

                        # 4. 校验 SDK 拒签真实 0xFE 模板，且零提交、零广播、承诺 Cell 仍 live。
                        req_bal = self._wait_for_watchtower_request(
                            wallet,
                            channel_id,
                            commit_op,
                            key_purpose_type="Settlement",
                            reject_purpose_types=("Tlc",),
                            reject_backoff=True,
                            timeout=60,
                        )
                        assert_external_funding_expiry_since(req_bal, None)
                        w = SettlementWitness.from_hex(
                            req_bal["content"]["transaction"]["witnesses"][0],
                            version="v1",
                        )
                        assert w.unlocks[0].unlock_type == 0xFE, w.unlocks
                        funded_bal = fund_ckb_self_funded(
                            req_bal["content"]["transaction"], alice_lock, fee=1000
                        )
                        err = wallet.call(
                            "claim",
                            channel_id=channel_id,
                            request_id=req_bal["request_id"],
                            transaction=funded_bal,
                            destination=alice_lock,
                            funding_input=None,
                            max_fee=MAX_FEE,
                            allow_error=True,
                        )
                        assert (
                            isinstance(err, str) and ERR_CLAIMABLE_INBOUND in err
                        ), err
                        assert status_proxy.submit_count() == 0
                        assert (
                            self._send_tx_spending_outpoint(proxy, c0, commit_op) == []
                        )
                        assert (
                            ckb.get_live_cell(commit_op["index"], commit_op["tx_hash"])[
                                "status"
                            ]
                            == "live"
                        )
                        self.logger.info(
                            "WTPS-05(B) for_remote=false commit=%s", commitment_hash
                        )
            finally:
                if public_t is not None:
                    public_t.stop()
        finally:
            proxy.stop()

    # TEST-MAP: WTPS-05
    def test_sdk_rejects_premature_settlement_outbound_refundable_tlc(self):
        """
        1. 建立托管 500/500 CKB 私有通道，Alice 向 Public T 付 50 CKB 持单（不结算），清空双方备用纯 CKB。
        2. 停挖矿，Public T 强关（for_remote=true）确认承诺，前跳时钟至过期并推进至 >= 1x 延迟。
        3. 透传取真实超时 req_tlc 提取 body 核对哈希后构造非终态 0xFF 候选模板并由代理注入，验证 SDK 拒签。
        4. 切回透传用 100 CKB + required_expiry_since + submit=false 对原始 req_tlc 做完整参数对照，核对零提交、零广播且承诺 Cell 仍 live。
        """
        # 拓扑：alice (hosted_wallet, --ckb-rpc 直连) -- WatchtowerStatusProxy --> public_t (经 CkbRpcProxy)。
        # 1. 建立托管通道，Alice 向 Public T 付 50 CKB 持单（不结算），清空双方备用纯 CKB。
        ckb = self.node.getClient()
        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            public_t = None
            try:
                public_key = self.generate_account(2500)
                public_t, operator_token = start_hosted_public_node(
                    self,
                    public_key,
                    ckb_rpc_url=proxy.url,
                    watchtower_check_interval_seconds=3,
                    p2p_port=self._alloc_extra_p2p_port(),
                )
                public_pubkey = public_t.get_pubkey()
                public_rpc = public_t.get_client().url
                (
                    alice_key,
                    alice,
                    alice_lock,
                    _,
                    operator_lock,
                    treasury_lock,
                ) = self._create_wallet_roles(public_t)
                amount = 50 * CKB
                payment_hash = calculate_payment_hash("0x" + "5c" * 32, "ckb_hash")

                with WatchtowerStatusProxy(public_rpc) as status_proxy:
                    with HostedWallet(
                        public_t,
                        ckb.url,
                        operator_token,
                        self.hosted_wallet_assets,
                        rpc_url=status_proxy.url,
                        clock_env=self.cluster_clock.process_env(),
                    ) as wallet:
                        wallet.configure_chain(self)
                        opened = wallet.call(
                            "open",
                            timeout=120,
                            params=self._hosted_open_params(
                                public_pubkey,
                                alice_lock,
                                wallet,
                                funding_amount=500 * CKB,
                                public=False,
                            ),
                        )
                        channel_id = opened["channel_id"]
                        funding_hash = wallet.tenant_rpc(
                            "submit_signed_funding_tx",
                            {
                                "channel_id": channel_id,
                                "signed_funding_tx": sign_wallet_funding(
                                    self, opened["unsigned_funding_tx"], alice_key
                                ),
                            },
                        )["funding_tx_hash"]
                        _, funding = self._wait_for_hosted_channel(
                            wallet, channel_id, funding_hash
                        )
                        inv = rpc(
                            public_rpc,
                            "new_invoice",
                            [
                                {
                                    "amount": hex(amount),
                                    "currency": "Fibd",
                                    "expiry": hex(3600),
                                    "final_expiry_delta": hex(DAY_MS),
                                    "payment_hash": payment_hash,
                                }
                            ],
                            token=operator_token,
                        )
                        now_ms = self.cluster_clock.now_ms()
                        wallet.call(
                            "authorize_payment",
                            channel_id=channel_id,
                            terms={
                                "payment_hash": payment_hash,
                                "hash_algorithm": "ckb_hash",
                                "inbound": False,
                                "amount": amount,
                                "expires_at_ms": now_ms + 3_600_000,
                                "min_tlc_expiry_delta_ms": 60_000,
                                "max_tlc_expiry_ms": now_ms + 7 * DAY_MS + 3_600_000,
                            },
                        )
                        wallet.tenant_rpc(
                            "send_payment",
                            {
                                "invoice": inv["invoice_address"],
                                "max_fee_amount": "0x0",
                                "tlc_expiry_limit": hex(7 * DAY_MS),
                            },
                        )
                        tlc = self._wait_for_outbound_tlc(
                            wallet,
                            public_t,
                            operator_token,
                            channel_id,
                            payment_hash,
                            amount,
                        )
                        tlc_expiry_ms = int(tlc["expiry"], 16)
                        sweep_plain_ckb(self, ckb, alice_key, alice_lock, treasury_lock)
                        sweep_plain_ckb(
                            self, ckb, public_key, operator_lock, treasury_lock
                        )

                        # 2. 停挖矿，Public T 强关（for_remote=true）确认承诺，前跳时钟至过期并推进至 >= 1x 延迟。
                        self.node.stop_miner()
                        rpc(
                            public_rpc,
                            "shutdown_channel",
                            [{"channel_id": channel_id, "force": True}],
                            token=operator_token,
                        )
                        commit_c = self._wait_for_pending_commitment(ckb, funding)
                        info = self._confirm_and_inspect_commitment(
                            ckb, wallet, channel_id, funding, commit_c, proxy
                        )
                        commit_op = info["outpoint"]
                        c0 = info["cursor"]
                        self.cluster_clock.advance_to_ms(tlc_expiry_ms + 30_000)
                        self._advance_to_epoch_and_median_time(
                            ckb, info["origin"] + 1, tlc_expiry_ms + 10_000
                        )

                        # 3. 透传取真实超时 req_tlc 构造非终态 0xFF 候选模板并注入，验证 SDK 拒签。
                        req_tlc = self._wait_for_watchtower_request(
                            wallet,
                            channel_id,
                            commit_op,
                            key_purpose_type="Tlc",
                            reject_purpose_types=("Settlement",),
                            reject_backoff=True,
                            timeout=60,
                        )
                        expected_since = hex(
                            0x4000_0000_0000_0000 | (tlc_expiry_ms // 1000)
                        )
                        assert_external_funding_expiry_since(req_tlc, expected_since)
                        # fiber-types/src/watchtower.rs:200：tlc_type = (hash_algorithm << 1) | is_received。
                        # 本用例为 CkbHash(0)、for_remote=true 下的 Alice 出账 TLC（onchain.rs:202 判 !inbound -> is_received=0）。
                        candidate_status = build_premature_settlement_template(
                            req_tlc,
                            commit_op,
                            info["lock"],
                            info["commit_cap"],
                            expected_payment_hash=payment_hash,
                            expected_tlc_amount=amount,
                            expected_tlc_type=0,
                            expected_local_amount=450 * CKB,
                            expected_remote_amount=500 * CKB,
                            unlock_type=0xFF,
                        )
                        assert candidate_status["required_expiry_since"] is None
                        status_proxy.set_status_override(candidate_status)
                        funded_cand = fund_ckb_self_funded(
                            candidate_status["content"]["transaction"],
                            alice_lock,
                            fee=1000,
                        )
                        err_c = wallet.call(
                            "claim",
                            channel_id=channel_id,
                            request_id=req_tlc["request_id"],
                            transaction=funded_cand,
                            destination=alice_lock,
                            funding_input=None,
                            max_fee=MAX_FEE,
                            allow_error=True,
                        )
                        assert (
                            isinstance(err_c, str) and ERR_REFUNDABLE_OUTBOUND in err_c
                        ), err_c

                        # 4. 切回透传并对原始 req_tlc 以 submit=false 做完整参数对照，核对零提交零广播与承诺 live。
                        status_proxy.set_status_override(None)
                        alice_reserve = self._top_up_wallet(
                            ckb, alice["address"]["testnet"], alice_lock, 100
                        )
                        funded_tlc = fund_ckb_claim(
                            self,
                            req_tlc["content"]["transaction"],
                            alice_reserve,
                            100 * CKB,
                            alice_lock,
                            alice_key,
                            1000,
                            input_since=expected_since,
                        )
                        ctrl = wallet.call(
                            "claim",
                            channel_id=channel_id,
                            request_id=req_tlc["request_id"],
                            transaction=funded_tlc,
                            destination=alice_lock,
                            funding_input=alice_reserve,
                            max_fee=MAX_FEE,
                            submit=False,
                        )
                        assert_complete_submit_params(
                            ctrl, channel_id, req_tlc["request_id"], funded_tlc
                        )
                        assert status_proxy.submit_count() == 0
                        assert (
                            self._send_tx_spending_outpoint(proxy, c0, commit_op) == []
                        )
                        self._assert_tx_absent_on_chain(ckb, ctrl["tx_hash"])
                        assert (
                            ckb.get_live_cell(commit_op["index"], commit_op["tx_hash"])[
                                "status"
                            ]
                            == "live"
                        )
                        self.logger.info(
                            "WTPS-05(C) commit=%s ctrl_tx=%s", commit_c, ctrl["tx_hash"]
                        )
            finally:
                if public_t is not None:
                    public_t.stop()
        finally:
            proxy.stop()

    # TEST-MAP: WTPS-06
    def test_hosted_terminal_final_party_sweep_after_counterparty_settles(self):
        """
        1. 建立托管 500/500 CKB 私有通道，Alice 向 Public T 付 50 CKB 持单（不结算），清空 Alice 纯 CKB、为 Public T 保留 100 CKB。
        2. 停挖矿，Public T 强关确认承诺，前跳时钟至过期并推进至 >= 1x 延迟且中位时间 >= tlc_expiry_ms + 10_000。
        3. 等待 Public T 诚实 Watchtower 先结算自身 500 CKB 余额槽并确认，核对衍生 Cell（对端 36B 槽归零、残留过期 TLC）。
        4. Alice 以 0 备用 CKB、不附时间戳输入完成单输出 0xFF 终态扫尾，核对双方精确净到账与衍生 Cell 变 unknown。
        """
        # 拓扑：alice (hosted_wallet) --[500 CKB 私有 V2 托管]--> public_t (经 CkbRpcProxy, 保留 100 CKB 备用)。
        # 1. 建立托管通道，Alice 付 Public T 50 CKB 持单，清空 Alice、为 Public T 保留 100 CKB。
        ckb = self.node.getClient()
        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            public_key = self.generate_account(2500)
            public_t, operator_token = start_hosted_public_node(
                self,
                public_key,
                ckb_rpc_url=proxy.url,
                watchtower_check_interval_seconds=3,
                p2p_port=self._alloc_extra_p2p_port(),
            )
            public_pubkey = public_t.get_pubkey()
            public_rpc = public_t.get_client().url
            (
                alice_key,
                _,
                alice_lock,
                operator,
                operator_lock,
                treasury_lock,
            ) = self._create_wallet_roles(public_t)
            amount = 50 * CKB
            payment_hash = calculate_payment_hash("0x" + "56" * 32, "ckb_hash")

            with HostedWallet(
                public_t,
                ckb.url,
                operator_token,
                self.hosted_wallet_assets,
                clock_env=self.cluster_clock.process_env(),
            ) as wallet:
                wallet.configure_chain(self)
                opened = wallet.call(
                    "open",
                    timeout=120,
                    params=self._hosted_open_params(
                        public_pubkey,
                        alice_lock,
                        wallet,
                        funding_amount=500 * CKB,
                        public=False,
                    ),
                )
                channel_id = opened["channel_id"]
                funding_hash = wallet.tenant_rpc(
                    "submit_signed_funding_tx",
                    {
                        "channel_id": channel_id,
                        "signed_funding_tx": sign_wallet_funding(
                            self, opened["unsigned_funding_tx"], alice_key
                        ),
                    },
                )["funding_tx_hash"]
                _, funding = self._wait_for_hosted_channel(
                    wallet, channel_id, funding_hash
                )
                inv = rpc(
                    public_rpc,
                    "new_invoice",
                    [
                        {
                            "amount": hex(amount),
                            "currency": "Fibd",
                            "expiry": hex(3600),
                            "final_expiry_delta": hex(DAY_MS),
                            "payment_hash": payment_hash,
                        }
                    ],
                    token=operator_token,
                )
                now_ms = self.cluster_clock.now_ms()
                wallet.call(
                    "authorize_payment",
                    channel_id=channel_id,
                    terms={
                        "payment_hash": payment_hash,
                        "hash_algorithm": "ckb_hash",
                        "inbound": False,
                        "amount": amount,
                        "expires_at_ms": now_ms + 3_600_000,
                        "min_tlc_expiry_delta_ms": 60_000,
                        "max_tlc_expiry_ms": now_ms + 7 * DAY_MS + 3_600_000,
                    },
                )
                wallet.tenant_rpc(
                    "send_payment",
                    {
                        "invoice": inv["invoice_address"],
                        "max_fee_amount": "0x0",
                        "tlc_expiry_limit": hex(7 * DAY_MS),
                    },
                )
                tlc = self._wait_for_outbound_tlc(
                    wallet, public_t, operator_token, channel_id, payment_hash, amount
                )
                tlc_expiry_ms = int(tlc["expiry"], 16)
                sweep_plain_ckb(self, ckb, alice_key, alice_lock, treasury_lock)
                sweep_plain_ckb(self, ckb, public_key, operator_lock, treasury_lock)
                self._top_up_wallet(
                    ckb, operator["address"]["testnet"], operator_lock, 100
                )

                # 2. 停挖矿强关确认，前跳时钟至过期且 >= 1x 延迟。
                self.node.stop_miner()
                rpc(
                    public_rpc,
                    "shutdown_channel",
                    [{"channel_id": channel_id, "force": True}],
                    token=operator_token,
                )
                commitment_hash = self._wait_for_pending_commitment(ckb, funding)
                info = self._confirm_and_inspect_commitment(
                    ckb, wallet, channel_id, funding, commitment_hash, proxy
                )
                commit_op = info["outpoint"]
                commit_fee = info["commit_fee"]
                self.cluster_clock.advance_to_ms(tlc_expiry_ms + 30_000)
                self._advance_to_epoch_and_median_time(
                    ckb, info["origin"] + 1, tlc_expiry_ms + 10_000
                )

                # 3. 等待 Public T 诚实 Watchtower 先结算 500 CKB 余额槽并确认。
                pub_tx_hash = wait_for_result(
                    "Public T 广播自身 500 CKB 余额结算交易",
                    lambda: pool_spend(ckb, commit_op),
                    timeout=60,
                )
                pub_tx = self.Miner.miner_until_tx_committed(self.node, pub_tx_hash)[
                    "transaction"
                ]
                derived1_op = {"tx_hash": pub_tx_hash, "index": "0x0"}
                derived1_args = bytes.fromhex(pub_tx["outputs"][0]["lock"]["args"][2:])
                assert_commitment_args(derived1_args, "v1", derived=True)
                assert_commitment_args_prefix(derived1_args, info["args"])
                pub_w = SettlementWitness.from_hex(pub_tx["witnesses"][0], version="v1")
                assert pub_w.unlocks[0].unlock_type == 0xFE
                assert_successor_settlement_hash(derived1_args, pub_w, zero_slot=0)
                assert int(pub_tx["outputs"][0]["capacity"], 16) == (
                    500 * CKB - commit_fee
                )
                pub_net, fee_pub = info["chain"].net_amounts(
                    pub_tx, commit_op, [operator_lock]
                )
                assert 0 < fee_pub <= MAX_FEE
                assert pub_net == [500 * CKB - fee_pub]
                pub_outpoints = [
                    {"tx_hash": pub_tx_hash, "index": hex(i)}
                    for i, out in enumerate(pub_tx["outputs"])
                    if out["lock"] == operator_lock
                ]
                assert pub_outpoints

                # 4. Alice 以 0 备用 CKB 自付单输出 0xFF 终态扫尾并核对双方资金。
                assert plain_ckb_cells(ckb, alice_lock) == []
                assert (
                    ckb.get_live_cell(commit_op["index"], commit_op["tx_hash"])[
                        "status"
                    ]
                    == "unknown"
                )
                req_bal = self._wait_for_watchtower_request(
                    wallet,
                    channel_id,
                    derived1_op,
                    key_purpose_type="Settlement",
                    reject_purpose_types=("Tlc",),
                    reject_backoff=True,
                    ignore_outpoints=(commit_op,),
                    timeout=60,
                )
                assert_external_funding_expiry_since(req_bal, None)
                template = req_bal["content"]["transaction"]
                assert len(template["outputs"]) == 1, template["outputs"]
                assert int(template["outputs"][0]["capacity"], 16) == (
                    500 * CKB - commit_fee
                )
                funded = fund_ckb_self_funded(template, alice_lock, fee=1000)
                accepted = wallet.call(
                    "claim",
                    channel_id=channel_id,
                    request_id=req_bal["request_id"],
                    transaction=funded,
                    destination=alice_lock,
                    funding_input=None,
                    max_fee=MAX_FEE,
                )
                assert accepted["status"]["type"] == "Applied", accepted
                alice_tx = self._confirm_hosted_settlement(
                    accepted, funded, [derived1_op]
                )
                assert len(alice_tx["inputs"]) == 1 and len(alice_tx["outputs"]) == 1
                assert not any(
                    out["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
                    for out in alice_tx["outputs"]
                )
                assert (
                    ckb.get_live_cell(derived1_op["index"], derived1_op["tx_hash"])[
                        "status"
                    ]
                    == "unknown"
                )
                alice_w = SettlementWitness.from_hex(
                    alice_tx["witnesses"][0], version="v1"
                )
                assert alice_w.unlocks[0].unlock_type == 0xFF
                assert alice_w.remote_pubkey_hash == bytes(20)
                assert alice_w.remote_amount == 0
                assert len(alice_w.tlcs) == 1
                expected_tlc_expiry = 0x4000_0000_0000_0000 | (tlc_expiry_ms // 1000)
                swept_tlc = alice_w.tlcs[0]
                assert swept_tlc.amount == amount, swept_tlc
                assert swept_tlc.payment_hash == bytes.fromhex(
                    payment_hash[2:]
                ), swept_tlc
                assert swept_tlc.expiry == expected_tlc_expiry, (
                    hex(swept_tlc.expiry),
                    hex(expected_tlc_expiry),
                )
                alice_net, fee_alice = info["chain"].net_amounts(
                    alice_tx, derived1_op, [alice_lock]
                )
                assert 0 < fee_alice <= MAX_FEE
                assert alice_net == [500 * CKB - commit_fee - fee_alice]
                for op in pub_outpoints:
                    assert (
                        ckb.get_live_cell(op["index"], op["tx_hash"])["status"]
                        == "live"
                    )
                self.logger.info(
                    "WTPS-06 commit_fee=%d fee_pub=%d fee_alice=%d pub_tx=%s alice_tx=%s",
                    commit_fee,
                    fee_pub,
                    fee_alice,
                    pub_tx_hash,
                    alice_tx["hash"],
                )
        finally:
            proxy.stop()

    # TEST-MAP: WTPS-09
    def test_sdk_rejects_absolute_timestamp_input_on_preimage_fulfillment(self):
        """
        1. 建立两段 500 CKB 私有通道并锁定 1 CKB 入账持单，Public T 强关并 release_preimage，推进至 >= 1/3 且 < 1x 延迟。
        2. 获取真实入账 TLC 原像领取模板 req_tlc（with_preimage==1），准备 100 CKB 补资输入与已成熟绝对时间戳 ts_since。
        3. 层 1：保持 required_expiry_since 省略，以 inputs[1].since=ts_since 送入 hosted_wallet，验证 HostedSession 正常化守卫拒签。
        4. 层 2：代理注入 required_expiry_since=ts_since 绕过层 1，验证 onchain.rs 守卫拒签；两层均零提交零广播。
        5. 合法对照：恢复透传并改 inputs[1].since=0x0 以 submit=false 调用 hosted_wallet，验证签名准备成功且承诺 Cell 仍 live。
        """
        # 拓扑：payer (fiber1) --[500 CKB]--> public_t (经 CkbRpcProxy) <-- WatchtowerStatusProxy -- alice (hosted_wallet, --ckb-rpc 直连)。
        # 1. 建立 1 CKB 入账持单，Public T 强关并释放原像，推进至 >= 1/3 且 < 1x 延迟。
        ckb = self.node.getClient()
        payer = self.fiber1
        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            public_key = self.generate_account(2500)
            public_t, operator_token = start_hosted_public_node(
                self,
                public_key,
                ckb_rpc_url=proxy.url,
                watchtower_check_interval_seconds=3,
                p2p_port=self._alloc_extra_p2p_port(),
            )
            public_pubkey = public_t.get_pubkey()
            payer.connect_peer(public_t)
            self._wait_node_announcement(payer, public_pubkey)
            payer.get_client().open_channel(
                {
                    "pubkey": public_pubkey,
                    "funding_amount": hex(500 * CKB),
                    "public": False,
                }
            )
            self.wait_for_channel_state(
                payer.get_client(), public_pubkey, "ChannelReady"
            )
            (
                alice_key,
                alice,
                alice_lock,
                _,
                operator_lock,
                treasury_lock,
            ) = self._create_wallet_roles(public_t)
            amount = CKB
            preimage = "0x" + "59" * 32
            payment_hash = calculate_payment_hash(preimage, "ckb_hash")

            with WatchtowerStatusProxy(public_t.get_client().url) as status_proxy:
                with HostedWallet(
                    public_t,
                    ckb.url,
                    operator_token,
                    self.hosted_wallet_assets,
                    rpc_url=status_proxy.url,
                    clock_env=self.cluster_clock.process_env(),
                ) as wallet:
                    wallet.configure_chain(self)
                    opened = wallet.call(
                        "open",
                        timeout=120,
                        params=self._hosted_open_params(
                            public_pubkey,
                            alice_lock,
                            wallet,
                            funding_amount=500 * CKB,
                            public=False,
                        ),
                    )
                    channel_id = opened["channel_id"]
                    funding_hash = wallet.tenant_rpc(
                        "submit_signed_funding_tx",
                        {
                            "channel_id": channel_id,
                            "signed_funding_tx": sign_wallet_funding(
                                self, opened["unsigned_funding_tx"], alice_key
                            ),
                        },
                    )["funding_tx_hash"]
                    _, funding = self._wait_for_hosted_channel(
                        wallet, channel_id, funding_hash
                    )
                    now_ms = self.cluster_clock.now_ms()
                    wallet.call(
                        "authorize_invoice",
                        channel_id=channel_id,
                        preimage=preimage,
                        terms={
                            "payment_hash": payment_hash,
                            "hash_algorithm": "ckb_hash",
                            "inbound": True,
                            "amount": amount,
                            "expires_at_ms": now_ms + 3_600_000,
                            "min_tlc_expiry_delta_ms": DAY_MS,
                            "max_tlc_expiry_ms": now_ms + 7 * DAY_MS + 3_600_000,
                        },
                    )
                    invoice = wallet.tenant_rpc(
                        "new_invoice",
                        {
                            "amount": hex(amount),
                            "currency": "Fibd",
                            "expiry": hex(3600),
                            "final_expiry_delta": hex(DAY_MS),
                            "allow_trampoline_routing": True,
                            "payment_hash": payment_hash,
                        },
                    )
                    payer.get_client().send_payment(
                        {
                            "invoice": invoice["invoice_address"],
                            "max_fee_amount": hex(CKB),
                            "tlc_expiry_limit": hex(7 * DAY_MS),
                        }
                    )
                    self._wait_for_inbound_tlc(wallet, channel_id, payment_hash, amount)
                    sweep_plain_ckb(self, ckb, alice_key, alice_lock, treasury_lock)
                    sweep_plain_ckb(self, ckb, public_key, operator_lock, treasury_lock)
                    self.node.stop_miner()
                    rpc(
                        public_t.get_client().url,
                        "shutdown_channel",
                        [{"channel_id": channel_id, "force": True}],
                        token=operator_token,
                    )
                    commitment_hash = self._wait_for_pending_commitment(ckb, funding)
                    wallet.call(
                        "release_preimage",
                        channel_id=channel_id,
                        payment_hash=payment_hash,
                        preimage=preimage,
                    )
                    info = self._confirm_and_inspect_commitment(
                        ckb, wallet, channel_id, funding, commitment_hash, proxy
                    )
                    commit_op = info["outpoint"]
                    full_delay = self._mine_to_claim_window(ckb, info["commitment"])
                    assert self._epoch(ckb.get_tip_header()) < full_delay
                    wait_for_indexer_tip(ckb)

                    # 2. 获取 req_tlc（with_preimage==1）并准备 100 CKB 补资输入与已成熟绝对时间戳 ts_since。
                    req_tlc = self._wait_for_watchtower_request(
                        wallet,
                        channel_id,
                        commit_op,
                        key_purpose_type="Tlc",
                        reject_purpose_types=("Settlement",),
                        reject_backoff=True,
                        timeout=60,
                    )
                    assert_external_funding_expiry_since(req_tlc, None)
                    req_tlc_tx = req_tlc["content"]["transaction"]
                    SettlementWitness.from_hex(
                        req_tlc_tx["witnesses"][0], version="v1"
                    ).assert_single_tlc_claim([(payment_hash, amount)], preimage)
                    alice_reserve = self._top_up_wallet(
                        ckb, alice["address"]["testnet"], alice_lock, 100
                    )
                    assert self._epoch(ckb.get_tip_header()) < full_delay
                    median_secs = (
                        int(ckb.get_block_median_time(ckb.get_tip_header()["hash"]), 16)
                        // 1000
                    )
                    ts_since = hex(0x4000_0000_0000_0000 | (median_secs - 60))
                    funded_ts = fund_ckb_claim(
                        self,
                        req_tlc_tx,
                        alice_reserve,
                        100 * CKB,
                        alice_lock,
                        alice_key,
                        1000,
                        input_since=ts_since,
                    )
                    c0 = proxy.request_cursor()

                    # 3. 层 1：required_expiry_since 为空，HostedSession 正常化守卫拒签。
                    err1 = wallet.call(
                        "claim",
                        channel_id=channel_id,
                        request_id=req_tlc["request_id"],
                        transaction=funded_ts,
                        destination=alice_lock,
                        funding_input=alice_reserve,
                        max_fee=MAX_FEE,
                        allow_error=True,
                    )
                    assert isinstance(err1, str) and ERR_LAYER1_ABS_SINCE in err1, err1

                    # 4. 层 2：代理注入 required_expiry_since=ts_since，onchain.rs 守卫拒签。
                    status_proxy.set_status_override(
                        lambda st, _: {**st, "required_expiry_since": ts_since}
                    )
                    err2 = wallet.call(
                        "claim",
                        channel_id=channel_id,
                        request_id=req_tlc["request_id"],
                        transaction=funded_ts,
                        destination=alice_lock,
                        funding_input=alice_reserve,
                        max_fee=MAX_FEE,
                        allow_error=True,
                    )
                    assert isinstance(err2, str) and ERR_LAYER2_ABS_SINCE in err2, err2
                    assert status_proxy.submit_count() == 0
                    assert self._send_tx_spending_outpoint(proxy, c0, commit_op) == []
                    assert (
                        ckb.get_live_cell(commit_op["index"], commit_op["tx_hash"])[
                            "status"
                        ]
                        == "live"
                    )

                    # 5. 合法对照：恢复透传并改 since=0x0，以 submit=false 准备签名成功。
                    status_proxy.set_status_override(None)
                    funded_ok = fund_ckb_claim(
                        self,
                        req_tlc_tx,
                        alice_reserve,
                        100 * CKB,
                        alice_lock,
                        alice_key,
                        1000,
                        input_since="0x0",
                    )
                    ctrl = wallet.call(
                        "claim",
                        channel_id=channel_id,
                        request_id=req_tlc["request_id"],
                        transaction=funded_ok,
                        destination=alice_lock,
                        funding_input=alice_reserve,
                        max_fee=MAX_FEE,
                        submit=False,
                    )
                    assert_complete_submit_params(
                        ctrl, channel_id, req_tlc["request_id"], funded_ok
                    )
                    assert status_proxy.submit_count() == 0
                    assert self._send_tx_spending_outpoint(proxy, c0, commit_op) == []
                    self._assert_tx_absent_on_chain(ckb, ctrl["tx_hash"])
                    assert (
                        ckb.get_live_cell(commit_op["index"], commit_op["tx_hash"])[
                            "status"
                        ]
                        == "live"
                    )
                    self.logger.info(
                        "WTPS-09 ts_since=%s ctrl_tx=%s commitment=%s",
                        ts_since,
                        ctrl["tx_hash"],
                        commitment_hash,
                    )
        finally:
            proxy.stop()

    # TEST-MAP: WTPS-11
    def test_mature_balance_does_not_bypass_claimable_tlc_when_for_remote_false(self):
        """
        1. 建立两段 500 CKB 私有通道并锁定 1 CKB 入账持单，清空双方备用纯 CKB，记录钱包恢复记录中 for_remote=false 的聚合公钥哈希。
        2. 停挖矿，改由 Alice 经租户 RPC 强关（for_remote=false），待承诺入池且 funding 仍 live 时释放原像。
        3. 确认承诺（< 1/3 且 NoSignatureRequired），核实 args[0..20] 等于 for_remote=false 聚合公钥哈希且不等于 for_remote=true。
        4. 前跳时钟至过期并推进至 >= 1x 延迟且中位时间 >= tlc_expiry_ms + 10_000，持续观察 >= 10 秒验证仅返回 Tlc 且零 0xFE 广播。
        5. 充值 100 CKB 补资领 TLC，核对 Alice 净增 1 CKB - fee_tlc，后继 999 CKB - F 完整保留 Public T 499 CKB 槽位。
        """
        # 拓扑：payer (fiber1) --[500 CKB]--> public_t (经 CkbRpcProxy) <--[500 CKB 私有 V2 托管]-- alice (hosted_wallet, 租户强关 for_remote=false)。
        # 1. 建立通道并锁定 1 CKB 入账持单，清空双方备用纯 CKB。
        ckb = self.node.getClient()
        payer = self.fiber1
        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            public_key = self.generate_account(2500)
            public_t, operator_token = start_hosted_public_node(
                self,
                public_key,
                ckb_rpc_url=proxy.url,
                watchtower_check_interval_seconds=3,
                p2p_port=self._alloc_extra_p2p_port(),
            )
            public_pubkey = public_t.get_pubkey()
            payer.connect_peer(public_t)
            self._wait_node_announcement(payer, public_pubkey)
            payer.get_client().open_channel(
                {
                    "pubkey": public_pubkey,
                    "funding_amount": hex(500 * CKB),
                    "public": False,
                }
            )
            self.wait_for_channel_state(
                payer.get_client(), public_pubkey, "ChannelReady"
            )
            (
                alice_key,
                alice,
                alice_lock,
                _,
                operator_lock,
                treasury_lock,
            ) = self._create_wallet_roles(public_t)
            amount = CKB
            preimage = "0x" + "5d" * 32
            payment_hash = calculate_payment_hash(preimage, "ckb_hash")

            with HostedWallet(
                public_t,
                ckb.url,
                operator_token,
                self.hosted_wallet_assets,
                clock_env=self.cluster_clock.process_env(),
            ) as wallet:
                wallet.configure_chain(self)
                opened = wallet.call(
                    "open",
                    timeout=120,
                    params=self._hosted_open_params(
                        public_pubkey,
                        alice_lock,
                        wallet,
                        funding_amount=500 * CKB,
                        public=False,
                    ),
                )
                channel_id = opened["channel_id"]
                funding_hash = wallet.tenant_rpc(
                    "submit_signed_funding_tx",
                    {
                        "channel_id": channel_id,
                        "signed_funding_tx": sign_wallet_funding(
                            self, opened["unsigned_funding_tx"], alice_key
                        ),
                    },
                )["funding_tx_hash"]
                _, funding = self._wait_for_hosted_channel(
                    wallet, channel_id, funding_hash
                )
                now_ms = self.cluster_clock.now_ms()
                wallet.call(
                    "authorize_invoice",
                    channel_id=channel_id,
                    preimage=preimage,
                    terms={
                        "payment_hash": payment_hash,
                        "hash_algorithm": "ckb_hash",
                        "inbound": True,
                        "amount": amount,
                        "expires_at_ms": now_ms + 3_600_000,
                        "min_tlc_expiry_delta_ms": DAY_MS,
                        "max_tlc_expiry_ms": now_ms + 7 * DAY_MS + 3_600_000,
                    },
                )
                invoice = wallet.tenant_rpc(
                    "new_invoice",
                    {
                        "amount": hex(amount),
                        "currency": "Fibd",
                        "expiry": hex(3600),
                        "final_expiry_delta": hex(DAY_MS),
                        "allow_trampoline_routing": True,
                        "payment_hash": payment_hash,
                    },
                )
                payer.get_client().send_payment(
                    {
                        "invoice": invoice["invoice_address"],
                        "max_fee_amount": hex(CKB),
                        "tlc_expiry_limit": hex(7 * DAY_MS),
                    }
                )
                tlc = self._wait_for_inbound_tlc(
                    wallet, channel_id, payment_hash, amount
                )
                tlc_expiry_ms = int(tlc["expiry"], 16)
                sweep_plain_ckb(self, ckb, alice_key, alice_lock, treasury_lock)
                sweep_plain_ckb(self, ckb, public_key, operator_lock, treasury_lock)

                records = wallet.call("recovery_commitments", channel_id=channel_id)
                local_prefixes = {
                    r["lock_args_prefix_20"] for r in records if not r["for_remote"]
                }
                remote_prefixes = {
                    r["lock_args_prefix_20"] for r in records if r["for_remote"]
                }
                assert len(local_prefixes) == 1 and len(remote_prefixes) == 1, records
                local_pkh_20 = next(iter(local_prefixes))
                remote_pkh_20 = next(iter(remote_prefixes))
                assert local_pkh_20 != remote_pkh_20

                # 2. 停挖矿，改由 Alice 经租户 RPC 强关（for_remote=false），入池后释放原像。
                self.node.stop_miner()
                wallet.tenant_rpc(
                    "shutdown_channel", {"channel_id": channel_id, "force": True}
                )
                commitment_hash = self._wait_for_pending_commitment(ckb, funding)
                assert (
                    ckb.get_live_cell(funding["index"], funding["tx_hash"])["status"]
                    == "live"
                )
                wallet.call(
                    "release_preimage",
                    channel_id=channel_id,
                    payment_hash=payment_hash,
                    preimage=preimage,
                )

                # 3. 确认承诺并核实 args[0..20] 为 for_remote=false 聚合公钥哈希。
                info = self._confirm_and_inspect_commitment(
                    ckb, wallet, channel_id, funding, commitment_hash, proxy
                )
                commit_op = info["outpoint"]
                commit_fee = info["commit_fee"]
                actual_pkh_20 = "0x" + info["args"][:20].hex()
                assert actual_pkh_20 == local_pkh_20, (actual_pkh_20, local_pkh_20)
                assert actual_pkh_20 != remote_pkh_20

                # 4. 前跳时钟至过期且 >= 1x 延迟，持续观察 >= 10 秒验证仅返回 Tlc 且零 0xFE 广播。
                self.cluster_clock.advance_to_ms(tlc_expiry_ms + 30_000)
                self._advance_to_epoch_and_median_time(
                    ckb, info["origin"] + 1, tlc_expiry_ms + 10_000
                )
                req_tlc = self._wait_for_watchtower_request(
                    wallet,
                    channel_id,
                    commit_op,
                    key_purpose_type="Tlc",
                    reject_purpose_types=("Settlement",),
                    reject_backoff=True,
                    timeout=60,
                )
                assert_external_funding_expiry_since(req_tlc, None)
                req_tlc_tx = req_tlc["content"]["transaction"]
                assert int(req_tlc_tx["outputs"][-1]["capacity"], 16) == amount
                obs_elapsed, _, samples, obs_cursor = self._observe_status_window(
                    wallet,
                    channel_id,
                    proxy,
                    info["lock"],
                    info["args_prefix"],
                    min_seconds=10.0,
                    expected_type="ExternalFundingRequired",
                    expected_purpose="Tlc",
                    expected_request_id=req_tlc["request_id"],
                    expected_status=req_tlc,
                )
                assert (
                    proxy_send_tx_for_unlock(proxy, obs_cursor, commit_op, 0xFE) == []
                )
                assert (
                    proxy_send_tx_for_unlock(proxy, info["cursor"], commit_op, 0xFE)
                    == []
                )

                # 5. 充值 100 CKB 补资领 TLC，核对 Alice 净到账与 Public T 499 CKB 槽位保留。
                alice_reserve = self._top_up_wallet(
                    ckb, alice["address"]["testnet"], alice_lock, 100
                )
                funded_tlc = fund_ckb_claim(
                    self,
                    req_tlc_tx,
                    alice_reserve,
                    100 * CKB,
                    alice_lock,
                    alice_key,
                    1000,
                )
                accepted = wallet.call(
                    "claim",
                    channel_id=channel_id,
                    request_id=req_tlc["request_id"],
                    transaction=funded_tlc,
                    destination=alice_lock,
                    funding_input=alice_reserve,
                    max_fee=MAX_FEE,
                )
                assert accepted["status"]["type"] == "Applied", accepted
                assert accepted["for_remote"] is False, accepted
                tlc_tx = self._confirm_hosted_settlement(
                    accepted, funded_tlc, [commit_op, alice_reserve]
                )
                assert len(tlc_tx["outputs"]) == 2
                derived1_args = bytes.fromhex(tlc_tx["outputs"][0]["lock"]["args"][2:])
                assert_commitment_args(derived1_args, "v1", derived=True)
                assert_commitment_args_prefix(derived1_args, info["args"])
                assert int(tlc_tx["outputs"][0]["capacity"], 16) == (
                    999 * CKB - commit_fee
                )
                # for_remote=false：SettlementWitness 槽 0（remote_*）为 Alice(500 CKB)，槽 1（local_*）为 Public T(499 CKB)。
                tlc_w = SettlementWitness.from_hex(tlc_tx["witnesses"][0], version="v1")
                tlc_w.assert_single_tlc_claim([(payment_hash, amount)], preimage)
                assert tlc_w.remote_pubkey_hash != bytes(20)
                assert tlc_w.remote_amount == 500 * CKB
                assert tlc_w.local_pubkey_hash != bytes(20)
                assert tlc_w.local_amount == 499 * CKB
                assert_successor_settlement_hash(
                    derived1_args, tlc_w, remove_tlc_index=0
                )
                assert (
                    proxy_send_tx_for_unlock(proxy, info["cursor"], commit_op, 0xFE)
                    == []
                )
                alice_net, fee_tlc = info["chain"].net_amounts(
                    tlc_tx, commit_op, [alice_lock]
                )
                assert 0 < fee_tlc <= MAX_FEE
                assert alice_net == [amount - fee_tlc]
                self.logger.info(
                    "WTPS-11 pkh=%s obs_s=%.2f samples=%d commit_fee=%d fee_tlc=%d",
                    actual_pkh_20,
                    obs_elapsed,
                    samples,
                    commit_fee,
                    fee_tlc,
                )
        finally:
            proxy.stop()
