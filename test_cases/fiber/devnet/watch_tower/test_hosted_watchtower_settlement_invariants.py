"""独立 Watchtower RPC 结算不变量回归（UDT 多输入补资、无效保留 since 位、未过期 TLC 终态扫尾）。

覆盖 WTPS-07、WTPS-08、WTPS-10；来源：Fiber PR #1851（e03cdb09c1）；评审文档见
reviews/lsp/watchtower-prevent-premature-party-settlement.md。
"""

from copy import deepcopy
import time

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH
from framework.ckb_rpc_proxy import CkbRpcProxy
from framework.helper.channel_settlement import ChannelSettlement
from framework.helper.fiber_ops import calculate_payment_hash, wait_for_result
from framework.helper.settlement_witness import (
    CKB,
    SettlementWitness,
    assert_commitment_args,
    assert_commitment_args_prefix,
)
from framework.test_fiber import Fiber, FiberConfigPath
from framework.util import to_big_uint128_le_compatible
from test_cases.fiber.devnet.watch_tower._hosted_wallet import (
    _sighash_dep,
    configure_udt_whitelist,
    fund_ckb_claim,
    fund_ckb_self_funded,
    rpc,
    sign_wallet_funding,
)
from test_cases.fiber.devnet.watch_tower._hosted_watchtower import (
    HostedWatchtowerTestBase,
    assert_external_funding_expiry_since,
    assert_successor_settlement_hash,
    blake160,
    proxy_send_tx_for_unlock,
    proxy_send_tx_matching_raw,
    run_watchtower_fixture,
)

DELAY_EPOCH = 0x10000000001
DELAY_SINCE = DELAY_EPOCH | 0xA000_0000_0000_0000
XUDT_PREFIX = bytes([16, 0, 0, 0, 16, 0, 0, 0, 16, 0, 0, 0, 16, 0, 0, 0])


