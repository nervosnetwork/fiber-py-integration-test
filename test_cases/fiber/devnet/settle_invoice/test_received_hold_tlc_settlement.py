"""Settlement of Received hold invoices, including after receiver restart (#1831).

PR #1289 adds a dedicated path for hold invoices that are already Received
and later get a preimage. It also rejects duplicate same-invoice hold TLCs
while the invoice is already Received.
"""

import hashlib
import time

import pytest

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH, FiberTest
from framework.helper.channel_settlement import CKB, ChannelSettlement
from framework.helper.fiber_ops import start_fiber, wait_for_result


def _sha256_hex(preimage_hex):
    raw = bytes.fromhex(preimage_hex.replace("0x", ""))
    return "0x" + hashlib.sha256(raw).hexdigest()


class TestReceivedHoldTlcSettlement(FiberTest):
    def _new_hold_invoice(self, amount):
        preimage = self.generate_random_preimage()
        payment_hash = _sha256_hex(preimage)
        invoice = self.fiber2.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "description": "PR-1289 received hold TLC settlement",
                "expiry": "0xe10",
                "final_cltv": "0x28",
                "payment_hash": payment_hash,
                "hash_algorithm": "sha256",
            }
        )
        return preimage, payment_hash, invoice["invoice_address"]

    def test_received_hold_invoice_settles_after_preimage_is_added(self):
        self.open_channel(self.fiber1, self.fiber2, 500 * 100000000, 100 * 100000000)

        preimage, payment_hash, invoice_address = self._new_hold_invoice(1 * 100000000)
        payment = self.fiber1.get_client().send_payment({"invoice": invoice_address})
        self.wait_invoice_state(self.fiber2, payment_hash, "Received", 120, 1)

        self.fiber2.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )

        self.wait_invoice_state(self.fiber2, payment_hash, "Paid", 120, 1)
        self.wait_payment_state(self.fiber1, payment["payment_hash"], "Success", 120)
        invoice = self.fiber2.get_client().get_invoice({"payment_hash": payment_hash})
        payment_detail = self.fiber1.get_client().get_payment(
            {"payment_hash": payment["payment_hash"]}
        )
        assert invoice["status"] == "Paid"
        assert payment_detail["status"] == "Success"

    # TEST-MAP: PSET-04
    def test_received_invoice_settles_after_expiry_while_receiver_offline(self):
        """
        1. A → B 开零费公开 CKB 通道，记录付款前双方无锁定的余额。
        2. A 支付一张 100 CKB 手工发票；确认到期前已 Received，原 TLC 两端足额承诺。
        3. 票面有效时停 B，保持 A 在线；过票面截止后用原目录启动 B 并重连。
        4. 先只读查到原票 Received、同一笔 TLC 仍足额可领，才提交一次正确原像。
        5. 核对原款 Success、原票 Paid、双方恰好转移 100 CKB 且锁定清零，30 秒后复查。
        """
        # 1. A → B 单通道：A 出资 1,000 CKB，B 业务出资为零，承诺延迟 1 epoch。
        sender, receiver = self.fiber1, self.fiber2
        channel_id = self.open_channel(
            sender,
            receiver,
            1000 * CKB,
            0,
            0,
            0,
            other_config={"public": True, "commitment_delay_epoch": "0x10000000001"},
        )
        for node in (sender, receiver):
            node.get_client().try_count, node.get_client().timeout = 1, 10
            self.wait_channel_tlcs_settled(node, channel_id)
        settlement = ChannelSettlement(self.node.getClient(), COMMIT_LOCK_CODE_HASH)
        channel = settlement.snapshot_channel(sender, receiver, channel_id)
        wait_for_result(
            "A 已同步公开直连通道",
            lambda: sender.get_client().graph_channels({})["channels"],
        )

        # 2. 只有测试端持有原像；区分票面截止和两端 RPC 实测的 TLC 到期时刻。
        amount, lifetime_s = 100 * CKB, 180
        preimage = self.generate_random_preimage()
        payment_hash = _sha256_hex(preimage)
        query = {"payment_hash": payment_hash}
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": payment_hash,
                "hash_algorithm": "sha256",
                "expiry": hex(lifetime_s),
                "final_expiry_delta": hex(6 * 3600 * 1000),
            }
        )
        address, data = invoice["invoice_address"], invoice["invoice"]["data"]
        assert data["payment_hash"] == payment_hash
        assert {"expiry_time": hex(lifetime_s)} in data["attrs"]
        issued_at = int(data["timestamp"], 16) / 1000
        invoice_deadline = issued_at + lifetime_s
        sent = sender.get_client().send_payment(
            {
                "invoice": address,
                "max_parts": "0x1",
                "max_fee_amount": "0x0",
                "timeout": hex(3600),
            }
        )
        assert sent["payment_hash"] == payment_hash, sent
        self.wait_invoice_state(receiver, payment_hash, "Received", timeout=120)
        settlement.record_committed_tlcs(channel, payment_hash)
        (original_tlc,) = channel["tlcs"]
        assert channel["sent"] == amount
        settlement.assert_payment_locked(channel, payment_hash)
        # 正式构建、1 epoch 的保护窗口为 160 分钟；另留恢复与结算各 120 秒。
        protection_s = 160 * 60
        assert (
            int(original_tlc["expiry"], 16) / 1000
            > invoice_deadline + 240 + protection_s
        )

        # 3. 真实时间跨过票面截止；停机已完成才开始等，不推进时钟、不另付款。
        receiver.stop()
        stopped_at = time.time()
        assert issued_at <= stopped_at <= issued_at + 120 < invoice_deadline
        time.sleep(invoice_deadline - stopped_at + 1)
        assert time.time() > invoice_deadline
        restart_started = time.monotonic()
        start_fiber(
            receiver, peers=(sender,), log_level=self.fnn_log_level, timeout=120
        )

        # 4. 结算前先读回原票和原 TLC，独立验证重启后的状态。
        restored_invoice = receiver.get_client().get_invoice(query)
        assert restored_invoice["invoice_address"] == address
        assert restored_invoice["status"] == "Received", restored_invoice
        settlement.record_committed_tlcs(channel, payment_hash)
        (restored_tlc,) = channel["tlcs"]
        for field in ("id", "amount", "expiry"):
            assert restored_tlc[field] == original_tlc[field], (field, restored_tlc)
        settlement.assert_payment_locked(channel, payment_hash)
        assert time.monotonic() - restart_started < 120
        assert int(restored_tlc["expiry"], 16) / 1000 > time.time() + protection_s
        receiver.get_client().settle_invoice({**query, "payment_preimage": preimage})

        # 5. 每次都重查原付款与发票、A₀−100/B₀＋100 CKB、两端锁定及未结 TLC。
        def paid_once():
            return settlement.invoice_payment_is_settled(
                channel, address, payment_hash, preimage, "sha256"
            )

        wait_for_result("原款只到账一次且两端锁定归零", paid_once, timeout=120)
        time.sleep(30)
        assert paid_once(), "30 秒后原票、原付款或通道账本发生变化"

    def test_duplicate_payment_to_received_hold_invoice_is_rejected(self):
        self.open_channel(self.fiber1, self.fiber2, 500 * 100000000, 100 * 100000000)

        preimage, payment_hash, invoice_address = self._new_hold_invoice(1 * 100000000)
        first = self.fiber1.get_client().send_payment({"invoice": invoice_address})
        self.wait_invoice_state(self.fiber2, payment_hash, "Received", 120, 1)
        with pytest.raises(Exception) as exc_info:
            duplicate = self.fiber1.get_client().send_payment(
                {"invoice": invoice_address}
            )
        # Step 2: Verify that the expected error message is raised
        expected_error_message = "Payment session already exists"
        assert expected_error_message in exc_info.value.args[0], (
            f"Expected substring '{expected_error_message}' "
            f"not found in actual string '{exc_info.value.args[0]}'"
        )
        assert (
            self.fiber2.get_client().get_invoice({"payment_hash": payment_hash})[
                "status"
            ]
            == "Received"
        )

        self.fiber2.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        self.wait_payment_state(self.fiber1, first["payment_hash"], "Success", 120)
        self.wait_invoice_state(self.fiber2, payment_hash, "Paid", 120, 1)
