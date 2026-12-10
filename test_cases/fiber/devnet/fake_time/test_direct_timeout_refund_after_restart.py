"""强关退款后核对原通道结清及收款方发票过期（Fiber #1753、#1831）。"""

import time
from pathlib import Path

import pytest

from framework.basic_clock_fiber import BasicClockFiber
from framework.basic_fiber import COMMIT_LOCK_CODE_HASH
from framework.fiber_rpc import FiberRPCTransportError
from framework.helper.channel_settlement import ChannelSettlement
from framework.helper.fiber_ops import (
    calculate_payment_hash,
    get_channel,
    restart_fiber,
    start_fiber,
    wait_for_result,
)
from framework.helper.settlement_witness import CKB
from framework.rpc import RPCClient


class TestDirectTimeoutRefundAfterRestart(BasicClockFiber):
    # 不复用同哈希重付用例的节点、时钟或持久化数据。
    tmp_path_name = "tmp/clock-fiber-direct-refund"
    ckb_rpc_port, ckb_p2p_port = 38114, 38125
    fiber1_rpc_port, fiber1_p2p_port = 38228, 38227
    fiber2_rpc_port, fiber2_p2p_port = 38229, 38230
    extra_fiber_rpc_port, extra_fiber_p2p_port = 38251, 38402
    fnn_log_level = "info"
    start_fiber_config = {"fiber_watchtower_check_interval_seconds": 3}

    # TEST-MAP: MPP1705-09
    # TEST-MAP: PSET-01
    # TEST-MAP: PSET-03
    def test_direct_timeout_refund_then_sender_restart_and_new_payment(self):
        """
        1. A 分别与 B、C 建立公开 CKB 通道；先付清 B 200 CKB，记下原通道账本。
        2. A 向 B 支付 100 CKB 持单；两端承诺后停 B，由 A 强关并确认原 funding 已消费。
        3. 推进集群时钟并等链上达到该 TLC 的到期点，核实无原像退款和旧付款 Failed。
        4. B 仍离线，用原目录重启 A；重启前后 B 的同一笔余额都在链上，原通道仍等待。
        5. 恢复 B，在票面有效期内只读查到原票 Expired；核对双方到账、原通道已结束等待。
        6. B 用正确原像结算被拒；复查原票仍为 Expired，A、B 的链上余额各自不变。
        7. A 通过健康通道向 C 另付 1 CKB；新款成功、余额只变一次，旧款仍 Failed 且无原像。
        """
        # 1. B ← A → C：两条通道均公开；A 各出资 1,000 CKB，对端业务出资 0，零路由费。
        settlement = ChannelSettlement(self.node.getClient(), COMMIT_LOCK_CODE_HASH)
        sender, receiver = self.fiber1, self.fiber2
        healthy = self.start_new_fiber(self.generate_account(10000))
        delay = 0x10000000001  # 1 epoch
        public = {"public": True, "commitment_delay_epoch": hex(delay)}
        old_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, 0, 0, other_config=public
        )
        healthy_id = self.open_channel(
            sender, healthy, 1000 * CKB, 0, 0, 0, other_config=public
        )
        assert healthy_id != old_id
        for node in (sender, receiver, healthy):
            node.get_client().try_count, node.get_client().timeout = 1, 10
        wait_for_result(
            "付款方同步两条公开通道",
            lambda: len(sender.get_client().graph_channels({})["channels"]) >= 2,
        )
        old_peers = (sender, receiver)
        opening = [
            int(get_channel(node, old_id)["local_balance"], 16) for node in old_peers
        ]
        prepaid = sender.get_client().send_payment(
            {
                "target_pubkey": receiver.get_pubkey(),
                "amount": hex(200 * CKB),
                "keysend": True,
                "max_fee_amount": "0x0",
            }
        )
        self.wait_payment_state(sender, prepaid["payment_hash"], "Success", timeout=120)
        for node, balance, delta in zip(old_peers, opening, (-200 * CKB, 200 * CKB)):
            self.wait_channel_tlcs_settled(
                node, old_id, timeout=120, expected_local_balance=balance + delta
            )
        old = settlement.snapshot_channel(
            sender, receiver, old_id, commitment_delay_epoch=delay
        )

        # 2. 另开持单；原像只在测试端。记录原 TLC 两端的承诺，再停 B、强关并跟踪实际 funding。
        preimage = self.generate_random_preimage()
        payment_hash = calculate_payment_hash(preimage, "ckb_hash")
        assert payment_hash != prepaid["payment_hash"]
        invoice_lifetime_s = 72 * 60 * 60  # 长于该付款的 48 小时 TLC 总期限上限。
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(100 * CKB),
                "currency": "Fibd",
                "payment_hash": payment_hash,
                "hash_algorithm": "ckb_hash",
                "final_expiry_delta": hex(10_800_000),
                "expiry": hex(invoice_lifetime_s),
            }
        )
        invoice_data = invoice["invoice"]["data"]
        assert invoice_data["payment_hash"] == payment_hash
        assert {"expiry_time": hex(invoice_lifetime_s)} in invoice_data["attrs"]
        invoice_deadline_ms = (
            int(invoice_data["timestamp"], 16) + invoice_lifetime_s * 1000
        )
        held = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "tlc_expiry_limit": hex(172_800_000),
            }
        )
        assert held["payment_hash"] == payment_hash, held
        self.wait_invoice_state(receiver, payment_hash, "Received", timeout=120)
        settlement.record_committed_tlcs(old, payment_hash)
        assert len(old["tlcs"]) == 1 and old["sent"] == 100 * CKB

        def old_payment_status():
            row = sender.get_client().get_payment({"payment_hash": payment_hash})
            assert row["payment_hash"] == payment_hash, row
            assert (
                row["status"] != "Success" and row.get("payment_preimage") is None
            ), row
            return row["status"]

        old_payment_status()
        receiver.stop()
        sender.get_client().shutdown_channel({"channel_id": old_id, "force": True})
        owner_locks = [
            self.get_account_script(node.account_private) for node in old_peers
        ]
        chain = settlement.track_commitment(old["funding"], owner_locks)

        # 3. 时间跳跃不是退款证据：等链上中位时间到期后，仍须看到原 TLC 的确认消费和 A 的净到账。
        expiry_ms = int(old["tlcs"][0]["expiry"], 16)
        assert expiry_ms > self.cluster_clock.now_ms(), "原强关交易确认前 TLC 已到期"
        assert expiry_ms + 1000 < invoice_deadline_ms, "推进到 TLC 到期点会越过票面期限"
        self.advance_time_to(expiry_ms + 1000, mine_epochs=1)
        self.wait_chain_median_time(expiry_ms)
        try:
            receiver_cell, receiver_capacity = settlement.wait_direct_timeout_refund(
                old, chain, payment_hash, preimage, now_s=self.cluster_clock.now_s
            )
        except AssertionError:
            self.log_sender_tail(sender)
            raise
        wait_for_result(
            "退款后旧付款 Failed 且无原像",
            lambda: old_payment_status() == "Failed",
            timeout=420,
        )

        # 4. B 仍离线。用重启前记录的同一 outpoint 和通道 ID，在重启前后各查一次。
        settlement.assert_receiver_balance_pending(
            old, receiver_cell, receiver_capacity
        )
        restart_fiber(sender, peers=(healthy,))
        settlement.assert_receiver_balance_pending(
            old, receiver_cell, receiver_capacity
        )
        assert old_payment_status() == "Failed"

        # 5. 原目录恢复 B；先只读查票，不让 settle_invoice 触发过期。再等原通道结清。
        receiver_ready = start_fiber(receiver)

        def original_invoice_status():
            result = receiver.get_client().get_invoice({"payment_hash": payment_hash})
            assert result["invoice"]["data"]["payment_hash"] == payment_hash, result
            assert self.cluster_clock.now_ms() < invoice_deadline_ms, "原票已到票面期限"
            return result["status"]

        wait_for_result(
            "收款方重启后，提交原像前查到原票 Expired",
            lambda: original_invoice_status() == "Expired",
            timeout=420,
        )
        assert time.monotonic() - receiver_ready <= 420, "原票过期状态未在观察窗内出现"
        try:
            settlement.wait_refunded_channel_close(
                old, chain, payment_hash, preimage, receiver_capacity
            )
        except (AssertionError, FiberRPCTransportError):
            self.log_sender_tail(sender)
            raise

        # 6. B 已领回原有份额且链费已入账。在健康付款前，逐方比较结算请求前后的余额。
        ckb = RPCClient(self.node.rpcUrl, timeout=10, try_count=1)

        def indexed_wallet_balances(min_height):
            rows = [
                ckb.get_cells_capacity(
                    {
                        "script": lock,
                        "script_type": "lock",
                        "script_search_mode": "exact",
                    }
                )
                for lock in owner_locks
            ]
            if all(int(row["block_number"], 16) >= min_height for row in rows):
                return tuple(int(row["capacity"], 16) for row in rows)
            return None

        ckb.deadline = time.monotonic() + 60
        payout_height = ckb.get_tip_block_number()  # 已包含 B 最后一笔确认到账。
        balances_before = wait_for_result(
            "双方余额索引已覆盖最后到账区块",
            lambda: indexed_wallet_balances(payout_height),
            timeout=60,
        )
        assert self.cluster_clock.now_ms() < invoice_deadline_ms, "提交原像前票面已到期"
        with pytest.raises(Exception, match=r"(?i)\binvoice (?:is )?already expired\b"):
            receiver.get_client().settle_invoice(
                {"payment_hash": payment_hash, "payment_preimage": preimage}
            )

        ckb.deadline = time.monotonic() + 60
        next_height = ckb.get_tip_block_number() + 1  # 由已运行的 devnet 矿工出块。
        balances_after = wait_for_result(
            "双方余额索引已覆盖拒绝结算后的新区块",
            lambda: indexed_wallet_balances(next_height),
            timeout=60,
        )
        assert original_invoice_status() == "Expired"
        assert balances_after == balances_before, (balances_before, balances_after)
        assert old_payment_status() == "Failed"

        # 7. 不重付旧款；用不同哈希向 C 发送一笔 1 CKB keysend，检查两端余额和锁定。
        healthy_peers = (sender, healthy)
        before = [
            self.wait_channel_tlcs_settled(node, healthy_id, timeout=120)
            for node in healthy_peers
        ]
        probe = sender.get_client().send_payment(
            {
                "target_pubkey": healthy.get_pubkey(),
                "amount": hex(CKB),
                "keysend": True,
                "max_fee_amount": "0x0",
            }
        )
        assert probe["payment_hash"] not in (payment_hash, prepaid["payment_hash"])
        self.wait_payment_state(sender, probe["payment_hash"], "Success", timeout=120)
        for node, row, delta in zip(healthy_peers, before, (-CKB, CKB)):
            after = self.wait_channel_tlcs_settled(
                node,
                healthy_id,
                timeout=120,
                expected_local_balance=int(row["local_balance"], 16) + delta,
            )
            assert (
                int(after["remote_balance"], 16)
                == int(row["remote_balance"], 16) - delta
            )
        assert old_payment_status() == "Failed"

    def log_sender_tail(self, sender):
        # CI 的 pytest 报告保留付款方尾日志；不依赖 teardown 后的节点目录。
        log_path = Path(sender.tmp_path) / "node.log"
        try:
            with log_path.open("rb") as node_log:
                node_log.seek(max(0, log_path.stat().st_size - 16_384))
                self.logger.warning(
                    "PSET-01 sender node.log tail:\n%s",
                    node_log.read(16_384).decode(errors="replace"),
                )
        except OSError as error:
            self.logger.warning("PSET-01 sender node.log unavailable: %s", error)