class TestHostedWatchtowerSettlementInvariants(HostedWatchtowerTestBase):
    tmp_path_name = "tmp/hosted-watchtower-settlement-invariants"
    ckb_rpc_port = 28051
    ckb_p2p_port = 28052
    fiber1_rpc_port = 28053
    fiber2_rpc_port = 28054
    extra_fiber_rpc_port = 28055
    _BASE_FIBER1_P2P_PORT = 28060
    _BASE_FIBER2_P2P_PORT = 28070
    _BASE_EXTRA_P2P_PORT = 28080
    fiber1_p2p_port = _BASE_FIBER1_P2P_PORT
    fiber2_p2p_port = _BASE_FIBER2_P2P_PORT
    extra_fiber_p2p_port = _BASE_EXTRA_P2P_PORT
    _p2p_offset = 0
    _next_extra_p2p_port = _BASE_EXTRA_P2P_PORT

    @classmethod
    def setup_class(cls):
        cls._p2p_offset = 0
        cls._next_extra_p2p_port = cls._BASE_EXTRA_P2P_PORT
        super().setup_class()

    @classmethod
    def _alloc_extra_p2p_port(cls):
        port = cls._next_extra_p2p_port
        assert port <= 28099, f"extra P2P port overflow: {port}"
        cls._next_extra_p2p_port += 1
        return port

    def setup_method(self, method):
        offset = type(self)._p2p_offset
        type(self)._p2p_offset += 1
        self.fiber1_p2p_port = self._BASE_FIBER1_P2P_PORT + offset
        self.fiber2_p2p_port = self._BASE_FIBER2_P2P_PORT + offset
        super().setup_method(method)

    def _start_standalone_watchtower(self, proxy_url, *, udt=None, udt_dep=None):
        index = len(self.new_fibers)
        node = Fiber.init_by_port(
            FiberConfigPath.CURRENT_DEV,
            self.generate_account(0),
            f"fiber/wt{index}",
            str(self.extra_fiber_rpc_port + index),
            str(self._alloc_extra_p2p_port()),
        )
        self.fibers.append(node)
        self.new_fibers.append(node)
        node.prepare(
            update_config={
                "ckb_rpc_url": proxy_url,
                "fiber_watchtower_check_interval_seconds": 3,
            }
        )
        if udt is not None:
            configure_udt_whitelist(node, udt, udt_dep)
        node.start(fnn_log_level=self.fnn_log_level, timeout=30)
        return node

    def _wait_standalone_request(
        self, wt_url, channel_id, expected_outpoint, timeout=60
    ):
        def ready():
            status = rpc(
                wt_url, "get_watchtower_signing_status", [{"channel_id": channel_id}]
            )["status"]
            if status["type"] == "ExternalFundingRequired":
                return status
            return None

        req = wait_for_result(
            "独立 Watchtower 发出 ExternalFundingRequired", ready, timeout=timeout
        )
        assert [
            item["previous_output"] for item in req["content"]["transaction"]["inputs"]
        ] == [expected_outpoint]
        return req

    def _build_and_confirm_ckb_commitment(
        self, ckb, derived, funding_deps, commit_capacity, *, commit_fee=2000
    ):
        funder_key = self.generate_account(0)
        funder = self.Ckb_cli.util_key_info_by_private_key(funder_key)
        funder_lock = self._wallet_lock(funder)
        funding_fee = 2000
        source_ckb = (commit_capacity // CKB) + 100
        src_hash = self.Ckb_cli.wallet_transfer_by_private_key(
            self.account1_private_key, funder["address"]["testnet"], source_ckb, ckb.url
        )
        src_outpoint = self._confirmed_wallet_output(
            src_hash, funder_lock, source_ckb * CKB
        )
        funding_capacity = commit_capacity + commit_fee
        change_capacity = source_ckb * CKB - funding_capacity - funding_fee
        funding_tx = {
            "version": "0x0",
            "cell_deps": [_sighash_dep(ckb)],
            "header_deps": [],
            "inputs": [{"previous_output": src_outpoint, "since": "0x0"}],
            "outputs": [
                {
                    "capacity": hex(funding_capacity),
                    "lock": derived["funding_lock"],
                    "type": None,
                },
                {"capacity": hex(change_capacity), "lock": funder_lock, "type": None},
            ],
            "outputs_data": ["0x", "0x"],
            "witnesses": ["0x"],
        }
        funding_hash = ckb.send_transaction(
            sign_wallet_funding(self, funding_tx, funder_key)
        )
        self.Miner.miner_until_tx_committed(self.node, funding_hash)
        funding_outpoint = {"tx_hash": funding_hash, "index": "0x0"}

        unsigned_commit = {
            "version": "0x0",
            "cell_deps": funding_deps,
            "header_deps": [],
            "inputs": [{"previous_output": funding_outpoint, "since": "0x0"}],
            "outputs": [
                {
                    "capacity": hex(commit_capacity),
                    "lock": derived["commitment_lock"],
                    "type": None,
                }
            ],
            "outputs_data": ["0x"],
            "witnesses": ["0x"],
        }
        signed_commit = run_watchtower_fixture(
            self.hosted_wallet_assets,
            "sign-funding-spend",
            {
                "local_funding_sk": derived["keys"]["local_funding_sk"],
                "remote_funding_sk": derived["keys"]["remote_funding_sk"],
                "transaction": unsigned_commit,
                "sort_keys": True,
            },
        )
        commit_hash = ckb.send_transaction(signed_commit["transaction"])
        assert commit_hash == signed_commit["tx_hash"]
        commitment = self.Miner.miner_until_tx_committed(self.node, commit_hash)
        return {"tx_hash": commit_hash, "index": "0x0"}, commitment

    # TEST-MAP: WTPS-07
    def test_multi_input_udt_external_funding_settlement_succeeds(self):
        """
        1. 部署 Simple UDT 并铸造 100 UDT（通道出资）与 10 UDT（合并为 10 UDT + 400 CKB 辅助输入）。
        2. 启动无 biscuit 配置的回环独立 Watchtower（经 CkbRpcProxy 接入，加入 UDT 白名单）。
        3. 铸造并确认 V2 for_remote=false UDT 承诺 Cell（100 UDT，local=30、remote=70，tlcs=[]，C=200 CKB），推进至 >= 1x 延迟。
        4. 调用 create_watch_channel 注册外部签名通道，获取 0xFE 模板 req_1。
        5. 附加 10 UDT + 400 CKB 钱包输入构造 4 输出（180/142/142/136 CKB - 2000）签名提交。
        6. 核对 Applied、代理记录广播、真实 CKB-VM 确认、总输出 110 UDT >= 100、钱包净增 +30 UDT 与 +20 CKB - fee，以及后继 70 UDT / 180 CKB 仍 live。
        """
        # 拓扑：独立 Watchtower fnn (回环无 biscuit, 经 CkbRpcProxy) <-- 测试侧 watchtower_tx_fixture 铸造的 V2 UDT 承诺 Cell。
        # 1. 部署 Simple UDT，准备 100 UDT 出资输入与 10 UDT + 400 CKB 辅助输入。
        ckb = self.node.getClient()
        issuer_key = self.generate_account(0)
        issuer = self.Ckb_cli.util_key_info_by_private_key(issuer_key)
        asset, udt_dep = self._deploy_simple_udt(ckb, issuer_key, issuer)

        funder_key = self.generate_account(0)
        funder = self.Ckb_cli.util_key_info_by_private_key(funder_key)
        funder_lock = self._wallet_lock(funder)
        wallet_key = self.generate_account(0)
        wallet_info = self.Ckb_cli.util_key_info_by_private_key(wallet_key)
        wallet_lock = self._wallet_lock(wallet_info)

        funder_udt_op, funder_udt_cap = self._mint_simple_udt(
            ckb, udt_dep["out_point"], asset, issuer_key, funder_lock, 100
        )
        wallet_raw_udt_op, wallet_raw_udt_cap = self._mint_simple_udt(
            ckb, udt_dep["out_point"], asset, issuer_key, wallet_lock, 10
        )
        wallet_ckb_hash = self.Ckb_cli.wallet_transfer_by_private_key(
            self.account1_private_key, wallet_info["address"]["testnet"], 400, ckb.url
        )
        wallet_ckb_op = self._confirmed_wallet_output(
            wallet_ckb_hash, wallet_lock, 400 * CKB
        )
        consolidate_fee = 2000
        wallet_change_cap = wallet_raw_udt_cap + 400 * CKB - 400 * CKB - consolidate_fee
        assert wallet_change_cap >= 61 * CKB
        consolidate_tx = {
            "version": "0x0",
            "cell_deps": [_sighash_dep(ckb), udt_dep],
            "header_deps": [],
            "inputs": [
                {"previous_output": wallet_raw_udt_op, "since": "0x0"},
                {"previous_output": wallet_ckb_op, "since": "0x0"},
            ],
            "outputs": [
                {"capacity": hex(400 * CKB), "lock": wallet_lock, "type": asset},
                {"capacity": hex(wallet_change_cap), "lock": wallet_lock, "type": None},
            ],
            "outputs_data": [to_big_uint128_le_compatible(10), "0x"],
            "witnesses": ["0x", "0x"],
        }
        consolidate_hash = ckb.send_transaction(
            sign_wallet_funding(self, consolidate_tx, wallet_key)
        )
        self.Miner.miner_until_tx_committed(self.node, consolidate_hash)
        wallet_udt_op = {"tx_hash": consolidate_hash, "index": "0x0"}

        # 2. 启动独立 Watchtower（经 CkbRpcProxy 接入，配置 UDT 白名单）。
        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            wt_node = self._start_standalone_watchtower(
                proxy.url, udt=asset, udt_dep=udt_dep
            )
            wt_url = wt_node.get_client().url
            funding_tmpl, commit_tmpl, funding_deps, _ = self._resolve_script_deps(
                wt_node, udt_dep=udt_dep
            )

            # 3. 铸造并确认 V2 for_remote=false UDT 承诺 Cell（C=200 CKB，100 UDT，local=30，remote=70），推进至 >= 1x 延迟。
            channel_id = "0x" + "07" * 32
            derived = run_watchtower_fixture(
                self.hosted_wallet_assets,
                "derive-channel",
                {
                    "seed": 7,
                    "channel_id": channel_id,
                    "funding_lock_template": funding_tmpl,
                    "commitment_lock_template": commit_tmpl,
                    "delay_epoch": DELAY_EPOCH,
                    "commitment_number": 0,
                    "for_remote": False,
                    "local_amount": 30,
                    "remote_amount": 70,
                    "tlcs": [],
                    "funding_udt_type_script": asset,
                },
            )
            funder_ckb_hash = self.Ckb_cli.wallet_transfer_by_private_key(
                self.account1_private_key, funder["address"]["testnet"], 300, ckb.url
            )
            funder_ckb_op = self._confirmed_wallet_output(
                funder_ckb_hash, funder_lock, 300 * CKB
            )
            commit_fee = 2000
            funding_fee = 2000
            funding_cap = 200 * CKB + commit_fee
            funder_change = funder_udt_cap + 300 * CKB - funding_cap - funding_fee
            assert funder_change >= 61 * CKB
            funding_tx = {
                "version": "0x0",
                "cell_deps": [_sighash_dep(ckb), udt_dep],
                "header_deps": [],
                "inputs": [
                    {"previous_output": funder_udt_op, "since": "0x0"},
                    {"previous_output": funder_ckb_op, "since": "0x0"},
                ],
                "outputs": [
                    {
                        "capacity": hex(funding_cap),
                        "lock": derived["funding_lock"],
                        "type": asset,
                    },
                    {"capacity": hex(funder_change), "lock": funder_lock, "type": None},
                ],
                "outputs_data": [to_big_uint128_le_compatible(100), "0x"],
                "witnesses": ["0x", "0x"],
            }
            funding_hash = ckb.send_transaction(
                sign_wallet_funding(self, funding_tx, funder_key)
            )
            self.Miner.miner_until_tx_committed(self.node, funding_hash)
            funding_op = {"tx_hash": funding_hash, "index": "0x0"}

            unsigned_commit = {
                "version": "0x0",
                "cell_deps": funding_deps,
                "header_deps": [],
                "inputs": [{"previous_output": funding_op, "since": "0x0"}],
                "outputs": [
                    {
                        "capacity": hex(200 * CKB),
                        "lock": derived["commitment_lock"],
                        "type": asset,
                    }
                ],
                "outputs_data": [to_big_uint128_le_compatible(100)],
                "witnesses": ["0x"],
            }
            signed_commit = run_watchtower_fixture(
                self.hosted_wallet_assets,
                "sign-funding-spend",
                {
                    "local_funding_sk": derived["keys"]["local_funding_sk"],
                    "remote_funding_sk": derived["keys"]["remote_funding_sk"],
                    "transaction": unsigned_commit,
                    "sort_keys": True,
                },
            )
            commit_hash = ckb.send_transaction(signed_commit["transaction"])
            assert commit_hash == signed_commit["tx_hash"]
            commitment = self.Miner.miner_until_tx_committed(self.node, commit_hash)
            commit_op = {"tx_hash": commit_hash, "index": "0x0"}
            commit_args = bytes.fromhex(
                derived["commitment_lock"]["args"].removeprefix("0x")
            )
            origin = self._epoch(
                ckb.get_block(commitment["tx_status"]["block_hash"])["header"]
            )
            self.node.stop_miner()
            self._advance_to_epoch_and_median_time(ckb, origin + 1, 0)

            # 4. 注册外部签名通道并获取 0xFE 模板 req_1。
            created = rpc(
                wt_url, "create_watch_channel", [derived["create_watch_channel_params"]]
            )
            assert created is None, created
            probe = rpc(
                wt_url,
                "get_watchtower_signing_status",
                [{"channel_id": channel_id}],
                allow_error=True,
            )
            assert "watched channel not found" not in str(probe), probe
            req_1 = self._wait_standalone_request(wt_url, channel_id, commit_op)
            assert req_1["content"]["key_purpose"] == {"type": "Settlement"}
            assert_external_funding_expiry_since(req_1, None)

            # 5. 附加 10 UDT + 400 CKB 输入并构造 4 输出（180/142/142/136 CKB - 2000），签名提交。
            template = req_1["content"]["transaction"]
            assert len(template["inputs"]) == 1
            assert len(template["outputs"]) == 2
            assert int(template["outputs"][0]["capacity"], 16) == 180 * CKB
            assert template["outputs_data"][0] == to_big_uint128_le_compatible(70)
            fee = 2000
            cell_deps = deepcopy(template["cell_deps"])
            sighash = _sighash_dep(ckb)
            if sighash not in cell_deps:
                cell_deps.append(sighash)
            funded = {
                "version": template["version"],
                "cell_deps": cell_deps,
                "header_deps": [],
                "inputs": [
                    deepcopy(template["inputs"][0]),
                    {"previous_output": wallet_udt_op, "since": "0x0"},
                ],
                "outputs": [
                    deepcopy(template["outputs"][0]),
                    {"capacity": hex(142 * CKB), "lock": wallet_lock, "type": asset},
                    {"capacity": hex(142 * CKB), "lock": wallet_lock, "type": asset},
                    {
                        "capacity": hex(136 * CKB - fee),
                        "lock": wallet_lock,
                        "type": None,
                    },
                ],
                "outputs_data": [
                    template["outputs_data"][0],
                    to_big_uint128_le_compatible(30),
                    to_big_uint128_le_compatible(10),
                    "0x",
                ],
                "witnesses": [template["witnesses"][0], "0x"],
            }
            funded = sign_wallet_funding(self, funded, wallet_key, mixed_locks=True)
            signed = run_watchtower_fixture(
                self.hosted_wallet_assets,
                "sign-settlement",
                {
                    "secret_key": derived["keys"]["local_settlement_sk"],
                    "transaction": funded,
                    "channel_id": channel_id,
                    "request_id": req_1["request_id"],
                },
            )
            send_cursor = proxy.request_cursor()
            applied = rpc(
                wt_url, "submit_watchtower_signature", [signed["submit_params"]]
            )
            assert applied["type"] == "Applied", applied

            # 6. 核对代理广播、链上确认、UDT/CKB 精确守恒及后继 Cell 保持 live。
            settled = self._confirm_hosted_settlement(
                {"tx_hash": signed["tx_hash"], "signature": signed["signature"]},
                funded,
                [commit_op, wallet_udt_op],
            )
            assert (
                len(
                    proxy_send_tx_matching_raw(
                        proxy,
                        send_cursor,
                        signed["submit_params"]["signed_transaction"],
                    )
                )
                >= 1
            )
            total_out_udt = sum(
                int.from_bytes(bytes.fromhex(data[2:34]), "little")
                for out, data in zip(settled["outputs"], settled["outputs_data"])
                if out["type"] == asset
            )
            assert total_out_udt == 110 >= 100, total_out_udt
            wallet_out_udt = sum(
                int.from_bytes(bytes.fromhex(data[2:34]), "little")
                for out, data in zip(settled["outputs"], settled["outputs_data"])
                if out["lock"] == wallet_lock and out["type"] == asset
            )
            assert wallet_out_udt == 40, wallet_out_udt
            assert wallet_out_udt - 10 == 30

            chain = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)
            net_ckb, actual_fee = chain.net_amounts(
                settled, commit_op, [wallet_lock], asset=asset
            )
            assert actual_fee == fee, actual_fee
            assert net_ckb == [20 * CKB - actual_fee], (net_ckb, actual_fee)

            succ_live = ckb.get_live_cell("0x0", settled["hash"], True)
            assert succ_live["status"] == "live", succ_live
            succ_out = succ_live["cell"]["output"]
            assert succ_out["type"] == asset
            assert int(succ_out["capacity"], 16) == 180 * CKB
            assert succ_live["cell"]["data"]["content"] == to_big_uint128_le_compatible(
                70
            )
            succ_args = bytes.fromhex(succ_out["lock"]["args"].removeprefix("0x"))
            assert_commitment_args(succ_args, "v1", derived=True)
            assert_commitment_args_prefix(succ_args, commit_args)

            # for_remote=false：SettlementWitness 槽 0（remote_* 字段）对应 local(0xFE)，槽 1（local_* 字段）对应 remote(0xFF)。
            witness = SettlementWitness.from_hex(settled["witnesses"][0], version="v1")
            assert witness.unlocks[0].unlock_type == 0xFE
            assert witness.remote_amount == 30
            assert witness.local_amount == 70
            assert_successor_settlement_hash(succ_args, witness, zero_slot=0)
            self.logger.info(
                "WTPS-07 tx=%s total_out_udt=%d wallet_net_udt=%d wallet_net_ckb=%d fee=%d",
                settled["hash"],
                total_out_udt,
                wallet_out_udt - 10,
                net_ckb[0],
                actual_fee,
            )
        finally:
            proxy.stop()

    # TEST-MAP: WTPS-08
    def test_invalid_reserved_since_bits_retires_silently_without_broadcast_or_backoff(
        self,
    ):
        """
        1. 启动独立 Watchtower（经 CkbRpcProxy 接入），铸造并确认纯 CKB for_remote=false 承诺 Cell（C=300 CKB，local=100，remote=200，tlcs=[]）。
        2. 推进至 >= 1x 延迟，注册外部签名通道并获取 0xFE 模板 req_1。
        3. 附加 200 CKB 输入且设无效保留位 since=0x0100000000000000 签名提交 req_1，核对返回 Applied。
        4. 等待 30 秒内切为新 req_2 != req_1（无公开退避），核对 req_1 零广播、链上不存在、原承诺仍 live，且重提 req_1 被拒。
        5. 复用同一 200 CKB 输入改 since=0x0 签署提交 req_2 并确认，核对 local 净增 100 CKB - fee 与后继 200 CKB live。
        """
        # 拓扑：独立 Watchtower fnn (回环无 biscuit, 经 CkbRpcProxy) <-- 测试侧铸造的 V2 纯 CKB 承诺 Cell。
        # 1. 启动独立 Watchtower 并准备 300 CKB 承诺 Cell 与 200 CKB 钱包输入。
        ckb = self.node.getClient()
        wallet_key = self.generate_account(0)
        wallet_info = self.Ckb_cli.util_key_info_by_private_key(wallet_key)
        wallet_lock = self._wallet_lock(wallet_info)
        res_hash = self.Ckb_cli.wallet_transfer_by_private_key(
            self.account1_private_key, wallet_info["address"]["testnet"], 200, ckb.url
        )
        wallet_reserve = self._confirmed_wallet_output(res_hash, wallet_lock, 200 * CKB)

        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            wt_node = self._start_standalone_watchtower(proxy.url)
            wt_url = wt_node.get_client().url
            funding_tmpl, commit_tmpl, funding_deps, _ = self._resolve_script_deps(
                wt_node
            )
            channel_id = "0x" + "08" * 32
            derived = run_watchtower_fixture(
                self.hosted_wallet_assets,
                "derive-channel",
                {
                    "seed": 8,
                    "channel_id": channel_id,
                    "funding_lock_template": funding_tmpl,
                    "commitment_lock_template": commit_tmpl,
                    "delay_epoch": DELAY_EPOCH,
                    "commitment_number": 0,
                    "for_remote": False,
                    "local_amount": 100 * CKB,
                    "remote_amount": 200 * CKB,
                    "tlcs": [],
                    "funding_udt_type_script": None,
                },
            )
            commit_op, commitment = self._build_and_confirm_ckb_commitment(
                ckb, derived, funding_deps, 300 * CKB
            )
            commit_args = bytes.fromhex(
                derived["commitment_lock"]["args"].removeprefix("0x")
            )
            origin = self._epoch(
                ckb.get_block(commitment["tx_status"]["block_hash"])["header"]
            )
            self.node.stop_miner()

            # 2. 推进至 >= 1x 延迟，注册通道并获取 req_1。
            self._advance_to_epoch_and_median_time(ckb, origin + 1, 0)
            assert (
                rpc(
                    wt_url,
                    "create_watch_channel",
                    [derived["create_watch_channel_params"]],
                )
                is None
            )
            req_1 = self._wait_standalone_request(wt_url, channel_id, commit_op)
            assert req_1["content"]["key_purpose"] == {"type": "Settlement"}
            assert_external_funding_expiry_since(req_1, None)

            # 3. 附加 200 CKB 输入且设无效保留位 since=0x0100000000000000，签名提交 req_1。
            fee = 2000
            funded_1 = fund_ckb_claim(
                self,
                req_1["content"]["transaction"],
                wallet_reserve,
                200 * CKB,
                wallet_lock,
                wallet_key,
                fee=fee,
                input_since=hex(0x0100_0000_0000_0000),
            )
            signed_1 = run_watchtower_fixture(
                self.hosted_wallet_assets,
                "sign-settlement",
                {
                    "secret_key": derived["keys"]["local_settlement_sk"],
                    "transaction": funded_1,
                    "channel_id": channel_id,
                    "request_id": req_1["request_id"],
                },
            )
            c0 = proxy.request_cursor()
            applied_1 = rpc(
                wt_url, "submit_watchtower_signature", [signed_1["submit_params"]]
            )
            assert applied_1["type"] == "Applied", applied_1

            # 4. 等待 30 秒内切为新 req_2 != req_1（无公开退避），验证 req_1 零广播与退役。
            req_1_id = req_1["request_id"]
            deadline = time.monotonic() + 30
            req_2 = None
            while time.monotonic() < deadline:
                status = rpc(
                    wt_url,
                    "get_watchtower_signing_status",
                    [{"channel_id": channel_id}],
                )["status"]
                assert status["type"] != "Backoff", status
                if (
                    status["type"] == "ExternalFundingRequired"
                    and status["request_id"] != req_1_id
                ):
                    req_2 = status
                    break
                time.sleep(0.5)
            assert req_2 is not None, "30 秒内未发出替代 req_1 的新 req_2"
            assert (
                proxy_send_tx_matching_raw(
                    proxy, c0, signed_1["submit_params"]["signed_transaction"]
                )
                == []
            )
            assert proxy_send_tx_for_unlock(proxy, c0, commit_op, 0xFE) == []
            self._assert_tx_absent_on_chain(ckb, signed_1["tx_hash"])
            assert (
                ckb.get_live_cell(commit_op["index"], commit_op["tx_hash"])["status"]
                == "live"
            )
            retry_err = rpc(
                wt_url,
                "submit_watchtower_signature",
                [signed_1["submit_params"]],
                allow_error=True,
            )
            assert (
                "signature request id not found in pending requests"
                in retry_err.get("message", "")
            ), (retry_err)

            # 5. 复用同一 200 CKB 输入改 since=0x0 签署提交 req_2 并确认（同时核对模板一致与 req_1 全程零广播）。
            assert req_2["content"]["key_purpose"] == {"type": "Settlement"}, req_2
            assert_external_funding_expiry_since(req_2, None)
            assert req_2["content"]["transaction"] == req_1["content"]["transaction"], (
                req_1["content"]["transaction"],
                req_2["content"]["transaction"],
            )
            funded_2 = fund_ckb_claim(
                self,
                req_2["content"]["transaction"],
                wallet_reserve,
                200 * CKB,
                wallet_lock,
                wallet_key,
                fee=fee,
                input_since="0x0",
            )
            for field in (
                "version",
                "cell_deps",
                "header_deps",
                "outputs",
                "outputs_data",
            ):
                assert funded_2[field] == funded_1[field], field
            assert funded_2["inputs"][0] == funded_1["inputs"][0]
            assert (
                funded_2["inputs"][1]["previous_output"]
                == funded_1["inputs"][1]["previous_output"]
            )
            assert funded_2["inputs"][1]["since"] == "0x0"
            assert funded_1["inputs"][1]["since"] == hex(0x0100_0000_0000_0000)
            assert funded_2["witnesses"][0] == funded_1["witnesses"][0]
            signed_2 = run_watchtower_fixture(
                self.hosted_wallet_assets,
                "sign-settlement",
                {
                    "secret_key": derived["keys"]["local_settlement_sk"],
                    "transaction": funded_2,
                    "channel_id": channel_id,
                    "request_id": req_2["request_id"],
                },
            )
            c1 = proxy.request_cursor()
            assert proxy_send_tx_for_unlock(proxy, c0, commit_op, 0xFE, until=c1) == []
            applied_2 = rpc(
                wt_url, "submit_watchtower_signature", [signed_2["submit_params"]]
            )
            assert applied_2["type"] == "Applied", applied_2
            settled = self._confirm_hosted_settlement(
                {"tx_hash": signed_2["tx_hash"], "signature": signed_2["signature"]},
                funded_2,
                [commit_op, wallet_reserve],
            )
            assert (
                proxy_send_tx_matching_raw(
                    proxy, c0, signed_1["submit_params"]["signed_transaction"]
                )
                == []
            )
            self._assert_tx_absent_on_chain(ckb, signed_1["tx_hash"])
            assert (
                len(
                    proxy_send_tx_matching_raw(
                        proxy, c1, signed_2["submit_params"]["signed_transaction"]
                    )
                )
                >= 1
            )
            chain = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)
            net_ckb, actual_fee = chain.net_amounts(settled, commit_op, [wallet_lock])
            assert actual_fee == fee, actual_fee
            assert net_ckb == [100 * CKB - actual_fee], (net_ckb, actual_fee)
            succ = ckb.get_live_cell("0x0", settled["hash"], False)
            assert succ["status"] == "live", succ
            assert int(succ["cell"]["output"]["capacity"], 16) == 200 * CKB
            succ_args = bytes.fromhex(
                succ["cell"]["output"]["lock"]["args"].removeprefix("0x")
            )
            assert_commitment_args(succ_args, "v1", derived=True)
            assert_commitment_args_prefix(succ_args, commit_args)
            w2 = SettlementWitness.from_hex(settled["witnesses"][0], version="v1")
            assert w2.unlocks[0].unlock_type == 0xFE
            assert w2.remote_amount == 100 * CKB and w2.local_amount == 200 * CKB
            assert_successor_settlement_hash(succ_args, w2, zero_slot=0)
            self.logger.info(
                "WTPS-08 req_1=%s req_1_tx=%s req_2=%s req_2_tx=%s net_ckb=%d fee=%d",
                req_1_id,
                signed_1["tx_hash"],
                req_2["request_id"],
                settled["hash"],
                net_ckb[0],
                actual_fee,
            )
        finally:
            proxy.stop()

    # TEST-MAP: WTPS-10
    def test_terminal_final_party_sweep_allows_unexpired_tlc_in_standalone_watchtower(
        self,
    ):
        """
        1. 启动独立 Watchtower（经 CkbRpcProxy 接入），铸造并确认纯 CKB for_remote=false 承诺 Cell（C=450 CKB，local=200，remote=200，含 1 笔未过期 50 CKB TLC）。
        2. 推进至 >= 1x 延迟且保持 median_time < expiry - 60_000。
        3. 用 remote_settlement 私钥先提交并确认 0xFF 结算（衍生 Cell 250 CKB，remote 36B 槽全零，保留未过期 50 CKB TLC）。
        4. 调用 create_watch_channel 注册外部签名通道，获取单输出 0xFE 模板并签发提交。
        5. 确认时仍 median_time < expiry，核对单输出扫尾、local 净增 250 CKB - fee、衍生 Cell 变 unknown 及 remote 输出 200 CKB - fee_remote 仍 live。
        """
        # 拓扑：独立 Watchtower fnn (回环无 biscuit, 经 CkbRpcProxy) <-- 测试侧铸造的含未过期 TLC 的衍生承诺 Cell。
        # 1. 启动独立 Watchtower 并准备 450 CKB 承诺 Cell（含 1 笔未过期 50 CKB TLC）。
        ckb = self.node.getClient()
        local_payout_lock = self.get_account_script(self.generate_account(0))
        remote_payout_lock = self.get_account_script(self.generate_account(0))
        tip = ckb.get_tip_header()
        base_ms = max(
            int(time.time() * 1000),
            int(ckb.get_block_median_time(tip["hash"]), 16),
        )
        expiry_ms = base_ms + 3_600_000
        payment_hash = calculate_payment_hash("0x" + "10" * 32, "ckb_hash")

        proxy = CkbRpcProxy(ckb.url)
        proxy.start()
        try:
            wt_node = self._start_standalone_watchtower(proxy.url)
            wt_url = wt_node.get_client().url
            (
                funding_tmpl,
                commit_tmpl,
                funding_deps,
                commitment_deps,
            ) = self._resolve_script_deps(wt_node)
            channel_id = "0x" + "10" * 32
            derived = run_watchtower_fixture(
                self.hosted_wallet_assets,
                "derive-channel",
                {
                    "seed": 10,
                    "channel_id": channel_id,
                    "funding_lock_template": funding_tmpl,
                    "commitment_lock_template": commit_tmpl,
                    "delay_epoch": DELAY_EPOCH,
                    "commitment_number": 0,
                    "for_remote": False,
                    "local_amount": 200 * CKB,
                    "remote_amount": 200 * CKB,
                    "tlcs": [
                        {
                            "tlc_id_kind": "offered",
                            "tlc_id": 0,
                            "hash_algorithm": "ckb_hash",
                            "payment_amount": 50 * CKB,
                            "payment_hash": payment_hash,
                            "expiry_ms": expiry_ms,
                        }
                    ],
                    "funding_udt_type_script": None,
                },
            )
            commit_op, commitment = self._build_and_confirm_ckb_commitment(
                ckb, derived, funding_deps, 450 * CKB
            )
            commit_args = bytes.fromhex(
                derived["commitment_lock"]["args"].removeprefix("0x")
            )
            origin = self._epoch(
                ckb.get_block(commitment["tx_status"]["block_hash"])["header"]
            )
            self.node.stop_miner()

            # 2. 推进至 >= 1x 延迟且保持 median_time < expiry - 60_000。
            _, median_before = self._advance_to_epoch_and_median_time(
                ckb, origin + 1, 0
            )
            assert median_before < expiry_ms - 60_000, (median_before, expiry_ms)

            # 3. 用 remote_settlement 私钥先结 0xFF，生成 remote 36B 槽归零且保留未过期 TLC 的 250 CKB 衍生 Cell。
            initial_body = bytes.fromhex(
                derived["settlement_body_hex"].removeprefix("0x")
            )
            assert blake160(initial_body) == commit_args[36:56]
            w0_placeholder = (
                "0x"
                + (
                    XUDT_PREFIX
                    + bytes([1])
                    + initial_body
                    + bytes([0xFF, 0x00])
                    + bytes(65)
                ).hex()
            )
            parsed = SettlementWitness.from_hex(w0_placeholder, version="v1")
            assert len(parsed.tlcs) == 1
            assert parsed.remote_amount == 200 * CKB
            assert parsed.local_amount == 200 * CKB
            # for_remote=false：清零槽 1（local_* 字段，对应 remote 0xFF），保留槽 0（local）与未过期 TLC。
            next_w = deepcopy(parsed)
            next_w.unlocks = []
            next_w.local_pubkey_hash = bytes(20)
            next_w.local_amount = 0
            next_body = bytes.fromhex(next_w.to_hex()[2:])[17:]
            derived1_args = (
                commit_args[:36] + blake160(next_body) + bytes([1]) + commit_args[57:]
            )
            fee_remote = 2000
            remote_tx_unsigned = {
                "version": "0x0",
                "cell_deps": commitment_deps,
                "header_deps": [],
                "inputs": [{"previous_output": commit_op, "since": hex(DELAY_SINCE)}],
                "outputs": [
                    {
                        "capacity": hex(250 * CKB),
                        "lock": {
                            **derived["commitment_lock"],
                            "args": "0x" + derived1_args.hex(),
                        },
                        "type": None,
                    },
                    {
                        "capacity": hex(200 * CKB - fee_remote),
                        "lock": remote_payout_lock,
                        "type": None,
                    },
                ],
                "outputs_data": ["0x", "0x"],
                "witnesses": [w0_placeholder],
            }
            signed_remote = run_watchtower_fixture(
                self.hosted_wallet_assets,
                "sign-settlement",
                {
                    "secret_key": derived["keys"]["remote_settlement_sk"],
                    "transaction": remote_tx_unsigned,
                },
            )
            remote_tx_hash = ckb.send_transaction(signed_remote["signed_transaction"])
            assert remote_tx_hash == signed_remote["tx_hash"]
            self.Miner.miner_until_tx_committed(self.node, remote_tx_hash)
            derived1_op = {"tx_hash": remote_tx_hash, "index": "0x0"}
            remote_payout_op = {"tx_hash": remote_tx_hash, "index": "0x1"}
            assert (
                ckb.get_live_cell(derived1_op["index"], derived1_op["tx_hash"])[
                    "status"
                ]
                == "live"
            )
            assert (
                ckb.get_live_cell(
                    remote_payout_op["index"], remote_payout_op["tx_hash"]
                )["status"]
                == "live"
            )

            # 4. 注册外部签名通道，获取单输出 0xFE 模板并签发提交。
            assert (
                rpc(
                    wt_url,
                    "create_watch_channel",
                    [derived["create_watch_channel_params"]],
                )
                is None
            )
            req_1 = self._wait_standalone_request(wt_url, channel_id, derived1_op)
            assert req_1["content"]["key_purpose"] == {"type": "Settlement"}
            assert_external_funding_expiry_since(req_1, None)
            template = req_1["content"]["transaction"]
            assert len(template["outputs"]) == 1, template["outputs"]
            assert int(template["outputs"][0]["capacity"], 16) == 250 * CKB
            fee_local = 2000
            funded = fund_ckb_self_funded(template, local_payout_lock, fee=fee_local)
            signed_local = run_watchtower_fixture(
                self.hosted_wallet_assets,
                "sign-settlement",
                {
                    "secret_key": derived["keys"]["local_settlement_sk"],
                    "transaction": funded,
                    "channel_id": channel_id,
                    "request_id": req_1["request_id"],
                },
            )
            c0 = proxy.request_cursor()
            applied = rpc(
                wt_url, "submit_watchtower_signature", [signed_local["submit_params"]]
            )
            assert applied["type"] == "Applied", applied

            # 5. 确认单输出扫尾上链时 TLC 仍未过期，核对双方资金与衍生 Cell 消费。
            settled = self._confirm_hosted_settlement(
                {
                    "tx_hash": signed_local["tx_hash"],
                    "signature": signed_local["signature"],
                },
                funded,
                [derived1_op],
            )
            median_after = int(
                ckb.get_block_median_time(ckb.get_tip_header()["hash"]), 16
            )
            assert median_after < expiry_ms, (median_after, expiry_ms)
            assert (
                len(
                    proxy_send_tx_matching_raw(
                        proxy, c0, signed_local["submit_params"]["signed_transaction"]
                    )
                )
                >= 1
            )
            assert len(settled["outputs"]) == 1, settled["outputs"]
            assert not any(
                out["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
                for out in settled["outputs"]
            )
            assert (
                ckb.get_live_cell(derived1_op["index"], derived1_op["tx_hash"])[
                    "status"
                ]
                == "unknown"
            )
            local_w = SettlementWitness.from_hex(settled["witnesses"][0], version="v1")
            assert len(local_w.tlcs) == 1
            expected_tlc_expiry = 0x4000_0000_0000_0000 | (expiry_ms // 1000)
            rem_tlc = local_w.tlcs[0]
            assert rem_tlc.amount == 50 * CKB, rem_tlc
            assert rem_tlc.payment_hash == bytes.fromhex(payment_hash[2:]), rem_tlc
            assert rem_tlc.expiry == expected_tlc_expiry, (
                hex(rem_tlc.expiry),
                hex(expected_tlc_expiry),
            )
            assert (rem_tlc.expiry >> 56) == 0x40, hex(rem_tlc.expiry)
            assert median_after // 1000 < (rem_tlc.expiry & 0x00FF_FFFF_FFFF_FFFF), (
                median_after,
                hex(rem_tlc.expiry),
            )
            assert local_w.unlocks[0].unlock_type == 0xFE
            assert local_w.remote_amount == 200 * CKB
            assert local_w.local_pubkey_hash == bytes(20)
            assert local_w.local_amount == 0

            chain = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)
            local_net, actual_fee = chain.net_amounts(
                settled, derived1_op, [local_payout_lock]
            )
            assert actual_fee == fee_local
            assert local_net == [250 * CKB - actual_fee]
            remote_live = ckb.get_live_cell(
                remote_payout_op["index"], remote_payout_op["tx_hash"], False
            )
            assert remote_live["status"] == "live"
            assert int(remote_live["cell"]["output"]["capacity"], 16) == (
                200 * CKB - fee_remote
            )
            self.logger.info(
                "WTPS-10 remote_tx=%s local_tx=%s median_after=%d expiry_ms=%d local_net=%d fee=%d",
                remote_tx_hash,
                settled["hash"],
                median_after,
                expiry_ms,
                local_net[0],
                actual_fee,
            )
        finally:
            proxy.stop()
