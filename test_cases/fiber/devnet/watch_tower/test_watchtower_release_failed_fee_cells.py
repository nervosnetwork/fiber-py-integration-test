"""Watchtower fee-cell release on failed transaction build or send.

Covers nervosnetwork/fiber#1963:
- When a watchtower transaction build fails (e.g. a UDT settlement fails with
  ``Not enough capacity`` on a low-CKB wallet), picked fee cells must be
  released immediately from both ``held_cells`` and the per-round
  ``cell_collector`` so subsequent revocations and concurrent ``open_channel``
  funding on the same node are not starved for 60s.
- When ``send_transaction`` fails with a non-``-1107`` error mid-tick, the
  watchtower must release the failed tx's fee cells from both ``held_cells``
  and ``cell_collector`` while re-locking already-sent watchtower tx inputs so
  subsequent channels in the same tick succeed without double-spending.
"""

import http.server
import json
import shutil
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from framework.basic_fiber import FiberTest
from framework.config import DEFAULT_MIN_DEPOSIT_CKB

CKB = 100_000_000
DRAIN_TX_FEE = 100_000


class _IndexedSendErrorCkbProxy:
    """Minimal CKB JSON-RPC proxy that fails specific 1-based send_transaction calls."""

    def __init__(self, target_url: str):
        self.target_url = target_url
        self._server = None
        self._thread = None
        self.port = None
        self.url = None
        self._lock = threading.Lock()
        self._fail_ordinals: set[int] = set()
        self._fail_code = -32000
        self._fail_message = "injected transient send_transaction failure"
        self._send_attempts: list[dict] = []

    def arm_send_failures(
        self,
        ordinals: set[int],
        *,
        code: int = -32000,
        message: str = "injected transient send_transaction failure",
    ) -> None:
        with self._lock:
            self._fail_ordinals = set(ordinals)
            self._fail_code = code
            self._fail_message = message
            self._send_attempts.clear()

    def clear_send_failures(self) -> None:
        with self._lock:
            self._fail_ordinals.clear()

    def send_attempts(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._send_attempts]

    def start(self, port: int = 0) -> None:
        proxy_ref = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                content_length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(content_length)
                method = ""
                req_id = 0
                try:
                    rpc = json.loads(body)
                    if isinstance(rpc, dict):
                        method = rpc.get("method", "")
                        req_id = rpc.get("id", 0)
                except Exception:
                    pass

                if method == "send_transaction":
                    with proxy_ref._lock:
                        ordinal = len(proxy_ref._send_attempts) + 1
                        should_fail = ordinal in proxy_ref._fail_ordinals
                        fail_code = proxy_ref._fail_code
                        fail_message = proxy_ref._fail_message
                        if should_fail:
                            proxy_ref._send_attempts.append(
                                {
                                    "ordinal": ordinal,
                                    "injected_error": True,
                                    "code": fail_code,
                                }
                            )
                    if should_fail:
                        err_body = json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": fail_code, "message": fail_message},
                            }
                        ).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(err_body)
                        return

                req = urllib.request.Request(
                    proxy_ref.target_url,
                    data=body,
                    headers={"Content-Type": "application/json"},
                )
                try:
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        resp_body = resp.read()
                        if method == "send_transaction":
                            resp_json = json.loads(resp_body)
                            with proxy_ref._lock:
                                proxy_ref._send_attempts.append(
                                    {
                                        "ordinal": len(proxy_ref._send_attempts) + 1,
                                        "injected_error": False,
                                        "result": resp_json.get("result"),
                                        "error": resp_json.get("error"),
                                    }
                                )
                        self.send_response(resp.status)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(resp_body)
                except Exception:
                    self.send_error(502, "Proxy forwarding error")

            def log_message(self, format, *args):
                pass

        self._server = http.server.HTTPServer(("127.0.0.1", port), _Handler)
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            if self._thread is not None:
                self._thread.join(timeout=5)
            self._server = None
            self._thread = None


