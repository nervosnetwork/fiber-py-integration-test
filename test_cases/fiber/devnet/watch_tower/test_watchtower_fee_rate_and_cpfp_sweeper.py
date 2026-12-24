"""
Watchtower configurable fee rate and persistent CPFP + child-RBF sweeper tests.

Covers nervosnetwork/fiber#1823 (configurable watchtower_fee_rate, CKB min_fee_rate
adaptation & ceiling clamping, 1-layer CPFP bumping, child-RBF replacement honoring
min_replace_fee, RocksDB persistence and extra-input hold restoration across restart,
and ambiguous/rejected child broadcast recovery).
"""

import math
from pathlib import Path
import shutil
import time

import toml

from framework.basic_fiber import FiberTest
from framework.ckb_rpc_proxy import CkbRpcProxy
from framework.config import DEFAULT_MIN_DEPOSIT_CKB

SHANNONS_PER_CKB = 100_000_000


def _hex_int(value) -> int:
    if isinstance(value, int):
        return value
    return int(value, 16)


class TestWatchtowerFeeRateAndCpfpSweeper(FiberTest):
    """End-to-end devnet tests for Watchtower fee rate and persistent CPFP sweeper."""

    start_fiber_config = {
        "fiber_watchtower_check_interval_seconds": 3,
        "ckb_tx_tracing_polling_interval_ms": 1000,
    }

    # --- Pure observation / query / CKB config helpers (no silent business actions) ---

    def _pool_entries(self):
        """Return merged {tx_hash: entry} across pending and proposed in CKB tx pool."""
        raw = self.node.getClient().get_raw_tx_pool(True)
        entries = {}
        for bucket in ("pending", "proposed"):
            entries.update(raw.get(bucket, {}))
        return entries

    def _tx_input_outpoints(self, tx_hash):
        tx = self.node.getClient().get_transaction(tx_hash)
        assert tx is not None, f"transaction not found: {tx_hash}"
        return {
            (inp["previous_output"]["tx_hash"], inp["previous_output"]["index"])
            for inp in tx["transaction"]["inputs"]
        }

    def _tx_input_output_totals(self, tx_hash):
        """Independently compute (input_sum, output_sum, fee) from CKB get_transaction."""
        tx_resp = self.node.getClient().get_transaction(tx_hash)
        assert tx_resp is not None, f"transaction not found: {tx_hash}"
        tx = tx_resp["transaction"]
        input_sum = 0
        for inp in tx["inputs"]:
            prev_tx = self.node.getClient().get_transaction(
                inp["previous_output"]["tx_hash"]
            )
            assert prev_tx is not None
            prev_idx = _hex_int(inp["previous_output"]["index"])
            input_sum += _hex_int(
                prev_tx["transaction"]["outputs"][prev_idx]["capacity"]
            )
        output_sum = sum(_hex_int(out["capacity"]) for out in tx["outputs"])
        return input_sum, output_sum, input_sum - output_sum

    def _wait_for_new_pool_tx(self, known_hashes, timeout=45):
        """Wait until at least one tx hash outside known_hashes enters pending/proposed."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            entries = self._pool_entries()
            new_hashes = sorted(set(entries) - set(known_hashes))
            if new_hashes:
                return new_hashes, entries
            time.sleep(0.5)
        raise TimeoutError(
            f"No new tx entered CKB tx pool within {timeout}s; known={known_hashes}"
        )

    def _wait_for_cpfp_child(self, parent_tx_hash, excluded_hashes=(), timeout=45):
        """Wait for a pool tx whose inputs spend parent_tx_hash and is not in excluded_hashes."""
        excluded = set(excluded_hashes) | {parent_tx_hash}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            entries = self._pool_entries()
            for tx_hash in entries:
                if tx_hash in excluded:
                    continue
                outpoints = self._tx_input_outpoints(tx_hash)
                if any(op_tx == parent_tx_hash for op_tx, _ in outpoints):
                    return tx_hash, entries
            time.sleep(0.5)
        raise TimeoutError(
            f"No CPFP child spending {parent_tx_hash} appeared within {timeout}s; "
            f"pool={list(self._pool_entries())}"
        )

    def _assert_cpfp_child_invariants(
        self,
        parent_tx_hash,
        child_tx_hash,
        entries,
        *,
        min_bump_percent=None,
        max_fee_rate=None,
    ):
        """Verify 1-layer CPFP topology, capacity conservation, and package fee rate."""
        assert parent_tx_hash in entries, f"parent missing from pool: {parent_tx_hash}"
        assert child_tx_hash in entries, f"child missing from pool: {child_tx_hash}"

        parent_entry = entries[parent_tx_hash]
        child_entry = entries[child_tx_hash]

        # CKB get_raw_tx_pool(True) counts the transaction itself in ancestors_count/size:
        # root parent has ancestors_count == 1; a 1-layer CPFP child has ancestors_count == 2
        # and ancestors_size == parent_size + child_size.
        assert (
            _hex_int(parent_entry["ancestors_count"]) == 1
        ), f"expected root parent tx (ancestors_count=1), got {parent_entry}"
        assert (
            _hex_int(child_entry["ancestors_count"]) == 2
        ), f"expected 1-layer CPFP child (ancestors_count=2, parent+child), got {child_entry}"
        assert _hex_int(child_entry["ancestors_size"]) == (
            _hex_int(parent_entry["size"]) + _hex_int(child_entry["size"])
        ), f"unexpected CPFP package ancestors_size: parent={parent_entry}, child={child_entry}"

        # Independently verify child fee via input/output capacity conservation.
        _, _, child_fee_calc = self._tx_input_output_totals(child_tx_hash)
        child_fee_pool = _hex_int(child_entry["fee"])
        assert child_fee_calc == child_fee_pool, (
            f"capacity conservation mismatch: inputs-outputs={child_fee_calc} "
            f"vs pool fee={child_fee_pool}"
        )

        parent_fee = _hex_int(parent_entry["fee"])
        parent_size = _hex_int(parent_entry["size"])
        child_size = _hex_int(child_entry["size"])
        parent_rate = math.ceil(parent_fee * 1000 / parent_size)
        pkg_rate = math.ceil(
            (parent_fee + child_fee_pool) * 1000 / (parent_size + child_size)
        )

        assert (
            pkg_rate > parent_rate
        ), f"expected CPFP package rate ({pkg_rate}) > parent rate ({parent_rate})"
        if min_bump_percent is not None:
            expected_min_rate = math.ceil(parent_rate * (100 + min_bump_percent) / 100)
            if max_fee_rate is not None:
                expected_min_rate = min(expected_min_rate, max_fee_rate)
            assert pkg_rate >= expected_min_rate, (
                f"package rate {pkg_rate} below expected bumped rate {expected_min_rate} "
                f"(parent_rate={parent_rate}, bump={min_bump_percent}%)"
            )
        if max_fee_rate is not None:
            # Allow 1 shannon/KB ceiling rounding slack when fee = ceil(rate * size / 1000).
            assert (
                pkg_rate <= max_fee_rate + 1
            ), f"package rate {pkg_rate} exceeded max_fee_rate {max_fee_rate}"
        return {
            "parent_fee": parent_fee,
            "parent_size": parent_size,
            "parent_rate": parent_rate,
            "child_fee": child_fee_pool,
            "child_size": child_size,
            "pkg_rate": pkg_rate,
        }

    def _restart_ckb_with_tx_pool_rates(self, min_fee_rate, min_rbf_rate):
        """Update CKB node tx_pool min_fee_rate/min_rbf_rate and restart CKB."""
        self.node.stop()
        ckb_toml = toml.load(self.node.ckb_toml_path)
        ckb_toml["tx_pool"]["min_fee_rate"] = min_fee_rate
        ckb_toml["tx_pool"]["min_rbf_rate"] = min_rbf_rate
        with open(self.node.ckb_toml_path, "w", encoding="utf-8") as fh:
            toml.dump(ckb_toml, fh)
        self.node.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                info = self.node.getClient().tx_pool_info()
                if (
                    _hex_int(info["min_fee_rate"]) == min_fee_rate
                    and _hex_int(info["min_rbf_rate"]) == min_rbf_rate
                ):
                    return info
            except Exception:
                pass
            time.sleep(0.5)
        raise TimeoutError(
            f"CKB did not report min_fee_rate={min_fee_rate}, min_rbf_rate={min_rbf_rate}"
        )

    def _wait_log_contains(self, fiber, needle, offset=0, timeout=30):
        log_path = Path(fiber.tmp_path) / "node.log"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if log_path.is_file():
                with log_path.open("rb") as fh:
                    fh.seek(offset)
                    content = fh.read().decode(errors="replace")
                if needle in content:
                    return content
            time.sleep(0.5)
        raise TimeoutError(
            f"Log {log_path} did not contain {needle!r} within {timeout}s"
        )

    # TEST-MAP: FIB-CKB-SWP-01
    def test_watchtower_configured_fee_rate_and_ceiling(self):
        """
        拓扑：fiber1 <-> fiber2（单 CKB devnet 节点）。
        1. fiber2 配置 watchtower_fee_rate=3000、sweeper_enabled=false；开公共通道并正常强关，
           推进 epoch 后停矿观察 Watchtower 正常结算交易按约 3000 shannons/KB 入池并上链到账。
        2. 再开新通道并构造旧承诺攻击（回滚 fiber1 数据目录后强关旧承诺并挖出）。
        3. 重启 CKB 将 min_fee_rate 升至 5000、min_rbf_rate 升至 6000；fiber2 配置
           watchtower_fee_rate=1000、sweeper_max_fee_rate=2000（低于池门槛）启动，
           断言被钳制在上限、交易池无维权交易且日志记录钳制/拒绝。
        4. 将 fiber2 的 sweeper_max_fee_rate 调高至 10000 并重启，断言 Watchtower 自动适配
           5000 shannons/KB 发出维权交易入池，复矿上链后 fiber2 完整收回通道资金。
        """
        # 1. 配置自定义 watchtower_fee_rate=3000，验证正常结算交易费率与到账回归。
        self.fiber2.stop()
        self.fiber2.prepare(
            {
                "ckb_watchtower_fee_rate": 3000,
                "ckb_sweeper_max_fee_rate": 20000,
                "ckb_sweeper_enabled": False,
            }
        )
        self.fiber2.start(fnn_log_level=self.fnn_log_level)
        self.fiber1.connect_peer(self.fiber2)

        channel_id_settle = self.open_channel(
            self.fiber1, self.fiber2, 500 * SHANNONS_PER_CKB, 500 * SHANNONS_PER_CKB
        )
        payment = self.fiber1.get_client().send_payment(
            {
                "amount": hex(50 * SHANNONS_PER_CKB),
                "target_pubkey": self.fiber2.get_pubkey(),
                "keysend": True,
            }
        )
        self.wait_payment_state(self.fiber1, payment["payment_hash"], "Success")

        fiber2_settle_channel = [
            ch
            for ch in self.fiber2.get_client().list_channels(
                {"pubkey": self.fiber1.get_pubkey()}
            )["channels"]
            if ch["channel_id"] == channel_id_settle
        ]
        assert len(fiber2_settle_channel) == 1
        fiber2_local_before_settle = _hex_int(fiber2_settle_channel[0]["local_balance"])
        assert fiber2_local_before_settle == 550 * SHANNONS_PER_CKB

        self.fiber1.get_client().shutdown_channel(
            {"channel_id": channel_id_settle, "force": True}
        )
        commit_tx_settle = self.wait_and_check_tx_pool_fee(1000, False)
        self.Miner.miner_until_tx_committed(self.node, commit_tx_settle)
        for _ in range(3):
            self.Miner.miner_with_version(self.node, "0x0")

        fiber2_chain_before_settle = self.get_fiber_balance(self.fiber2)["chain"]["ckb"]

        # 停止 fiber1，推进 epoch 使 fiber2 侧 Watchtower 触发正常结算并停矿观察费率。
        self.fiber1.stop()
        self.node.stop_miner()
        try:
            self.node.getClient().generate_epochs("0x1", 0)
            new_hashes, entries = self._wait_for_new_pool_tx(set(), timeout=45)
            assert len(new_hashes) == 1, f"unexpected settlement pool txs: {new_hashes}"
            settlement_tx = new_hashes[0]
            settle_fee = _hex_int(entries[settlement_tx]["fee"])
            settle_size = _hex_int(entries[settlement_tx]["size"])
            settle_rate = settle_fee * 1000 / settle_size
            assert 2700 <= settle_rate <= 3600, (
                f"expected settlement fee rate around 3000 sh/KB, got {settle_rate:.1f} "
                f"(fee={settle_fee}, size={settle_size})"
            )
            self.Miner.miner_until_tx_committed(self.node, settlement_tx)

            # 独立核对正常结算交易花费该承诺输出、资金精确到账 fiber2 地址且链上余额一致。
            assert any(
                op_tx == commit_tx_settle
                for op_tx, _ in self._tx_input_outpoints(settlement_tx)
            ), f"settlement_tx {settlement_tx} did not spend commit_tx {commit_tx_settle}"
            settle_msg = self.get_tx_message(settlement_tx)
            fiber2_lock_arg = self.fiber2.get_account()["lock_arg"]
            fiber2_outputs = [
                cell
                for cell in settle_msg["output_cells"]
                if cell["args"] == fiber2_lock_arg
            ]
            assert fiber2_outputs, (
                f"expected settlement output locked to fiber2 ({fiber2_lock_arg}), "
                f"got {settle_msg['output_cells']}"
            )
            fiber2_inputs = [
                cell
                for cell in settle_msg["input_cells"]
                if cell["args"] == fiber2_lock_arg
            ]
            fiber2_net_received = sum(
                cell["capacity"] for cell in fiber2_outputs
            ) - sum(cell["capacity"] for cell in fiber2_inputs)
            commit_in_cap = settle_msg["input_cells"][0]["capacity"]
            remaining_commit_cap = (
                settle_msg["output_cells"][0]["capacity"]
                if settle_msg["output_cells"][0]["args"] != fiber2_lock_arg
                else 0
            )
            unlocked_cap = commit_in_cap - remaining_commit_cap
            assert fiber2_net_received == unlocked_cap - settle_fee, (
                f"fiber2 net settlement {fiber2_net_received} != unlocked {unlocked_cap} "
                f"- fee {settle_fee}"
            )
            assert (
                fiber2_local_before_settle
                <= unlocked_cap
                <= fiber2_local_before_settle + DEFAULT_MIN_DEPOSIT_CKB
            ), (
                f"unexpected unlocked settlement capacity {unlocked_cap}, "
                f"expected in [{fiber2_local_before_settle}, "
                f"{fiber2_local_before_settle + DEFAULT_MIN_DEPOSIT_CKB}]"
            )
            fiber2_chain_after_settle = self.get_fiber_balance(self.fiber2)["chain"][
                "ckb"
            ]
            assert (
                fiber2_chain_after_settle - fiber2_chain_before_settle
                == fiber2_net_received
            ), (
                f"fiber2 on-chain balance delta "
                f"{fiber2_chain_after_settle - fiber2_chain_before_settle} "
                f"!= settlement net received {fiber2_net_received}"
            )
        finally:
            self.node.start_miner()

        self.fiber1.start(fnn_log_level=self.fnn_log_level)
        self.fiber1.connect_peer(self.fiber2)

        # 2. 开第二条公共通道并制造旧承诺攻击（回滚 fiber1 数据目录后强关旧承诺并挖出）。
        channel_id_rev = self.open_channel(
            self.fiber1, self.fiber2, 500 * SHANNONS_PER_CKB, 500 * SHANNONS_PER_CKB
        )
        self.fiber1.stop()
        backup_dir = f"{self.fiber1.tmp_path}/fiber.bak"
        shutil.rmtree(backup_dir, ignore_errors=True)
        shutil.copytree(f"{self.fiber1.tmp_path}/fiber", backup_dir)
        self.fiber1.start(fnn_log_level=self.fnn_log_level)
        self.fiber1.connect_peer(self.fiber2)

        payment2 = self.fiber1.get_client().send_payment(
            {
                "amount": hex(100 * SHANNONS_PER_CKB),
                "target_pubkey": self.fiber2.get_pubkey(),
                "keysend": True,
            }
        )
        self.wait_payment_state(self.fiber1, payment2["payment_hash"], "Success")

        self.fiber1.stop()
        self.fiber2.stop()
        shutil.rmtree(f"{self.fiber1.tmp_path}/fiber")
        shutil.copytree(backup_dir, f"{self.fiber1.tmp_path}/fiber")
        self.fiber1.start(fnn_log_level=self.fnn_log_level)
        self.fiber1.get_client().shutdown_channel(
            {"channel_id": channel_id_rev, "force": True}
        )
        stale_commit_tx = self.wait_and_check_tx_pool_fee(1000, False)
        self.Miner.miner_until_tx_committed(self.node, stale_commit_tx)
        self.fiber1.stop()

        # 3. 调高 CKB min_fee_rate=5000，验证 sweeper_max_fee_rate=2000 严格钳制不越限。
        self.node.stop_miner()
        try:
            self._restart_ckb_with_tx_pool_rates(5000, 6000)

            log_path = Path(self.fiber2.tmp_path) / "node.log"
            clamp_offset = log_path.stat().st_size if log_path.is_file() else 0
            self.fiber2.prepare(
                {
                    "ckb_watchtower_fee_rate": 1000,
                    "ckb_sweeper_max_fee_rate": 2000,
                    "ckb_sweeper_enabled": False,
                }
            )
            self.fiber2.start(fnn_log_level=self.fnn_log_level)

            self._wait_log_contains(
                self.fiber2,
                "exceeds watchtower fee ceiling; clamping",
                offset=clamp_offset,
                timeout=30,
            )
            # 等待至少一轮 PeriodicCheck 完成，确认维权交易因费率上限钳制未被接收进池。
            self._wait_log_contains(
                self.fiber2,
                "PoolRejectedTransactionByMinFeeRate",
                offset=clamp_offset,
                timeout=30,
            )
            assert (
                not self._pool_entries()
            ), f"expected empty pool when ceiling < min_fee_rate, got {self._pool_entries()}"

            # 4. 提高上限至 10000 后重启 fiber2，断言适配池最低费率 >=5000 并成功上链维权。
            self.fiber2.stop()
            self.fiber2.prepare(
                {
                    "ckb_watchtower_fee_rate": 1000,
                    "ckb_sweeper_max_fee_rate": 10000,
                    "ckb_sweeper_enabled": False,
                }
            )
            self.fiber2.start(fnn_log_level=self.fnn_log_level)

            new_hashes, entries = self._wait_for_new_pool_tx(set(), timeout=45)
            assert len(new_hashes) == 1, f"unexpected revocation pool txs: {new_hashes}"
            revocation_tx = new_hashes[0]
            rev_fee = _hex_int(entries[revocation_tx]["fee"])
            rev_size = _hex_int(entries[revocation_tx]["size"])
            rev_rate = math.ceil(rev_fee * 1000 / rev_size)
            assert rev_rate >= 5000, (
                f"expected revocation fee rate >= 5000 sh/KB, got {rev_rate} "
                f"(fee={rev_fee}, size={rev_size})"
            )
            assert (
                rev_rate <= 10000
            ), f"expected revocation fee rate <= ceiling 10000, got {rev_rate}"

            self.Miner.miner_until_tx_committed(self.node, revocation_tx)
            tx_msg = self.get_tx_message(revocation_tx)
            assert (
                tx_msg["output_cells"][0]["args"]
                == self.fiber2.get_account()["lock_arg"]
            )
            assert (
                tx_msg["output_cells"][0]["capacity"]
                == tx_msg["input_cells"][0]["capacity"]
            )
        finally:
            self._restart_ckb_with_tx_pool_rates(1000, 1500)
            self.node.start_miner()

    # TEST-MAP: FIB-CKB-SWP-02
    def test_cpfp_sweeper_bumps_pending_watchtower_revocation_and_respects_disable(
        self,
    ):
        """
        拓扑：fiber1 <-> fiber2（含 Watchtower CPFP）；fiber3（sweeper_enabled=false 对照）<-> fiber2。
        1. fiber1 与 fiber2 开公共通道（双方各 500 CKB），完成付款后回滚 fiber1 强关旧承诺并挖出。
        2. 停矿后启动启用 sweeper（interval=3s, bump=50%, max=20000）的 fiber2，等待维权父交易
           入池，继续滞留超过 bump 间隔；断言交易池产生恰好 1 笔单层 CPFP 子交易，父交易哈希不变、
           包费率按比例抬升且容量守恒；复矿后父子双双上链且维权资金归属 fiber2。
        3. 将 fiber2 与新节点 fiber3 均设为 sweeper_enabled=false 并互连，停矿后开通道使 funding 交易
           滞留池中超过两倍 bump 间隔，断言不产生任何 CPFP 子交易，复矿后通道正常进入 ChannelReady。
        """
        # 1. 建立通道并制造旧承诺攻击，挖出旧承诺交易。
        channel_id = self.open_channel(
            self.fiber1, self.fiber2, 500 * SHANNONS_PER_CKB, 500 * SHANNONS_PER_CKB
        )
        self.fiber1.stop()
        backup_dir = f"{self.fiber1.tmp_path}/fiber.bak"
        shutil.rmtree(backup_dir, ignore_errors=True)
        shutil.copytree(f"{self.fiber1.tmp_path}/fiber", backup_dir)
        self.fiber1.start(fnn_log_level=self.fnn_log_level)
        self.fiber1.connect_peer(self.fiber2)

        payment = self.fiber1.get_client().send_payment(
            {
                "amount": hex(100 * SHANNONS_PER_CKB),
                "target_pubkey": self.fiber2.get_pubkey(),
                "keysend": True,
            }
        )
        self.wait_payment_state(self.fiber1, payment["payment_hash"], "Success")

        self.fiber1.stop()
        self.fiber2.stop()
        shutil.rmtree(f"{self.fiber1.tmp_path}/fiber")
        shutil.copytree(backup_dir, f"{self.fiber1.tmp_path}/fiber")
        self.fiber1.start(fnn_log_level=self.fnn_log_level)
        self.fiber1.get_client().shutdown_channel(
            {"channel_id": channel_id, "force": True}
        )
        stale_commit_tx = self.wait_and_check_tx_pool_fee(1000, False)
        self.Miner.miner_until_tx_committed(self.node, stale_commit_tx)
        self.fiber1.stop()

        # 2. 停矿启动开启 CPFP sweeper 的 fiber2，观察维权父交易与单层 CPFP 子交易并校验包费率。
        self.node.stop_miner()
        try:
            self.fiber2.prepare(
                {
                    "ckb_watchtower_fee_rate": 1000,
                    "ckb_sweeper_enabled": True,
                    "ckb_sweeper_bump_interval_seconds": 3,
                    "ckb_sweeper_fee_bump_percent": 50,
                    "ckb_sweeper_max_fee_rate": 20000,
                }
            )
            self.fiber2.start(fnn_log_level=self.fnn_log_level)

            new_hashes, _ = self._wait_for_new_pool_tx(set(), timeout=45)
            assert (
                len(new_hashes) == 1
            ), f"expected single revocation parent tx: {new_hashes}"
            revocation_tx = new_hashes[0]

            child_tx, entries = self._wait_for_cpfp_child(revocation_tx, timeout=45)
            assert set(entries) == {
                revocation_tx,
                child_tx,
            }, f"expected exactly parent + 1 CPFP child in pool, got {list(entries)}"
            self._assert_cpfp_child_invariants(
                revocation_tx,
                child_tx,
                entries,
                min_bump_percent=50,
                max_fee_rate=20000,
            )

            self.Miner.miner_until_tx_committed(self.node, revocation_tx)
            self.Miner.miner_until_tx_committed(self.node, child_tx)
            rev_msg = self.get_tx_message(revocation_tx)
            assert (
                rev_msg["output_cells"][0]["args"]
                == self.fiber2.get_account()["lock_arg"]
            )
            assert (
                rev_msg["output_cells"][0]["capacity"]
                == rev_msg["input_cells"][0]["capacity"]
            )
        finally:
            self.node.start_miner()

        # 3. 对照组：将 fiber2 与新节点 fiber3 均设为 sweeper_enabled=false，
        # 停矿开通道并确认超过两倍 bump 间隔后不产生任何 CPFP 子交易。
        self.fiber2.stop()
        self.fiber2.prepare(
            {
                "ckb_sweeper_enabled": False,
                "ckb_sweeper_bump_interval_seconds": 2,
                "ckb_sweeper_fee_bump_percent": 50,
            }
        )
        self.fiber2.start(fnn_log_level=self.fnn_log_level)

        self.fiber3 = self.start_new_fiber(
            self.generate_account(1000),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "ckb_sweeper_enabled": False,
                "ckb_sweeper_bump_interval_seconds": 2,
                "ckb_sweeper_fee_bump_percent": 50,
            },
        )
        self.fiber3.connect_peer(self.fiber2)

        self.node.stop_miner()
        try:
            self.fiber3.get_client().open_channel(
                {
                    "pubkey": self.fiber2.get_pubkey(),
                    "funding_amount": hex(300 * SHANNONS_PER_CKB),
                    "public": True,
                }
            )
            new_hashes, _ = self._wait_for_new_pool_tx(set(), timeout=45)
            assert len(new_hashes) == 1
            funding_tx = new_hashes[0]

            # 等待超过两倍 bump 间隔（6 秒），确认禁用 sweeper 后始终没有子交易生成。
            time.sleep(6)
            entries_after = self._pool_entries()
            assert set(entries_after) == {
                funding_tx
            }, f"sweeper_enabled=false unexpectedly emitted extra txs: {list(entries_after)}"
            self.Miner.miner_until_tx_committed(self.node, funding_tx)
        finally:
            self.node.start_miner()

        self.wait_for_channel_state(
            self.fiber3.get_client(), self.fiber2.get_pubkey(), "ChannelReady"
        )

    # TEST-MAP: FIB-CKB-SWP-03
    def test_cpfp_child_rbf_replacement_honors_min_replace_fee_and_caps_at_max_fee_rate(
        self,
    ):
        """
        拓扑：fiber3（开启 sweeper，max_fee_rate=4000）-> fiber2 开公共通道（300 CKB）。
        1. 启动配置 interval=3s、bump=50%、max_fee_rate=4000 的 fiber3 并连接 fiber2。
        2. 停矿后发起 open_channel 使 funding 父交易滞留池中，等待首笔 CPFP 子交易 child_1，
           记录其费用与 CKB 返回的 min_replace_fee。
        3. 保持停矿等待下一个 bump 间隔，断言 child_2 替换 child_1（child_1 离开 pending 池、
           父交易哈希不变、池内仅 2 笔交易），且 child_2 费用 >= child_1 的 min_replace_fee、
           容量守恒。
        4. 继续滞留直至触及 max_fee_rate=4000 上限，断言包费率不超过上限且停止继续替换；
           复矿后父交易与最终子交易上链，通道进入 ChannelReady。
        """
        # 1. 启动配置短间隔与 4000 sh/KB 上限的 fiber3，连接 fiber2。
        self.fiber3 = self.start_new_fiber(
            self.generate_account(1000),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "ckb_sweeper_enabled": True,
                "ckb_sweeper_bump_interval_seconds": 3,
                "ckb_sweeper_fee_bump_percent": 50,
                "ckb_sweeper_max_fee_rate": 4000,
            },
        )
        self.fiber3.connect_peer(self.fiber2)

        # 2. 停矿发起开通道，等待 funding 父交易与首笔 CPFP 子交易 child_1 入池。
        self.node.stop_miner()
        try:
            self.fiber3.get_client().open_channel(
                {
                    "pubkey": self.fiber2.get_pubkey(),
                    "funding_amount": hex(300 * SHANNONS_PER_CKB),
                    "public": True,
                }
            )
            new_hashes, _ = self._wait_for_new_pool_tx(set(), timeout=45)
            assert len(new_hashes) == 1
            funding_tx = new_hashes[0]

            child_1, entries_1 = self._wait_for_cpfp_child(funding_tx, timeout=45)
            assert set(entries_1) == {funding_tx, child_1}
            self._assert_cpfp_child_invariants(
                funding_tx,
                child_1,
                entries_1,
                min_bump_percent=50,
                max_fee_rate=4000,
            )
            child_1_info = self.node.getClient().get_transaction(child_1)
            assert (
                child_1_info["min_replace_fee"] is not None
            ), f"CKB did not report min_replace_fee for pending child_1: {child_1_info}"
            child_1_mrf = _hex_int(child_1_info["min_replace_fee"])

            # 3. 继续停矿等待下一次 bump，验证 child_2 按 min_replace_fee 替换 child_1。
            child_2, entries_2 = self._wait_for_cpfp_child(
                funding_tx, excluded_hashes=(child_1,), timeout=45
            )
            assert (
                child_1 not in entries_2
            ), f"old child_1 still in pool after RBF replacement: {list(entries_2)}"
            assert set(entries_2) == {
                funding_tx,
                child_2,
            }, f"expected exactly funding_tx + child_2, got {list(entries_2)}"
            metrics_2 = self._assert_cpfp_child_invariants(
                funding_tx, child_2, entries_2, max_fee_rate=4000
            )
            assert (
                metrics_2["child_fee"] >= child_1_mrf
            ), f"child_2 fee {metrics_2['child_fee']} < child_1 min_replace_fee {child_1_mrf}"

            # 4. 等待触及 max_fee_rate=4000 上限并确认此后至少两个完整 bump 间隔不再产生替换交易。
            bump_interval = 3
            cap_rate = 4000
            stable_window = bump_interval * 2 + 1
            latest_child = child_2
            final_metrics = metrics_2
            reached_cap = False
            stabilized = False
            stable_since = time.monotonic()
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                cur_entries = self._pool_entries()
                assert funding_tx in cur_entries
                other_hashes = [h for h in cur_entries if h != funding_tx]
                assert len(other_hashes) == 1, f"unexpected pool state: {cur_entries}"
                cur_child = other_hashes[0]
                final_metrics = self._assert_cpfp_child_invariants(
                    funding_tx, cur_child, cur_entries, max_fee_rate=cap_rate
                )
                if cur_child != latest_child:
                    latest_child = cur_child
                    stable_since = time.monotonic()

                # 当当前包费率已达到上限，或按 CKB min_replace_fee 再提一次费就会越过上限时，
                # 即可判定已贴近 sweeper_max_fee_rate 上限。
                cur_child_info = self.node.getClient().get_transaction(latest_child)
                cur_mrf = (
                    _hex_int(cur_child_info["min_replace_fee"])
                    if cur_child_info and cur_child_info.get("min_replace_fee")
                    else None
                )
                next_rbf_exceeds_cap = (
                    cur_mrf is not None
                    and math.ceil(
                        (final_metrics["parent_fee"] + cur_mrf)
                        * 1000
                        / (final_metrics["parent_size"] + final_metrics["child_size"])
                    )
                    > cap_rate
                )
                reached_cap = (
                    final_metrics["pkg_rate"] >= cap_rate or next_rbf_exceeds_cap
                )
                if reached_cap and time.monotonic() - stable_since >= stable_window:
                    stabilized = True
                    break
                time.sleep(0.5)

            assert reached_cap, (
                f"CPFP child RBF did not approach max_fee_rate={cap_rate} within 45s; "
                f"latest_child={latest_child}, metrics={final_metrics}"
            )
            assert stabilized, (
                f"CPFP child {latest_child} did not remain unchanged for {stable_window}s "
                f"after approaching max_fee_rate={cap_rate}; metrics={final_metrics}"
            )

            # 确认稳定后复矿上链。
            final_entries = self._pool_entries()
            assert set(final_entries) == {funding_tx, latest_child}
            self._assert_cpfp_child_invariants(
                funding_tx, latest_child, final_entries, max_fee_rate=cap_rate
            )
            self.Miner.miner_until_tx_committed(self.node, funding_tx)
            self.Miner.miner_until_tx_committed(self.node, latest_child)
        finally:
            self.node.start_miner()

        self.wait_for_channel_state(
            self.fiber3.get_client(), self.fiber2.get_pubkey(), "ChannelReady"
        )

    # TEST-MAP: FIB-CKB-SWP-04
    def test_cpfp_sweeper_persists_extra_inputs_across_restart_and_continues_rbf(self):
        """
        拓扑：fiber3（三枚独立 UTXO：562 / 100 / 500 CKB）-> fiber2 开紧找零通道，重启后再向 fiber1 开通道。
        1. 为新账户按序充入 562 CKB、100 CKB、500 CKB 三枚独立 cell，启动开启 sweeper（interval=5s）的 fiber3。
        2. 停矿后 fiber3 向 fiber2 发起 funding_amount = 501 CKB - 1000 shannons 的开通道交易，
           使父交易找零仅略高于 61 CKB，迫使首笔 CPFP 子交易 child_1 抓取 1 枚额外钱包 cell。
        3. 停矿状态下停止并重启 fiber3，断言重启日志记录恢复持久化目标；重启后立即从 fiber3 向 fiber1
           新开一条 200 CKB 通道，断言新 funding 交易未复用 child_1 占用的额外 cell。
        4. 等待重启后的下一次 bump 间隔，断言 child_2 通过 RBF 替换 child_1、复用完全相同的额外输入
           且费用 >= child_1 的 min_replace_fee，父交易哈希不变；复矿并多挖 4 块后两条通道均 Ready。
        """
        # 1. 为 fiber3 准备三枚独立 cell（562 / 100 / 500 CKB）并启动节点。
        account3 = self.generate_account(562)
        self.faucet(account3, 100)
        self.faucet(account3, 500)

        self.fiber3 = self.start_new_fiber(
            account3,
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "ckb_sweeper_enabled": True,
                "ckb_sweeper_bump_interval_seconds": 8,
                "ckb_sweeper_fee_bump_percent": 200,
                "ckb_sweeper_max_fee_rate": 50000,
            },
        )
        self.fiber3.connect_peer(self.fiber2)
        self.fiber3.connect_peer(self.fiber1)

        # 2. 停矿发起紧找零 funding 交易，验证 child_1 必须抓取 1 枚额外钱包 cell。
        self.node.stop_miner()
        try:
            self.fiber3.get_client().open_channel(
                {
                    "pubkey": self.fiber2.get_pubkey(),
                    "funding_amount": hex(501 * SHANNONS_PER_CKB - 1800),
                    "public": True,
                }
            )
            new_hashes, _ = self._wait_for_new_pool_tx(set(), timeout=45)
            assert len(new_hashes) == 1
            funding_tx_1 = new_hashes[0]

            child_1, entries_1 = self._wait_for_cpfp_child(funding_tx_1, timeout=45)
            self._assert_cpfp_child_invariants(
                funding_tx_1, child_1, entries_1, max_fee_rate=50000
            )
            child_1_inputs = self._tx_input_outpoints(child_1)
            extra_inputs_1 = {op for op in child_1_inputs if op[0] != funding_tx_1}
            assert len(extra_inputs_1) >= 1, (
                f"expected tight-change CPFP child_1 to collect extra wallet cell, "
                f"got inputs={child_1_inputs}"
            )
            child_1_mrf = _hex_int(
                self.node.getClient().get_transaction(child_1)["min_replace_fee"]
            )

            # 3. 停矿状态下重启 fiber3，验证持久化恢复与并发 funding 不抢占额外 cell。
            log_path = Path(self.fiber3.tmp_path) / "node.log"
            restart_offset = log_path.stat().st_size if log_path.is_file() else 0
            self.fiber3.stop()
            self.fiber3.start(fnn_log_level=self.fnn_log_level)
            self._wait_log_contains(
                self.fiber3,
                "Restored persisted CPFP sweeper targets",
                offset=restart_offset,
                timeout=30,
            )

            # 确认重启后原父子交易仍在池中，并立即向 fiber1 新开第二条通道验证不抢币。
            pool_after_restart = self._pool_entries()
            assert funding_tx_1 in pool_after_restart
            assert child_1 in pool_after_restart

            self.fiber3.connect_peer(self.fiber1)
            self.fiber3.get_client().open_channel(
                {
                    "pubkey": self.fiber1.get_pubkey(),
                    "funding_amount": hex(200 * SHANNONS_PER_CKB),
                    "public": True,
                }
            )
            # 等待不以 funding_tx_1 为父交易的第二笔 funding 交易入池。
            funding_tx_2 = None
            deadline_f2 = time.monotonic() + 45
            while time.monotonic() < deadline_f2:
                for tx_h in self._pool_entries():
                    if tx_h in (funding_tx_1, child_1):
                        continue
                    if not any(
                        op_tx == funding_tx_1
                        for op_tx, _ in self._tx_input_outpoints(tx_h)
                    ):
                        funding_tx_2 = tx_h
                        break
                if funding_tx_2 is not None:
                    break
                time.sleep(0.5)
            assert (
                funding_tx_2 is not None
            ), f"second funding tx did not appear in pool: {list(self._pool_entries())}"
            funding_tx_2_inputs = self._tx_input_outpoints(funding_tx_2)
            assert not (funding_tx_2_inputs & extra_inputs_1), (
                f"post-restart funding reused sweeper extra cell: "
                f"{funding_tx_2_inputs & extra_inputs_1}"
            )

            # 4. 等待重启后的子交易 RBF，确认复用同一额外输入且满足 min_replace_fee。
            child_2, entries_2 = self._wait_for_cpfp_child(
                funding_tx_1, excluded_hashes=(child_1,), timeout=45
            )
            assert child_1 not in entries_2
            assert funding_tx_1 in entries_2
            child_2_inputs = self._tx_input_outpoints(child_2)
            extra_inputs_2 = {op for op in child_2_inputs if op[0] != funding_tx_1}
            assert extra_inputs_2 == extra_inputs_1, (
                f"expected RBF child_2 to reuse exact extra inputs {extra_inputs_1}, "
                f"got {extra_inputs_2}"
            )
            metrics_2 = self._assert_cpfp_child_invariants(
                funding_tx_1, child_2, entries_2, max_fee_rate=50000
            )
            assert (
                metrics_2["child_fee"] >= child_1_mrf
            ), f"post-restart child_2 fee {metrics_2['child_fee']} < mrf {child_1_mrf}"

            for tx_h in (funding_tx_1, child_2, funding_tx_2):
                self.Miner.miner_until_tx_committed(self.node, tx_h)
            # 多挖 4 个确认块，确认 sweeper 清理已确认目标无异常。
            for _ in range(4):
                self.Miner.miner_with_version(self.node, "0x0")
        finally:
            self.node.start_miner()

        self.wait_for_channel_state(
            self.fiber3.get_client(), self.fiber2.get_pubkey(), "ChannelReady"
        )
        self.wait_for_channel_state(
            self.fiber3.get_client(), self.fiber1.get_pubkey(), "ChannelReady"
        )

    # TEST-MAP: FIB-CKB-SWP-05
    def test_cpfp_ambiguous_send_timeout_preserves_accepted_child(self):
        """
        拓扑：fiber3 --(CkbRpcProxy)--> CKB，fiber3 -> fiber2 开公共通道（300 CKB）。
        1. 启动 CkbRpcProxy 并将 fiber3（interval=4s, bump=50%）指向该代理，连接 fiber2。
        2. 停矿后 fiber3 发起 open_channel，确认 funding 父交易入池后，在代理上设置一次性的
           drop_response_after_forward_once("send_transaction")，使首笔子交易送达 CKB 入池后断连。
        3. 确认代理触发断连、child_1 留在 CKB pending 池且无平行子交易，且日志确认将其提升为
           current_child；等待下一个 bump 间隔，断言 child_2 按 min_replace_fee 替换 child_1。
        4. 复矿使父交易与 child_2 上链，断言通道进入 ChannelReady。
        """
        proxy = CkbRpcProxy(self.node.rpcUrl)
        proxy.start()
        try:
            # 1. 启动通过 CkbRpcProxy 连接 CKB 的 fiber3。
            self.fiber3 = self.start_new_fiber(
                self.generate_account(1000),
                {
                    "ckb_rpc_url": proxy.url,
                    "ckb_sweeper_enabled": True,
                    "ckb_sweeper_bump_interval_seconds": 4,
                    "ckb_sweeper_fee_bump_percent": 50,
                    "ckb_sweeper_max_fee_rate": 20000,
                },
            )
            self.fiber3.connect_peer(self.fiber2)

            # 2. 停矿开通道并等父交易入池，再注入首笔子交易转发入池后断连。
            self.node.stop_miner()
            try:
                self.fiber3.get_client().open_channel(
                    {
                        "pubkey": self.fiber2.get_pubkey(),
                        "funding_amount": hex(300 * SHANNONS_PER_CKB),
                        "public": True,
                    }
                )
                new_hashes, _ = self._wait_for_new_pool_tx(set(), timeout=45)
                assert len(new_hashes) == 1
                funding_tx = new_hashes[0]

                log_path = Path(self.fiber3.tmp_path) / "node.log"
                send_offset = log_path.stat().st_size if log_path.is_file() else 0
                proxy.drop_response_after_forward_once("send_transaction")

                assert proxy.wait_for_dropped_response(
                    timeout=30
                ), "proxy did not intercept child send_transaction within 30s"

                # 3. 确认 child_1 已在池中被保留并提升，下一间隔正常 RBF 替换为 child_2。
                child_1, entries_1 = self._wait_for_cpfp_child(funding_tx, timeout=15)
                assert set(entries_1) == {funding_tx, child_1}
                self._wait_log_contains(
                    self.fiber3,
                    "CPFP child tx confirmed in mempool after send error; promoted pending child",
                    offset=send_offset,
                    timeout=30,
                )
                child_1_mrf = _hex_int(
                    self.node.getClient().get_transaction(child_1)["min_replace_fee"]
                )

                child_2, entries_2 = self._wait_for_cpfp_child(
                    funding_tx, excluded_hashes=(child_1,), timeout=45
                )
                assert child_1 not in entries_2
                assert set(entries_2) == {funding_tx, child_2}
                metrics_2 = self._assert_cpfp_child_invariants(
                    funding_tx, child_2, entries_2, max_fee_rate=20000
                )
                assert metrics_2["child_fee"] >= child_1_mrf

                # 4. 复矿上链并确认通道进入 ChannelReady。
                self.Miner.miner_until_tx_committed(self.node, funding_tx)
                self.Miner.miner_until_tx_committed(self.node, child_2)
            finally:
                self.node.start_miner()

            self.wait_for_channel_state(
                self.fiber3.get_client(), self.fiber2.get_pubkey(), "ChannelReady"
            )
        finally:
            proxy.stop()

    # TEST-MAP: FIB-CKB-SWP-06
    def test_cpfp_rejected_child_broadcast_rolls_back_and_releases_extra_input(self):
        """
        拓扑：fiber3（两枚独立 UTXO：562 / 100 CKB）--(CkbRpcProxy)--> CKB，fiber3 -> fiber2 开紧找零通道。
        1. 为新账户充入 562 CKB 与 100 CKB 两枚独立 cell，启动通过 CkbRpcProxy 连接 CKB 的 fiber3。
        2. 停矿后 fiber3 向 fiber2 发起紧找零开通道交易，确认 funding 父交易入池后，立即在代理上
           拦截 send_transaction 返回 -32000 错误，使首笔 CPFP 子交易未能送达 CKB。
        3. 等待代理拦截并确认日志回滚未入池子交易、CKB 交易池仅有父交易；解除代理拦截后等待下一次
           bump，断言 sweeper 立即重新选中同一枚 100 CKB 额外 cell 成功广播子交易。
        4. 复矿使父交易与子交易上链，断言通道进入 ChannelReady。
        """
        proxy = CkbRpcProxy(self.node.rpcUrl)
        proxy.start()
        try:
            # 1. 为 fiber3 准备 562 CKB + 100 CKB 两枚独立 cell 并通过代理启动节点。
            account3 = self.generate_account(562)
            self.faucet(account3, 100)

            self.fiber3 = self.start_new_fiber(
                account3,
                {
                    "ckb_rpc_url": proxy.url,
                    "ckb_sweeper_enabled": True,
                    "ckb_sweeper_bump_interval_seconds": 3,
                    "ckb_sweeper_fee_bump_percent": 200,
                    "ckb_sweeper_max_fee_rate": 50000,
                },
            )
            self.fiber3.connect_peer(self.fiber2)

            # 2. 停矿发起紧找零开通道，父交易入池后拦截 send_transaction 模拟明确广播失败。
            self.node.stop_miner()
            try:
                self.fiber3.get_client().open_channel(
                    {
                        "pubkey": self.fiber2.get_pubkey(),
                        "funding_amount": hex(501 * SHANNONS_PER_CKB - 1800),
                        "public": True,
                    }
                )
                new_hashes, _ = self._wait_for_new_pool_tx(set(), timeout=45)
                assert len(new_hashes) == 1
                funding_tx = new_hashes[0]

                log_path = Path(self.fiber3.tmp_path) / "node.log"
                fail_offset = log_path.stat().st_size if log_path.is_file() else 0
                proxy.block_method_with_error(
                    "send_transaction",
                    code=-32000,
                    message="injected child broadcast rejection",
                )

                assert proxy.wait_for_blocked_method(
                    timeout=30
                ), "proxy did not observe blocked child send_transaction within 30s"
                self._wait_log_contains(
                    self.fiber3,
                    "Failed to broadcast CPFP child tx (confirmed absent); cleared pending child",
                    offset=fail_offset,
                    timeout=30,
                )
                assert set(self._pool_entries()) == {funding_tx}, (
                    f"expected only parent tx after rejected child broadcast, "
                    f"got {list(self._pool_entries())}"
                )

                # 3. 解除拦截，确认已释放的 100 CKB 额外 cell 立即可被下一 tick 重新选中并成功广播。
                proxy.unblock_methods()
                child_tx, entries = self._wait_for_cpfp_child(funding_tx, timeout=45)
                assert set(entries) == {funding_tx, child_tx}
                child_inputs = self._tx_input_outpoints(child_tx)
                extra_inputs = {op for op in child_inputs if op[0] != funding_tx}
                assert len(extra_inputs) == 1, (
                    f"expected rolled-back 100 CKB cell to be re-picked immediately, "
                    f"got inputs={child_inputs}"
                )
                self._assert_cpfp_child_invariants(
                    funding_tx,
                    child_tx,
                    entries,
                    min_bump_percent=200,
                    max_fee_rate=50000,
                )

                # 4. 复矿上链并确认通道进入 ChannelReady。
                self.Miner.miner_until_tx_committed(self.node, funding_tx)
                self.Miner.miner_until_tx_committed(self.node, child_tx)
            finally:
                proxy.unblock_methods()
                self.node.start_miner()

            self.wait_for_channel_state(
                self.fiber3.get_client(), self.fiber2.get_pubkey(), "ChannelReady"
            )
        finally:
            proxy.stop()