class TestWatchtowerReleaseFailedFeeCells(FiberTest):
    """Black-box regressions for watchtower fee-cell release on failed build or send."""

    start_fiber_config = {}

    def _default_fiber_config(self, **overrides) -> dict:
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()
        config = {
            "ckb_rpc_url": self.node.rpcUrl,
            "ckb_udt_whitelist": True,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                deploy_hash, deploy_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": deploy_hash,
            "xudt_cell_deps_index": deploy_index,
        }
        config.update(overrides)
        return config

    def _input_outpoints(self, tx_hash: str) -> set[tuple[str, str]]:
        tx = self.node.getClient().get_transaction(tx_hash)
        return {
            (inp["previous_output"]["tx_hash"], inp["previous_output"]["index"])
            for inp in tx["transaction"]["inputs"]
        }

    def _plain_ckb_cells(self, private_key: str) -> list[dict]:
        lock = self.get_account_script(private_key)
        cells = self.node.getClient().get_cells(
            {
                "script": lock,
                "script_type": "lock",
                "script_search_mode": "exact",
                "filter": {"output_data_len_range": ["0x0", "0x1"]},
            },
            "asc",
            "0x64",
            None,
        )["objects"]
        return [cell for cell in cells if cell["output"]["type"] is None]

    def _drain_plain_ckb_cells(
        self, private_key: str, recipient_private_key: str
    ) -> None:
        plain_cells = self._plain_ckb_cells(private_key)
        if not plain_cells:
            return
        total_cap = sum(int(cell["output"]["capacity"], 16) for cell in plain_cells)
        assert total_cap > 61 * CKB + DRAIN_TX_FEE, total_cap
        with tempfile.NamedTemporaryFile(suffix=".json") as tf:
            self.Ckb_cli.tx_init(tf.name, self.node.rpcUrl)
            for cell in plain_cells:
                self.Ckb_cli.tx_add_input(
                    cell["out_point"]["tx_hash"],
                    int(cell["out_point"]["index"], 16),
                    tf.name,
                    self.node.rpcUrl,
                )
            self.Ckb_cli.tx_add_output(
                {
                    "capacity": hex(total_cap - DRAIN_TX_FEE),
                    "lock": self.get_account_script(recipient_private_key),
                },
                "0x",
                tf.name,
            )
            sigs = self.Ckb_cli.tx_sign_inputs(private_key, tf.name, self.node.rpcUrl)
            for sig in sigs:
                self.Ckb_cli.tx_add_signature(
                    sig["lock-arg"], sig["signature"], tf.name, self.node.rpcUrl
                )
            tx_hash = self.Ckb_cli.tx_send(tf.name, self.node.rpcUrl).strip()
        self.Miner.miner_until_tx_committed(self.node, tx_hash, True)
        assert not self._plain_ckb_cells(private_key)

    @staticmethod
    def _wait_for_log_markers(
        log_path: Path, offset: int, markers: tuple[str, ...], timeout: float
    ) -> str:
        deadline = time.monotonic() + timeout
        content = ""
        while time.monotonic() < deadline:
            if log_path.exists():
                with log_path.open("rb") as log_file:
                    log_file.seek(offset)
                    content = log_file.read().decode(errors="replace")
                if all(marker in content for marker in markers):
                    return content
            time.sleep(0.25)
        raise AssertionError(
            f"log markers {markers!r} not observed within {timeout}s; tail:\n"
            f"{content[-1500:]}"
        )

    def _wait_for_spending_tx(
        self, target_outpoint: tuple[str, str], timeout: float
    ) -> str:
        """Wait until a transaction spending ``target_outpoint`` enters pool or commits."""
        ckb = self.node.getClient()
        target_tx_hash, target_index = target_outpoint
        target_lock = ckb.get_transaction(target_tx_hash)["transaction"]["outputs"][
            int(target_index, 16)
        ]["lock"]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for pending_hash in ckb.get_raw_tx_pool()["pending"]:
                if target_outpoint in self._input_outpoints(pending_hash):
                    return pending_hash
            live = ckb.get_live_cell(target_index, target_tx_hash)
            if live["status"] != "live":
                txs = ckb.get_transactions(
                    {
                        "script": target_lock,
                        "script_type": "lock",
                        "script_search_mode": "exact",
                    },
                    "desc",
                    "0x10",
                    None,
                )["objects"]
                for entry in txs:
                    tx_hash = entry["tx_hash"]
                    if (
                        tx_hash != target_tx_hash
                        and target_outpoint in self._input_outpoints(tx_hash)
                    ):
                        return tx_hash
            time.sleep(0.3)
        raise AssertionError(
            f"no transaction spent outpoint {target_outpoint} within {timeout}s"
        )

    # TEST-MAP: WT-FEE-REL-01
    def test_failed_udt_settlement_releases_fee_cell_for_subsequent_revocation(self):
        """
        拓扑: fiber1 <--(UDT 150/50)--> victim <--(CKB 1000/100)--> fiber2
        1. 启动内置瞭望塔节点 victim，分别与 fiber1 建立双向 UDT 通道、与 fiber2 建立 CKB 通道。
        2. 备份 fiber2 数据目录后由 fiber2 向 victim 支付 200 CKB，使 victim 保存旧承诺撤销数据，再回滚 fiber2。
        3. 停 victim，由 fiber1 强关 UDT 通道并确认上链、停 fiber1 并推进 epoch 使 UDT 承诺到期；转空 victim 富余纯 CKB 并仅注入单枚 150 CKB 手续费单元格。
        4. 启动 victim，待日志确认 UDT 结算因 Not enough capacity 失败后，立即由回滚的 fiber2 强关广播旧 CKB 承诺并确认上链。
        5. 断言在 25 秒（严格小于 60 秒持有窗）内，victim 用释放的 150 CKB 单元格发出并确认撤销惩罚交易，全额追回 1100 CKB 至 victim；随后借助追回本币自动完成原 UDT 通道结算，链上准确收到 50 UDT。
        """
        # 1. 启动 victim 并建立双向 UDT 通道（fiber1<->victim）与 CKB 通道（fiber2<->victim）。
        victim = self.start_new_fiber(
            self.generate_account(1000),
            self._default_fiber_config(fiber_watchtower_check_interval_seconds=5),
        )
        udt_script = self.get_account_udt_script(self.fiber1.account_private)
        udt_channel_id = self.open_channel(
            self.fiber1, victim, 150 * CKB, 50 * CKB, udt=udt_script
        )
        ckb_channel_id = self.open_channel(self.fiber2, victim, 1000 * CKB, 100 * CKB)

        # 2. 备份 fiber2 数据目录，完成一笔 200 CKB 付款使 victim 持有撤销数据，再停节点回滚 fiber2。
        self.fiber2.stop()
        bak_path = Path(self.fiber2.tmp_path) / "fiber.bak"
        shutil.rmtree(bak_path, ignore_errors=True)
        shutil.copytree(Path(self.fiber2.tmp_path) / "fiber", bak_path)
        self.fiber2.start(fnn_log_level=self.fnn_log_level)
        self.fiber2.connect_peer(victim)

        payment = self.fiber2.get_client().send_payment(
            {
                "amount": hex(200 * CKB),
                "target_pubkey": victim.get_pubkey(),
                "keysend": True,
            }
        )
        self.wait_payment_state(self.fiber2, payment["payment_hash"], "Success")
        self.wait_channel_tlcs_settled(self.fiber2, ckb_channel_id)
        self.wait_channel_tlcs_settled(victim, ckb_channel_id)

        victim.stop()
        self.fiber2.stop()
        shutil.rmtree(Path(self.fiber2.tmp_path) / "fiber")
        shutil.copytree(bak_path, Path(self.fiber2.tmp_path) / "fiber")

        # 3. fiber1 强关 UDT 通道确认上链后停 fiber1 并推进 epoch，将 victim 纯 CKB 钱包整形为单枚 150 CKB。
        self.fiber1.get_client().shutdown_channel(
            {"channel_id": udt_channel_id, "force": True}
        )
        udt_commitment_tx = self.wait_and_check_tx_pool_fee(1000, False)
        self.Miner.miner_until_tx_committed(self.node, udt_commitment_tx)
        self.fiber1.stop()
        self.node.stop_miner()
        try:
            self.node.getClient().generate_epochs("0x1", 0)
            for _ in range(3):
                self.Miner.miner_with_version(self.node, "0x0")
        finally:
            self.node.start_miner()

        self._drain_plain_ckb_cells(victim.account_private, self.fiber1.account_private)
        self.faucet(victim.account_private, 150)
        victim_plain_cells = self._plain_ckb_cells(victim.account_private)
        assert len(victim_plain_cells) == 1, victim_plain_cells
        fee_outpoint = (
            victim_plain_cells[0]["out_point"]["tx_hash"],
            victim_plain_cells[0]["out_point"]["index"],
        )
        assert int(victim_plain_cells[0]["output"]["capacity"], 16) == 150 * CKB

        # 4. 启动 victim，确认 UDT 结算因 Not enough capacity 失败后，立即由回滚的 fiber2 广播旧 CKB 承诺。
        victim_log = Path(victim.tmp_path) / "node.log"
        log_offset = victim_log.stat().st_size if victim_log.exists() else 0
        victim.start(fnn_log_level=self.fnn_log_level)
        self._wait_for_log_markers(
            victim_log,
            log_offset,
            ("Failed to build settlement tx:", "Not enough capacity"),
            timeout=25,
        )

        self.fiber2.start(fnn_log_level=self.fnn_log_level)
        self.fiber2.get_client().shutdown_channel(
            {"channel_id": ckb_channel_id, "force": True}
        )
        stale_ckb_commitment_tx = self.wait_and_check_tx_pool_fee(1000, False)
        self.Miner.miner_until_tx_committed(self.node, stale_ckb_commitment_tx)
        stale_ckb_outpoint = (stale_ckb_commitment_tx, "0x0")

        # 5. 断言 25 秒内（< 60s）撤销惩罚使用释放的 150 CKB 单元格上链追回资金，且随后自动结出 50 UDT。
        revocation_tx = self._wait_for_spending_tx(stale_ckb_outpoint, timeout=25)
        self.Miner.miner_until_tx_committed(self.node, revocation_tx)

        rev_inputs = self._input_outpoints(revocation_tx)
        assert stale_ckb_outpoint in rev_inputs, rev_inputs
        assert fee_outpoint in rev_inputs, rev_inputs

        rev_msg = self.get_tx_message(revocation_tx)
        victim_lock_arg = victim.get_account()["lock_arg"]
        assert rev_msg["output_cells"][0]["args"] == victim_lock_arg
        assert rev_msg["output_cells"][1]["args"] == victim_lock_arg
        assert (
            rev_msg["output_cells"][0]["capacity"]
            == rev_msg["input_cells"][0]["capacity"]
        )
        assert (
            self.node.getClient().get_live_cell("0x0", stale_ckb_commitment_tx)[
                "status"
            ]
            != "live"
        )

        udt_settlement_tx = self._wait_for_spending_tx(
            (udt_commitment_tx, "0x0"), timeout=30
        )
        self.Miner.miner_until_tx_committed(self.node, udt_settlement_tx)
        victim_udt_balance = self.udtContract.balance(
            self.node.getClient(),
            self.get_account_script(self.fiber1.account_private)["args"],
            self.get_account_script(victim.account_private)["args"],
        )
        assert victim_udt_balance == 50 * CKB, victim_udt_balance

    # TEST-MAP: WT-FEE-REL-02
    def test_failed_udt_settlement_releases_fee_cell_for_concurrent_open_channel(self):
        """
        拓扑: fiber1 <--(UDT 150/50)--> victim --(新开 CKB 110)--> fiber2
        1. 启动内置瞭望塔节点 victim，与 fiber1 建立双向 UDT 通道（150/50 UDT）。
        2. 停 victim，由 fiber1 强关 UDT 通道确认上链后停 fiber1 并推进 epoch 使 UDT 承诺到期。
        3. 转空 victim 富余纯 CKB 并仅注入单枚 180 CKB 单元格（不足 UDT 结算约 203 CKB，足够开 110 CKB 通道）。
        4. 启动 victim，待日志确认 UDT 结算因 Not enough capacity 失败后，立即由 victim 向 fiber2 发起 110 CKB 开通道并由 fiber2 接受。
        5. 断言在 35 秒（严格小于 60 秒持有窗）内，funding 使用释放的 180 CKB 单元格确认上链，victim 与 fiber2 双端均进入 ChannelReady 且余额准确。
        """
        # 1. 启动 victim 并与 fiber1 建立双向 UDT 通道（150/50 UDT）。
        victim = self.start_new_fiber(
            self.generate_account(1000),
            self._default_fiber_config(fiber_watchtower_check_interval_seconds=5),
        )
        udt_script = self.get_account_udt_script(self.fiber1.account_private)
        udt_channel_id = self.open_channel(
            self.fiber1, victim, 150 * CKB, 50 * CKB, udt=udt_script
        )

        # 2. 停 victim，fiber1 强关 UDT 通道确认上链后停 fiber1 并推进 epoch。
        victim.stop()
        self.fiber1.get_client().shutdown_channel(
            {"channel_id": udt_channel_id, "force": True}
        )
        udt_commitment_tx = self.wait_and_check_tx_pool_fee(1000, False)
        self.Miner.miner_until_tx_committed(self.node, udt_commitment_tx)
        self.fiber1.stop()
        self.node.stop_miner()
        try:
            self.node.getClient().generate_epochs("0x1", 0)
            for _ in range(3):
                self.Miner.miner_with_version(self.node, "0x0")
        finally:
            self.node.start_miner()

        # 3. 将 victim 纯 CKB 钱包整形为单枚 180 CKB 单元格（< ~203 CKB UDT 结算，> ~171 CKB 开通道）。
        self._drain_plain_ckb_cells(victim.account_private, self.fiber1.account_private)
        self.faucet(victim.account_private, 180)
        victim_plain_cells = self._plain_ckb_cells(victim.account_private)
        assert len(victim_plain_cells) == 1, victim_plain_cells
        fee_outpoint = (
            victim_plain_cells[0]["out_point"]["tx_hash"],
            victim_plain_cells[0]["out_point"]["index"],
        )
        assert int(victim_plain_cells[0]["output"]["capacity"], 16) == 180 * CKB

        # 4. 启动 victim，待日志确认 UDT 结算失败后，立即由 victim 向 fiber2 发起 110 CKB 开通道并由 fiber2 接受。
        victim_log = Path(victim.tmp_path) / "node.log"
        log_offset = victim_log.stat().st_size if victim_log.exists() else 0
        victim.start(fnn_log_level=self.fnn_log_level)
        self._wait_for_log_markers(
            victim_log,
            log_offset,
            ("Failed to build settlement tx:", "Not enough capacity"),
            timeout=25,
        )

        victim.connect_peer(self.fiber2)
        temporary_channel = victim.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(DEFAULT_MIN_DEPOSIT_CKB + 10 * CKB),
                "public": True,
            }
        )
        time.sleep(1)
        self.fiber2.get_client().accept_channel(
            {
                "temporary_channel_id": temporary_channel["temporary_channel_id"],
                "funding_amount": hex(DEFAULT_MIN_DEPOSIT_CKB),
            }
        )

        # 5. 断言在 35 秒（< 60s）内 funding 消费释放的 180 CKB 单元格并双端进入 ChannelReady。
        funding_tx = self._wait_for_spending_tx(fee_outpoint, timeout=25)
        self.Miner.miner_until_tx_committed(self.node, funding_tx)

        deadline = time.monotonic() + 20
        victim_ready = None
        peer_ready = None
        while time.monotonic() < deadline:
            v_channels = victim.get_client().list_channels(
                {"pubkey": self.fiber2.get_pubkey()}
            )["channels"]
            p_channels = self.fiber2.get_client().list_channels(
                {"pubkey": victim.get_pubkey()}
            )["channels"]
            if (
                v_channels
                and v_channels[0]["state"]["state_name"] == "ChannelReady"
                and p_channels
                and p_channels[0]["state"]["state_name"] == "ChannelReady"
            ):
                victim_ready = v_channels[0]
                peer_ready = p_channels[0]
                break
            time.sleep(0.5)

        assert (
            victim_ready is not None and peer_ready is not None
        ), "victim <-> fiber2 channel did not reach ChannelReady after failed UDT settlement"
        assert victim_ready["channel_id"] == peer_ready["channel_id"]
        assert int(victim_ready["local_balance"], 16) == 10 * CKB
        assert int(peer_ready["remote_balance"], 16) == 10 * CKB

    # TEST-MAP: WT-FEE-REL-03
    def test_failed_revocation_send_releases_collector_cell_in_same_tick(self):
        """
        拓扑: fiber1 <--(3 条 CKB 1000/100 通道)--> fiber2 --(独立瞭望塔)--> watchtower --(RPC代理)--> CKB
        1. 启动经本地 RPC 代理连链的独立瞭望塔 watchtower（巡检间隔 20s，恰有两枚 150 CKB 纯 CKB 单元格），配置 fiber2 使用该独立瞭望塔并在 fiber1<->fiber2 间建立 3 条 CKB 通道。
        2. 备份 fiber1 数据目录后，使用 build_router + send_payment_with_router 沿 3 条通道各自支付 100 CKB，确保 watchtower 为全部 3 条通道保存撤销数据。
        3. 停全部节点并回滚 fiber1，由 fiber1 强关全部 3 条通道使 3 笔旧承诺全部确认上链后停 fiber1。
        4. 停自动矿工保持交易池窗口，配置代理仅对第 2 次 send_transaction 注入非 -1107 错误（-32000）并启动 watchtower。
        5. 等待首轮巡检（PeriodicCheck）完成并断言仅执行 1 轮：代理记录 3 次 send_transaction（1/3 成功、2 注入失败），交易池同时有 2 笔撤销交易且输入完全无交集（分别花费两条不同旧承诺与两枚不同 150 CKB 手续费单元格）；恢复出块后全部确认归入 fiber2 锁脚本，待下轮巡检后剩余第 3 条旧承诺亦完成撤销追回。
        """
        proxy = _IndexedSendErrorCkbProxy(self.node.rpcUrl)
        proxy.start()
        miner_stopped = False

        try:
            # 1. 启动仅含两枚 150 CKB 纯 CKB 单元格的独立瞭望塔，配置 fiber2 接入并建立 3 条 CKB 通道。
            watchtower_privkey = self.generate_account(150)
            self.faucet(watchtower_privkey, 150)
            watchtower_fee_cells = self._plain_ckb_cells(watchtower_privkey)
            assert len(watchtower_fee_cells) == 2, watchtower_fee_cells
            expected_fee_outpoints = {
                (cell["out_point"]["tx_hash"], cell["out_point"]["index"])
                for cell in watchtower_fee_cells
            }

            watchtower = self.start_new_fiber(
                watchtower_privkey,
                self._default_fiber_config(
                    ckb_rpc_url=proxy.url,
                    fiber_watchtower_check_interval_seconds=20,
                ),
            )

            self.fiber2.stop()
            self.fiber2.prepare(
                {
                    "fiber_standalone_watchtower_rpc_url": watchtower.get_client().url,
                    "fiber_disable_built_in_watchtower": "true",
                }
            )
            self.fiber2.start(fnn_log_level=self.fnn_log_level)
            self.fiber1.connect_peer(self.fiber2)

            channel_ids = []
            for _ in range(3):
                channel_id = self.open_channel(
                    self.fiber1, self.fiber2, 1000 * CKB, 100 * CKB
                )
                channel_ids.append(channel_id)

            # 2. 备份 fiber1，沿 3 条通道逐条定向支付 100 CKB 使 watchtower 持久化全部 3 条撤销数据。
            self.fiber1.stop()
            bak_path = Path(self.fiber1.tmp_path) / "fiber.bak"
            shutil.rmtree(bak_path, ignore_errors=True)
            shutil.copytree(Path(self.fiber1.tmp_path) / "fiber", bak_path)
            self.fiber1.start(fnn_log_level=self.fnn_log_level)
            self.fiber1.connect_peer(self.fiber2)

            channels_by_id = {
                ch["channel_id"]: ch
                for ch in self.fiber1.get_client().list_channels(
                    {"pubkey": self.fiber2.get_pubkey()}
                )["channels"]
            }
            for channel_id in channel_ids:
                outpoint = channels_by_id[channel_id]["channel_outpoint"]
                router = self.fiber1.get_client().build_router(
                    {
                        "amount": hex(100 * CKB),
                        "udt_type_script": None,
                        "hops_info": [
                            {
                                "pubkey": self.fiber2.get_pubkey(),
                                "channel_outpoint": outpoint,
                            }
                        ],
                        "final_tlc_expiry_delta": None,
                    }
                )
                payment = self.fiber1.get_client().send_payment_with_router(
                    {
                        "payment_hash": None,
                        "invoice": None,
                        "keysend": True,
                        "custom_records": None,
                        "dry_run": False,
                        "udt_type_script": None,
                        "router": router["router_hops"],
                    }
                )
                self.wait_payment_state(self.fiber1, payment["payment_hash"], "Success")
                self.wait_channel_tlcs_settled(self.fiber1, channel_id)
                self.wait_channel_tlcs_settled(self.fiber2, channel_id)

            # 3. 停全部节点并回滚 fiber1，由 fiber1 强关全部 3 条通道将 3 笔旧承诺全部确认上链。
            self.fiber1.stop()
            self.fiber2.stop()
            watchtower.stop()
            shutil.rmtree(Path(self.fiber1.tmp_path) / "fiber")
            shutil.copytree(bak_path, Path(self.fiber1.tmp_path) / "fiber")
            self.fiber1.start(fnn_log_level=self.fnn_log_level)

            stale_commitment_outpoints = set()
            for channel_id in channel_ids:
                self.fiber1.get_client().shutdown_channel(
                    {"channel_id": channel_id, "force": True}
                )
                commit_tx = self.wait_and_check_tx_pool_fee(1000, False)
                self.Miner.miner_until_tx_committed(self.node, commit_tx)
                stale_commitment_outpoints.add((commit_tx, "0x0"))
            self.fiber1.stop()

            # 确认独立瞭望塔两枚 150 CKB 手续费单元格均完好。
            assert {
                (cell["out_point"]["tx_hash"], cell["out_point"]["index"])
                for cell in self._plain_ckb_cells(watchtower_privkey)
            } == expected_fee_outpoints

            # 4. 停自动矿工，代理仅对第 2 次 send_transaction 注入 -32000，启动 watchtower 执行首轮巡检。
            self.node.stop_miner()
            miner_stopped = True
            watchtower_log = Path(watchtower.tmp_path) / "node.log"
            watchtower_log_offset = (
                watchtower_log.stat().st_size if watchtower_log.exists() else 0
            )
            proxy.arm_send_failures({2})
            watchtower.start(fnn_log_level=self.fnn_log_level)

            # 5. 等待首轮巡检完成，断言仅 1 轮内即有两笔无冲突撤销交易同时入池，恢复出块及次轮巡检后全部追回。
            tick_log = self._wait_for_log_markers(
                watchtower_log,
                watchtower_log_offset,
                ("PeriodicCheck started", "PeriodicCheck finished elapsed:"),
                timeout=40,
            )
            assert tick_log.count("PeriodicCheck started") == 1, tick_log

            attempts = proxy.send_attempts()
            pending_txs = list(self.node.getClient().get_raw_tx_pool()["pending"])
            assert (
                len(attempts) == 3
            ), f"expected 3 send_transaction attempts: {attempts}"
            assert attempts[0]["injected_error"] is False and attempts[0].get("result")
            assert (
                attempts[1]["injected_error"] is True and attempts[1]["code"] == -32000
            )
            assert attempts[2]["injected_error"] is False and attempts[2].get("result")
            assert len(pending_txs) == 2, (
                f"expected 2 revocation txs pending in the same tick, got {pending_txs} "
                f"(attempts={attempts})"
            )

            inputs_a = self._input_outpoints(pending_txs[0])
            inputs_b = self._input_outpoints(pending_txs[1])
            assert not (
                inputs_a & inputs_b
            ), f"same-tick revocation txs double-spent a shared input: {inputs_a & inputs_b}"
            spent_commitments = (inputs_a | inputs_b) & stale_commitment_outpoints
            spent_fee_cells = (inputs_a | inputs_b) & expected_fee_outpoints
            assert len(spent_commitments) == 2, spent_commitments
            assert spent_fee_cells == expected_fee_outpoints, (
                spent_fee_cells,
                expected_fee_outpoints,
            )

            proxy.clear_send_failures()
            self.node.start_miner()
            miner_stopped = False

            fiber2_lock_arg = self.fiber2.get_account()["lock_arg"]
            watchtower_lock_arg = watchtower.get_account()["lock_arg"]
            for rev_tx in pending_txs:
                self.Miner.miner_until_tx_committed(self.node, rev_tx)
                rev_msg = self.get_tx_message(rev_tx)
                assert rev_msg["output_cells"][0]["args"] == fiber2_lock_arg
                assert rev_msg["output_cells"][1]["args"] == watchtower_lock_arg
                assert (
                    rev_msg["output_cells"][0]["capacity"]
                    == rev_msg["input_cells"][0]["capacity"]
                )

            remaining_commitments = stale_commitment_outpoints - spent_commitments
            assert len(remaining_commitments) == 1, remaining_commitments
            remaining_commitment = remaining_commitments.pop()

            final_rev_tx = self._wait_for_spending_tx(remaining_commitment, timeout=40)
            self.Miner.miner_until_tx_committed(self.node, final_rev_tx)
            final_rev_msg = self.get_tx_message(final_rev_tx)
            assert final_rev_msg["output_cells"][0]["args"] == fiber2_lock_arg
            assert final_rev_msg["output_cells"][1]["args"] == watchtower_lock_arg
        finally:
            if miner_stopped:
                self.node.start_miner()
            proxy.clear_send_failures()
            proxy.stop()
