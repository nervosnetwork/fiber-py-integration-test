import datetime
import os
import re
import socket
import time

import pytest

from framework.basic_fiber import FiberTest
from framework.helper.fiber_ops import calculate_payment_hash, start_fiber

CKB = 100_000_000
HOLD_INVOICE_EXPIRY_SECONDS = 3600
HOLD_FINAL_EXPIRY_DELTA_MS = 43_200_000
HOLD_TLC_EXPIRY_LIMIT_MS = 172_800_000
HOLD_PAYMENT_TIMEOUT_SECONDS = 600


class TestListChannels(FiberTest):
    """
    状态
    -  显示 pending 的channels
    -  显示待 accept 的channel
    -  显示 closed channels 信息
    -  显示 channel 的其他信息
    -  显示 accept dan没成功的channel
    -  显示 下线的channel? 如何判断channels 是否在线
    """

    # FiberTest.debug = True

    def test_peer_id(self):
        """
        only show peer id 's  channels

        Returns:
        """
        account3_private_key = self.generate_account(1000)
        fiber3 = self.start_new_fiber(account3_private_key)
        fiber3.connect_peer(self.fiber1)
        temporary_channel_id = self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(1000 * 100000000),
                "public": True,
                "funding_udt_type_script": self.get_account_udt_script(
                    self.fiber1.account_private
                ),
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), "ChannelReady", 120
        )

        temporary_channel_id = self.fiber1.get_client().open_channel(
            {
                "pubkey": fiber3.get_pubkey(),
                "funding_amount": hex(1000 * 100000000),
                "public": True,
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(), fiber3.get_pubkey(), "ChannelReady", 120
        )
        n12_channels = self.fiber1.get_client().list_channels(
            {"pubkey": self.fiber2.get_pubkey()}
        )

        n21_channels = self.fiber2.get_client().list_channels(
            {"pubkey": self.fiber1.get_pubkey()}
        )
        assert (
            n12_channels["channels"][0]["channel_id"]
            == n21_channels["channels"][0]["channel_id"]
        )

        n13_channels = self.fiber1.get_client().list_channels(
            {"pubkey": fiber3.get_pubkey()}
        )
        n31_channels = fiber3.get_client().list_channels(
            {"pubkey": self.fiber1.get_pubkey()}
        )
        assert (
            n13_channels["channels"][0]["channel_id"]
            == n31_channels["channels"][0]["channel_id"]
        )

    def test_empty(self):
        """
        show all channels
        Returns:
        """
        account3_private_key = self.generate_account(1000)
        fiber3 = self.start_new_fiber(account3_private_key)
        fiber3.connect_peer(self.fiber1)
        temporary_channel_id = self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(1000 * 100000000),
                "public": True,
                "funding_udt_type_script": self.get_account_udt_script(
                    self.fiber1.account_private
                ),
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), "ChannelReady", 120
        )

        temporary_channel_id = self.fiber1.get_client().open_channel(
            {
                "pubkey": fiber3.get_pubkey(),
                "funding_amount": hex(1000 * 100000000),
                "public": True,
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(), fiber3.get_pubkey(), "ChannelReady", 120
        )
        channels = self.fiber1.get_client().list_channels({})
        assert len(channels["channels"]) == 2

    def test_funding_udt_type_script(self):
        """
        funding_udt_type_script

        Returns:
        """
        account3_private_key = self.generate_account(1000)
        fiber3 = self.start_new_fiber(account3_private_key)
        fiber3.connect_peer(self.fiber1)
        temporary_channel_id = self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(1000 * 100000000),
                "public": True,
                "funding_udt_type_script": self.get_account_udt_script(
                    self.fiber1.account_private
                ),
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), "ChannelReady", 120
        )
        channels = self.fiber1.get_client().list_channels({})
        assert channels["channels"][0][
            "funding_udt_type_script"
        ] == self.get_account_udt_script(self.fiber1.account_private)

    @pytest.mark.skip("pass")
    def test_funding_udt_type_script_none(self):
        """
        funding_udt_type_script: none  ==  ckb
        Returns:
        """

    def test_created_at(self):
        """

        Returns:

        """
        account3_private_key = self.generate_account(1000)
        fiber3 = self.start_new_fiber(account3_private_key)
        fiber3.connect_peer(self.fiber1)
        temporary_channel_id = self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(1000 * 100000000),
                "public": True,
                "funding_udt_type_script": self.get_account_udt_script(
                    self.fiber1.account_private
                ),
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), "ChannelReady", 120
        )
        channels = self.fiber1.get_client().list_channels({})
        created_at_hex = int(channels["channels"][0]["created_at"], 16) / 1000

        assert (
            int(int(datetime.datetime.now().timestamp()) / 1000)
            - int(created_at_hex / 1000)
            < 10
        )

    def test_is_public(self):
        """
        Returns:
        """
        temporary_channel_id = self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(1000 * 100000000),
                "public": True,
                "funding_udt_type_script": self.get_account_udt_script(
                    self.fiber1.account_private
                ),
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), "ChannelReady", 120
        )
        channels = self.fiber1.get_client().list_channels({})
        assert channels["channels"][0]["is_public"] == True

    def test_check_channel_result(self):
        """
        Returns:
        """
        begin_time = time.time()
        temporary_channel_id = self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(1000 * 100000000),
                "public": True,
                "funding_udt_type_script": self.get_account_udt_script(
                    self.fiber1.account_private
                ),
            }
        )
        # self.wait_for_channel_state(
        #     self.fiber1.get_client(), self.fiber2.get_pubkey(), "NegotiatingFunding", 120
        # )
        # channels = self.fiber1.get_client().list_channels({"pubkey": self.fiber2.get_pubkey()})
        # assert channels['channels'][0]['channel_outpoint'] is None
        open_tx_hash = self.wait_and_check_tx_pool_fee(1000, False)
        self.wait_for_channel_state(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), "ChannelReady", 120
        )
        channels = self.fiber1.get_client().list_channels(
            {"pubkey": self.fiber2.get_pubkey()}
        )
        # channel_id
        assert channels["channels"][0]["channel_id"] is not None

        # is_public
        assert channels["channels"][0]["is_public"] is True

        # channel_outpoint
        assert channels["channels"][0]["channel_outpoint"] is not None
        print("channel_outpoint:", channels["channels"][0]["channel_outpoint"])
        assert open_tx_hash in channels["channels"][0]["channel_outpoint"]

        # peer_id
        assert channels["channels"][0]["pubkey"] == self.fiber2.get_pubkey()

        # funding_udt_type_script
        assert channels["channels"][0][
            "funding_udt_type_script"
        ] == self.get_account_udt_script(self.fiber1.account_private)

        # state
        assert channels["channels"][0]["state"]["state_name"] == "ChannelReady"

        # local_balance
        assert channels["channels"][0]["local_balance"] == hex(1000 * 100000000)

        # offered_tlc_balance
        assert channels["channels"][0]["offered_tlc_balance"] == hex(0)

        # remote_balance
        assert channels["channels"][0]["remote_balance"] == hex(0)

        # received_tlc_balance
        assert channels["channels"][0]["received_tlc_balance"] == hex(0)

        # created_at
        assert int(channels["channels"][0]["created_at"], 16) / 1000 > begin_time
        assert int(channels["channels"][0]["created_at"], 16) / 1000 < time.time()

        # enabled
        assert channels["channels"][0]["enabled"] is True

        # tlc_expiry_delta
        assert channels["channels"][0]["tlc_expiry_delta"] == hex(14400000)

        # tlc_fee_proportional_millionths
        assert channels["channels"][0]["tlc_fee_proportional_millionths"] == hex(1000)

        # force shutdown latest_commitment_transaction_hash == hash
        self.fiber1.get_client().shutdown_channel(
            {
                "channel_id": channels["channels"][0]["channel_id"],
                "force": True,
            }
        )
        tx_hash = self.wait_and_check_tx_pool_fee(1000, False, 120)
        # assert tx_hash == channels["channels"][0]["latest_commitment_transaction_hash"]
        #
        channel = self.fiber1.get_client().list_channels(
            {
                "pubkey": self.fiber2.get_pubkey(),
            }
        )
        assert len(channel["channels"]) == 0
        channel = self.fiber1.get_client().list_channels(
            {"pubkey": self.fiber2.get_pubkey(), "include_closed": True}
        )
        assert len(channel["channels"]) == 1

    def test_close_channels(self):
        temporary_channel_id = self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(1000 * 100000000),
                "public": True,
                "funding_udt_type_script": self.get_account_udt_script(
                    self.fiber1.account_private
                ),
            }
        )

        self.wait_for_channel_state(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), "ChannelReady", 120
        )
        channels = self.fiber1.get_client().list_channels(
            {"pubkey": self.fiber2.get_pubkey()}
        )
        N1N2_CHANNEL_ID = channels["channels"][0]["channel_id"]
        self.fiber1.get_client().shutdown_channel(
            {
                "channel_id": N1N2_CHANNEL_ID,
                "close_script": self.get_account_script(self.Config.ACCOUNT_PRIVATE_1),
                "fee_rate": "0x3FC",
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), "Closed", 120, True
        )

    def _active_channel(self, fiber, channel_id):
        channels = fiber.get_client().list_channels({})["channels"]
        matches = [c for c in channels if c["channel_id"] == channel_id]
        assert len(matches) == 1, (channel_id, channels)
        channel = matches[0]
        assert "pending_tlcs" in channel, channel
        assert isinstance(channel["pending_tlcs"], list), channel
        return channel

    def _tlc_signature(self, tlc):
        status = tlc["status"]
        assert isinstance(status, dict) and len(status) == 1, tlc
        direction, state = next(iter(status.items()))
        return (tlc["payment_hash"], direction, state, int(tlc["amount"], 16))

    def _wait_pending_tlcs(self, fiber, channel_id, expected_entries, *, timeout=120):
        expected_sorted = sorted(expected_entries)
        deadline = time.monotonic() + timeout
        last_channel = None
        while time.monotonic() < deadline:
            last_channel = self._active_channel(fiber, channel_id)
            actual_sorted = sorted(
                self._tlc_signature(tlc) for tlc in last_channel["pending_tlcs"]
            )
            if actual_sorted == expected_sorted:
                return last_channel
            time.sleep(0.5)
        raise AssertionError(
            f"channel {channel_id} pending_tlcs did not converge within {timeout}s; "
            f"expected={expected_sorted}, actual={last_channel['pending_tlcs'] if last_channel else None}"
        )

    def _assert_valid_h256(self, value, label):
        assert isinstance(value, str) and re.fullmatch(
            r"0x[0-9a-fA-F]{64}", value
        ), f"{label} is not a valid H256: {value!r}"
        return value

    def _wait_pid_exited(self, pid, *, timeout=60):
        assert isinstance(pid, int) and pid > 0, pid
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                reaped_pid, _ = os.waitpid(pid, os.WNOHANG)
                if reaped_pid == pid:
                    return
            except ChildProcessError:
                pass
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            except PermissionError:
                pass
            time.sleep(0.2)
        raise AssertionError(f"process {pid} still alive after {timeout}s")

    def _wait_port_bindable(self, port, timeout=120):
        deadline = time.monotonic() + timeout
        last_err = None
        while time.monotonic() < deadline:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("127.0.0.1", int(port)))
                return
            except OSError as err:
                last_err = err
            finally:
                sock.close()
            time.sleep(0.5)
        raise AssertionError(
            f"port {port} remained unbindable after {timeout}s: {last_err}"
        )

    def _wait_peer_disconnected(self, observer, target_pubkey, *, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            peers = observer.get_client().list_peers()["peers"]
            if all(peer["pubkey"] != target_pubkey for peer in peers):
                return
            time.sleep(0.5)
        raise AssertionError(
            f"peer {target_pubkey} still connected on {observer.rpc_port} after {timeout}s"
        )

    def _restart_fiber_clean(self, fiber, *, initiator=None):
        old_pid = fiber.pid
        p2p_port = int(fiber.fiber_config["fiber_listening_addr"].rsplit("/", 1)[-1])
        rpc_port = int(fiber.rpc_port)
        if initiator is not None:
            initiator.get_client().disconnect_peer({"pubkey": fiber.get_pubkey()})
            self._wait_peer_disconnected(initiator, fiber.get_pubkey())
            self._wait_peer_disconnected(fiber, initiator.get_pubkey())
        fiber.stop()
        self._wait_pid_exited(old_pid, timeout=60)
        self._wait_port_bindable(rpc_port, timeout=120)
        self._wait_port_bindable(p2p_port, timeout=120)
        start_fiber(fiber, peers=(), log_level="debug", timeout=120)

    # TEST-MAP: LIST-TLC-01
    def test_list_channels_omits_removed_hold_tlcs_on_idle_channel(self):
        """
        1. 直连公开通道 A→B 上挂齐 3 笔不同金额持单，双端核对原通道 pending_tlcs 条数、明细与在途总额。
        2. 连续取消前 2 笔持单并保留第 3 笔（不发新付款），有界轮询确认双端已取消条目消失且仅剩第 3 笔原 ID。
        3. 取消最后 1 笔持单使通道彻底空闲（不发新付款），双端核对 pending_tlcs 清空、在途归零且余额恢复。
        4. 保持通道空闲重启收款方 B 并由 A 重连（仍不发新付款），双端复查 pending_tlcs 仍为空且全部余额字段不变。
        5. 在同通道补发 1 笔 1 CKB 普通付款并结清，双端核对余额精确变化且 pending_tlcs 为空。
        """
        # 1. 建立 A→B 公开通道并记录初值余额，挂齐 3 笔不同金额的 hold invoice。
        channel_id = self.open_channel(
            self.fiber1, self.fiber2, 1000 * CKB, 0, other_config={"public": True}
        )
        before_a = self._active_channel(self.fiber1, channel_id)
        before_b = self._active_channel(self.fiber2, channel_id)
        init_a_local = int(before_a["local_balance"], 16)
        init_a_remote = int(before_a["remote_balance"], 16)
        init_b_local = int(before_b["local_balance"], 16)
        init_b_remote = int(before_b["remote_balance"], 16)

        holds = []
        for idx, amount in enumerate((1 * CKB, 2 * CKB, 3 * CKB), start=1):
            preimage = self.generate_random_preimage()
            payment_hash = calculate_payment_hash(preimage, "sha256")
            invoice = self.fiber2.get_client().new_invoice(
                {
                    "amount": hex(amount),
                    "currency": "Fibd",
                    "description": f"list-tlc-01 hold {idx}",
                    "expiry": hex(HOLD_INVOICE_EXPIRY_SECONDS),
                    "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA_MS),
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            holds.append((payment_hash, amount, invoice["invoice_address"]))

        for payment_hash, _, invoice_address in holds:
            sent = self.fiber1.get_client().send_payment(
                {
                    "invoice": invoice_address,
                    "max_parts": "0x1",
                    "tlc_expiry_limit": hex(HOLD_TLC_EXPIRY_LIMIT_MS),
                    "timeout": hex(HOLD_PAYMENT_TIMEOUT_SECONDS),
                }
            )
            assert sent["payment_hash"] == payment_hash, sent

        for payment_hash, _, _ in holds:
            self.wait_invoice_state(self.fiber2, payment_hash, "Received", timeout=120)

        ch_a = self._wait_pending_tlcs(
            self.fiber1,
            channel_id,
            [(h, "Outbound", "Committed", amt) for h, amt, _ in holds],
        )
        ch_b = self._wait_pending_tlcs(
            self.fiber2,
            channel_id,
            [(h, "Inbound", "Committed", amt) for h, amt, _ in holds],
        )
        assert len(ch_a["pending_tlcs"]) == 3, ch_a["pending_tlcs"]
        assert len(ch_b["pending_tlcs"]) == 3, ch_b["pending_tlcs"]
        assert int(ch_a["offered_tlc_balance"], 16) == 6 * CKB, ch_a
        assert int(ch_b["received_tlc_balance"], 16) == 6 * CKB, ch_b

        (h1, _, _), (h2, _, _), (h3, h3_amount, _) = holds
        h3_id_a = next(
            tlc["id"] for tlc in ch_a["pending_tlcs"] if tlc["payment_hash"] == h3
        )
        h3_id_b = next(
            tlc["id"] for tlc in ch_b["pending_tlcs"] if tlc["payment_hash"] == h3
        )

        # 2. 连续取消 H1、H2 并保留 H3（中间不等待，也不发新付款），有界轮询确认双端仅剩 H3 原 ID。
        self.fiber2.get_client().cancel_invoice({"payment_hash": h1})
        self.fiber2.get_client().cancel_invoice({"payment_hash": h2})

        for cancelled_hash in (h1, h2):
            self.wait_payment_state(self.fiber1, cancelled_hash, "Failed", timeout=120)
            self.wait_invoice_state(
                self.fiber2, cancelled_hash, "Cancelled", timeout=120
            )
            payment = self.fiber1.get_client().get_payment(
                {"payment_hash": cancelled_hash}
            )
            assert payment["failed_error"] == "InvoiceCancelled", payment
            assert payment.get("payment_preimage") is None, payment

        ch_a = self._wait_pending_tlcs(
            self.fiber1, channel_id, [(h3, "Outbound", "Committed", h3_amount)]
        )
        ch_b = self._wait_pending_tlcs(
            self.fiber2, channel_id, [(h3, "Inbound", "Committed", h3_amount)]
        )
        assert len(ch_a["pending_tlcs"]) == 1, ch_a["pending_tlcs"]
        assert len(ch_b["pending_tlcs"]) == 1, ch_b["pending_tlcs"]
        assert ch_a["pending_tlcs"][0]["id"] == h3_id_a, ch_a["pending_tlcs"]
        assert ch_b["pending_tlcs"][0]["id"] == h3_id_b, ch_b["pending_tlcs"]
        assert int(ch_a["offered_tlc_balance"], 16) == h3_amount, ch_a
        assert int(ch_b["received_tlc_balance"], 16) == h3_amount, ch_b

        # 3. 取消 H3 使通道彻底空闲，在任何新付款前核对双端 pending_tlcs 为空且余额恢复。
        self.fiber2.get_client().cancel_invoice({"payment_hash": h3})
        self.wait_payment_state(self.fiber1, h3, "Failed", timeout=120)
        self.wait_invoice_state(self.fiber2, h3, "Cancelled", timeout=120)
        payment_h3 = self.fiber1.get_client().get_payment({"payment_hash": h3})
        assert payment_h3["failed_error"] == "InvoiceCancelled", payment_h3
        assert payment_h3.get("payment_preimage") is None, payment_h3

        ch_a = self._wait_pending_tlcs(self.fiber1, channel_id, [])
        ch_b = self._wait_pending_tlcs(self.fiber2, channel_id, [])
        assert ch_a["pending_tlcs"] == [], ch_a["pending_tlcs"]
        assert ch_b["pending_tlcs"] == [], ch_b["pending_tlcs"]
        assert int(ch_a["offered_tlc_balance"], 16) == 0, ch_a
        assert int(ch_a["received_tlc_balance"], 16) == 0, ch_a
        assert int(ch_b["offered_tlc_balance"], 16) == 0, ch_b
        assert int(ch_b["received_tlc_balance"], 16) == 0, ch_b
        assert int(ch_a["local_balance"], 16) == init_a_local, ch_a
        assert int(ch_a["remote_balance"], 16) == init_a_remote, ch_a
        assert int(ch_b["local_balance"], 16) == init_b_local, ch_b
        assert int(ch_b["remote_balance"], 16) == init_b_remote, ch_b

        # 4. 通道保持空闲：先由 A 断连再重启 B，A 重连确认建连后复查双端列表与全部余额字段。
        self._restart_fiber_clean(self.fiber2, initiator=self.fiber1)
        self.fiber1.connect_peer(self.fiber2)
        self.wait_channel_peer_connect(timeout=120)
        self.wait_for_channel_state(
            self.fiber1.get_client(),
            self.fiber2.get_pubkey(),
            "ChannelReady",
            timeout=120,
            channel_id=channel_id,
        )
        self.wait_for_channel_state(
            self.fiber2.get_client(),
            self.fiber1.get_pubkey(),
            "ChannelReady",
            timeout=120,
            channel_id=channel_id,
        )
        ch_a_restarted = self._active_channel(self.fiber1, channel_id)
        ch_b_restarted = self._active_channel(self.fiber2, channel_id)
        assert ch_a_restarted["pending_tlcs"] == [], ch_a_restarted["pending_tlcs"]
        assert ch_b_restarted["pending_tlcs"] == [], ch_b_restarted["pending_tlcs"]
        assert int(ch_a_restarted["offered_tlc_balance"], 16) == 0, ch_a_restarted
        assert int(ch_a_restarted["received_tlc_balance"], 16) == 0, ch_a_restarted
        assert int(ch_b_restarted["offered_tlc_balance"], 16) == 0, ch_b_restarted
        assert int(ch_b_restarted["received_tlc_balance"], 16) == 0, ch_b_restarted
        assert int(ch_a_restarted["local_balance"], 16) == init_a_local, ch_a_restarted
        assert (
            int(ch_a_restarted["remote_balance"], 16) == init_a_remote
        ), ch_a_restarted
        assert int(ch_b_restarted["local_balance"], 16) == init_b_local, ch_b_restarted
        assert (
            int(ch_b_restarted["remote_balance"], 16) == init_b_remote
        ), ch_b_restarted

        # 5. 在同通道补发 1 笔 1 CKB 普通付款并结清，核对余额精确变动与列表为空。
        settle_amount = 1 * CKB
        normal_preimage = self.generate_random_preimage()
        normal_invoice = self.fiber2.get_client().new_invoice(
            {
                "amount": hex(settle_amount),
                "currency": "Fibd",
                "description": "list-tlc-01 post-cancel settlement",
                "expiry": hex(HOLD_INVOICE_EXPIRY_SECONDS),
                "payment_preimage": normal_preimage,
                "hash_algorithm": "sha256",
            }
        )
        normal_hash = normal_invoice["invoice"]["data"]["payment_hash"]
        self.fiber1.get_client().send_payment(
            {"invoice": normal_invoice["invoice_address"]}
        )
        self.wait_payment_state(self.fiber1, normal_hash, "Success", timeout=120)
        self.wait_invoice_state(self.fiber2, normal_hash, "Paid", timeout=120)

        ch_a_final = self._wait_pending_tlcs(self.fiber1, channel_id, [])
        ch_b_final = self._wait_pending_tlcs(self.fiber2, channel_id, [])
        assert ch_a_final["pending_tlcs"] == [], ch_a_final["pending_tlcs"]
        assert ch_b_final["pending_tlcs"] == [], ch_b_final["pending_tlcs"]
        assert ch_a_final["state"]["state_name"] == "ChannelReady", ch_a_final
        assert ch_b_final["state"]["state_name"] == "ChannelReady", ch_b_final
        assert int(ch_a_final["local_balance"], 16) == init_a_local - settle_amount
        assert int(ch_a_final["remote_balance"], 16) == init_a_remote + settle_amount
        assert int(ch_b_final["local_balance"], 16) == init_b_local + settle_amount
        assert int(ch_b_final["remote_balance"], 16) == init_b_remote - settle_amount
        assert int(ch_a_final["offered_tlc_balance"], 16) == 0, ch_a_final
        assert int(ch_a_final["received_tlc_balance"], 16) == 0, ch_a_final
        assert int(ch_b_final["offered_tlc_balance"], 16) == 0, ch_b_final
        assert int(ch_b_final["received_tlc_balance"], 16) == 0, ch_b_final

    # TEST-MAP: LIST-TLC-02
    def test_list_channels_retains_unconfirmed_offline_cancel_until_reconnect(self):
        """
        1. 直连公开通道 A→B 上挂起 1 笔显式足量有效期的 2 CKB 持单，双端核对原通道 Committed TLC 与在途余额。
        2. 停止付款方 A 并确认进程退出与端口释放，核对 B 的 list_peers 不再包含 A。
        3. 在 A 持续离线期间由 B 取消该持单并核对重启 B 前后原通道仍保留原 TLC 与 2 CKB 在途金额。
        4. 重启 A 并由 A 重连 B（不发新付款），核对取消以 InvoiceCancelled 生效且双端 pending_tlcs 清空、余额恢复。
        """
        # 1. 建立 A→B 公开通道并记录初值余额，挂起 1 笔 2 CKB 持单并记录双端原 TLC。
        channel_id = self.open_channel(
            self.fiber1, self.fiber2, 1000 * CKB, 0, other_config={"public": True}
        )
        before_a = self._active_channel(self.fiber1, channel_id)
        before_b = self._active_channel(self.fiber2, channel_id)
        init_a_local = int(before_a["local_balance"], 16)
        init_a_remote = int(before_a["remote_balance"], 16)
        init_b_local = int(before_b["local_balance"], 16)
        init_b_remote = int(before_b["remote_balance"], 16)

        hold_amount = 2 * CKB
        preimage = self.generate_random_preimage()
        payment_hash = calculate_payment_hash(preimage, "sha256")
        invoice = self.fiber2.get_client().new_invoice(
            {
                "amount": hex(hold_amount),
                "currency": "Fibd",
                "description": "list-tlc-02 offline cancel hold",
                "expiry": hex(HOLD_INVOICE_EXPIRY_SECONDS),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA_MS),
                "payment_hash": payment_hash,
                "hash_algorithm": "sha256",
            }
        )
        sent = self.fiber1.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": "0x1",
                "tlc_expiry_limit": hex(HOLD_TLC_EXPIRY_LIMIT_MS),
                "timeout": hex(HOLD_PAYMENT_TIMEOUT_SECONDS),
            }
        )
        assert sent["payment_hash"] == payment_hash, sent
        self.wait_invoice_state(self.fiber2, payment_hash, "Received", timeout=120)

        ch_a = self._wait_pending_tlcs(
            self.fiber1,
            channel_id,
            [(payment_hash, "Outbound", "Committed", hold_amount)],
        )
        ch_b = self._wait_pending_tlcs(
            self.fiber2,
            channel_id,
            [(payment_hash, "Inbound", "Committed", hold_amount)],
        )
        assert len(ch_a["pending_tlcs"]) == 1, ch_a["pending_tlcs"]
        assert len(ch_b["pending_tlcs"]) == 1, ch_b["pending_tlcs"]
        tlc_id_b = ch_b["pending_tlcs"][0]["id"]
        assert int(ch_a["offered_tlc_balance"], 16) == hold_amount, ch_a
        assert int(ch_b["received_tlc_balance"], 16) == hold_amount, ch_b

        # 2. 停止付款方 A 并确认原进程退出、端口释放及 B 的 list_peers 移除 A。
        a_pubkey = self.fiber1.get_pubkey()
        a_pid = self.fiber1.pid
        a_p2p_port = int(
            self.fiber1.fiber_config["fiber_listening_addr"].rsplit("/", 1)[-1]
        )
        a_rpc_port = int(self.fiber1.rpc_port)
        self.fiber1.stop()
        self._wait_pid_exited(a_pid, timeout=60)
        self._wait_port_bindable(a_rpc_port, timeout=120)
        self._wait_port_bindable(a_p2p_port, timeout=120)
        self._wait_peer_disconnected(self.fiber2, a_pubkey, timeout=60)

        # 3. A 离线期间 B 取消持单，核对重启 B 前后原 TLC（非 RemoveAckConfirmed）与在途金额仍保留。
        self.fiber2.get_client().cancel_invoice({"payment_hash": payment_hash})
        self.wait_invoice_state(self.fiber2, payment_hash, "Cancelled", timeout=120)

        def assert_b_retains_unconfirmed_tlc():
            ch_b_offline = self._active_channel(self.fiber2, channel_id)
            pending = ch_b_offline["pending_tlcs"]
            assert len(pending) == 1, pending
            tlc = pending[0]
            sig_hash, direction, state, amount = self._tlc_signature(tlc)
            assert tlc["id"] == tlc_id_b, tlc
            assert sig_hash == payment_hash, tlc
            assert direction == "Inbound", tlc
            assert state != "RemoveAckConfirmed", tlc
            assert amount == hold_amount, tlc
            assert (
                int(ch_b_offline["received_tlc_balance"], 16) == hold_amount
            ), ch_b_offline
            assert int(ch_b_offline["offered_tlc_balance"], 16) == 0, ch_b_offline

        assert_b_retains_unconfirmed_tlc()

        self._restart_fiber_clean(self.fiber2)
        self._wait_peer_disconnected(self.fiber2, a_pubkey, timeout=30)
        assert (
            self.fiber2.get_client().get_invoice({"payment_hash": payment_hash})[
                "status"
            ]
            == "Cancelled"
        )
        assert_b_retains_unconfirmed_tlc()

        # 4. 重启 A 并由 A 重连 B（不发新付款），等待离线取消握手完成并核对双端列表清空与余额恢复。
        start_fiber(self.fiber1, peers=(), log_level="debug", timeout=120)
        self.fiber1.connect_peer(self.fiber2)
        self.wait_channel_peer_connect(timeout=120)
        self.wait_payment_state(self.fiber1, payment_hash, "Failed", timeout=120)
        failed_payment = self.fiber1.get_client().get_payment(
            {"payment_hash": payment_hash}
        )
        assert failed_payment["failed_error"] == "InvoiceCancelled", failed_payment
        assert failed_payment.get("payment_preimage") is None, failed_payment

        self.wait_for_channel_state(
            self.fiber1.get_client(),
            self.fiber2.get_pubkey(),
            "ChannelReady",
            timeout=120,
            channel_id=channel_id,
        )
        self.wait_for_channel_state(
            self.fiber2.get_client(),
            self.fiber1.get_pubkey(),
            "ChannelReady",
            timeout=120,
            channel_id=channel_id,
        )

        ch_a_after = self._wait_pending_tlcs(self.fiber1, channel_id, [])
        ch_b_after = self._wait_pending_tlcs(self.fiber2, channel_id, [])
        assert ch_a_after["pending_tlcs"] == [], ch_a_after["pending_tlcs"]
        assert ch_b_after["pending_tlcs"] == [], ch_b_after["pending_tlcs"]
        assert int(ch_a_after["offered_tlc_balance"], 16) == 0, ch_a_after
        assert int(ch_a_after["received_tlc_balance"], 16) == 0, ch_a_after
        assert int(ch_b_after["offered_tlc_balance"], 16) == 0, ch_b_after
        assert int(ch_b_after["received_tlc_balance"], 16) == 0, ch_b_after
        assert int(ch_a_after["local_balance"], 16) == init_a_local, ch_a_after
        assert int(ch_a_after["remote_balance"], 16) == init_a_remote, ch_a_after
        assert int(ch_b_after["local_balance"], 16) == init_b_local, ch_b_after
        assert int(ch_b_after["remote_balance"], 16) == init_b_remote, ch_b_after

    # TEST-MAP: LIST-TLC-03
    def test_list_channels_omits_removed_tlcs_on_multihop_cancel_and_unknown_hash_failure(
        self,
    ):
        """
        1. 搭建三节点双跳公开通道 A→B→C 并挂齐 2 笔 1 CKB 转发持单，核对全部 4 个视角的 Committed TLC、路由费金额与原 ID。
        2. 仅取消第 1 笔持单（保留第 2 笔、不发新付款），有界轮询确认 4 个视角均精确只剩第 2 笔原 ID。
        3. 再取消第 2 笔持单（不发新付款），有界轮询确认 4 个视角 pending_tlcs 全空、在途归零且余额回到初值。
        4. 经同路由发送 1 笔未知哈希普通付款（keysend=False），验证 B-C 承诺哈希推进且空闲 4 视角仍全空。
        5. 补发 1 笔 1 CKB 正常多跳付款并结清，核对上下游余额按 B 费率精确守恒且 4 视角列表为空。
        """
        # 1. 建立 A→B→C 公开拓扑，同步路由图并挂齐 2 笔 1 CKB 转发持单。
        fiber3 = self.start_new_fiber(self.generate_account(10000))
        channel_ab = self.open_channel(
            self.fiber1, self.fiber2, 1000 * CKB, 0, other_config={"public": True}
        )
        channel_bc = self.open_channel(
            self.fiber2, fiber3, 1000 * CKB, 0, other_config={"public": True}
        )

        init_views = {
            "a_ab": self._active_channel(self.fiber1, channel_ab),
            "b_ab": self._active_channel(self.fiber2, channel_ab),
            "b_bc": self._active_channel(self.fiber2, channel_bc),
            "c_bc": self._active_channel(fiber3, channel_bc),
        }
        init_bal = {
            key: (int(ch["local_balance"], 16), int(ch["remote_balance"], 16))
            for key, ch in init_views.items()
        }
        outpoint_ab = init_views["a_ab"]["channel_outpoint"]
        outpoint_bc = init_views["b_bc"]["channel_outpoint"]
        assert outpoint_ab and outpoint_bc, init_views

        a_pubkey = self.fiber1.get_pubkey()
        b_pubkey = self.fiber2.get_pubkey()
        c_pubkey = fiber3.get_pubkey()
        hop_amount = 1 * CKB
        b_fee_rate = int(init_views["b_bc"]["tlc_fee_proportional_millionths"], 16)
        expected_fee = (hop_amount * b_fee_rate + 999_999) // 1_000_000
        upstream_amount = hop_amount + expected_fee

        def build_multihop_router(amount):
            built = self.fiber1.get_client().build_router(
                {
                    "amount": hex(amount),
                    "hops_info": [
                        {
                            "pubkey": b_pubkey,
                            "channel_outpoint": outpoint_ab,
                        },
                        {
                            "pubkey": c_pubkey,
                            "channel_outpoint": outpoint_bc,
                        },
                    ],
                }
            )
            router_hops = built["router_hops"]
            assert len(router_hops) == 2, router_hops
            assert int(router_hops[0]["amount_received"], 16) == amount + (
                (amount * b_fee_rate + 999_999) // 1_000_000
            ), router_hops
            assert int(router_hops[1]["amount_received"], 16) == amount, router_hops
            return router_hops

        def directional_update(graph_ch, from_pubkey, to_pubkey):
            if graph_ch["node1"] == from_pubkey and graph_ch["node2"] == to_pubkey:
                return graph_ch.get("update_info_of_node1")
            if graph_ch["node2"] == from_pubkey and graph_ch["node1"] == to_pubkey:
                return graph_ch.get("update_info_of_node2")
            return None

        def wait_multihop_route_ready(timeout=120):
            deadline = time.monotonic() + timeout
            last_diag = None
            while time.monotonic() < deadline:
                graph_channels = self.fiber1.get_client().graph_channels({})["channels"]
                by_outpoint = {ch["channel_outpoint"]: ch for ch in graph_channels}
                ab_ch = by_outpoint.get(outpoint_ab)
                bc_ch = by_outpoint.get(outpoint_bc)
                ab_upd = (
                    directional_update(ab_ch, a_pubkey, b_pubkey)
                    if ab_ch is not None
                    else None
                )
                bc_upd = (
                    directional_update(bc_ch, b_pubkey, c_pubkey)
                    if bc_ch is not None
                    else None
                )
                ab_ready = ab_upd is not None and ab_upd.get("enabled") is True
                bc_ready = (
                    bc_upd is not None
                    and bc_upd.get("enabled") is True
                    and int(bc_upd["fee_rate"], 16) == b_fee_rate
                )
                if ab_ready and bc_ready:
                    try:
                        build_multihop_router(hop_amount)
                        return
                    except AssertionError:
                        raise
                    except Exception as err:
                        err_lower = str(err).lower()
                        if (
                            "no path found" not in err_lower
                            and "node not found in graph" not in err_lower
                        ):
                            raise
                        last_diag = f"build_router not ready yet: {err}"
                else:
                    last_diag = f"ab_upd={ab_upd}, bc_upd={bc_upd}, expected_b_fee_rate={b_fee_rate}"
                time.sleep(0.5)
            raise AssertionError(
                f"multihop route A->B->C not ready within {timeout}s: {last_diag}"
            )

        wait_multihop_route_ready(timeout=120)

        holds = []
        for idx in (1, 2):
            preimage = self.generate_random_preimage()
            payment_hash = calculate_payment_hash(preimage, "sha256")
            invoice = fiber3.get_client().new_invoice(
                {
                    "amount": hex(hop_amount),
                    "currency": "Fibd",
                    "description": f"list-tlc-03 multihop hold {idx}",
                    "expiry": hex(HOLD_INVOICE_EXPIRY_SECONDS),
                    "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA_MS),
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            holds.append((payment_hash, invoice["invoice_address"]))

        for payment_hash, invoice_address in holds:
            sent = self.fiber1.get_client().send_payment_with_router(
                {
                    "router": build_multihop_router(hop_amount),
                    "invoice": invoice_address,
                }
            )
            assert sent["payment_hash"] == payment_hash, sent

        for payment_hash, _ in holds:
            self.wait_invoice_state(fiber3, payment_hash, "Received", timeout=120)

        m1, _ = holds[0]
        m2, _ = holds[1]
        views_held = {
            "a_ab": self._wait_pending_tlcs(
                self.fiber1,
                channel_ab,
                [
                    (m1, "Outbound", "Committed", upstream_amount),
                    (m2, "Outbound", "Committed", upstream_amount),
                ],
            ),
            "b_ab": self._wait_pending_tlcs(
                self.fiber2,
                channel_ab,
                [
                    (m1, "Inbound", "Committed", upstream_amount),
                    (m2, "Inbound", "Committed", upstream_amount),
                ],
            ),
            "b_bc": self._wait_pending_tlcs(
                self.fiber2,
                channel_bc,
                [
                    (m1, "Outbound", "Committed", hop_amount),
                    (m2, "Outbound", "Committed", hop_amount),
                ],
            ),
            "c_bc": self._wait_pending_tlcs(
                fiber3,
                channel_bc,
                [
                    (m1, "Inbound", "Committed", hop_amount),
                    (m2, "Inbound", "Committed", hop_amount),
                ],
            ),
        }
        for key, ch in views_held.items():
            assert len(ch["pending_tlcs"]) == 2, (key, ch["pending_tlcs"])
        assert int(views_held["a_ab"]["offered_tlc_balance"], 16) == 2 * upstream_amount
        assert (
            int(views_held["b_ab"]["received_tlc_balance"], 16) == 2 * upstream_amount
        )
        assert int(views_held["b_bc"]["offered_tlc_balance"], 16) == 2 * hop_amount
        assert int(views_held["c_bc"]["received_tlc_balance"], 16) == 2 * hop_amount

        m2_ids = {
            key: next(
                tlc["id"] for tlc in ch["pending_tlcs"] if tlc["payment_hash"] == m2
            )
            for key, ch in views_held.items()
        }

        # 2. 仅取消 M1（保留 M2，不发新付款），核对 4 视角均精确只剩 M2 原 ID。
        fiber3.get_client().cancel_invoice({"payment_hash": m1})
        self.wait_payment_state(self.fiber1, m1, "Failed", timeout=120)
        self.wait_invoice_state(fiber3, m1, "Cancelled", timeout=120)
        payment_m1 = self.fiber1.get_client().get_payment({"payment_hash": m1})
        assert payment_m1["failed_error"] == "InvoiceCancelled", payment_m1
        assert payment_m1.get("payment_preimage") is None, payment_m1

        views_partial = {
            "a_ab": self._wait_pending_tlcs(
                self.fiber1,
                channel_ab,
                [(m2, "Outbound", "Committed", upstream_amount)],
            ),
            "b_ab": self._wait_pending_tlcs(
                self.fiber2, channel_ab, [(m2, "Inbound", "Committed", upstream_amount)]
            ),
            "b_bc": self._wait_pending_tlcs(
                self.fiber2, channel_bc, [(m2, "Outbound", "Committed", hop_amount)]
            ),
            "c_bc": self._wait_pending_tlcs(
                fiber3, channel_bc, [(m2, "Inbound", "Committed", hop_amount)]
            ),
        }
        for key, ch in views_partial.items():
            assert len(ch["pending_tlcs"]) == 1, (key, ch["pending_tlcs"])
            assert ch["pending_tlcs"][0]["id"] == m2_ids[key], (key, ch["pending_tlcs"])
        assert int(views_partial["a_ab"]["offered_tlc_balance"], 16) == upstream_amount
        assert int(views_partial["b_ab"]["received_tlc_balance"], 16) == upstream_amount
        assert int(views_partial["b_bc"]["offered_tlc_balance"], 16) == hop_amount
        assert int(views_partial["c_bc"]["received_tlc_balance"], 16) == hop_amount

        # 3. 取消 M2（不发新付款），核对 4 视角 pending_tlcs 全空、在途归零且余额回到初值。
        fiber3.get_client().cancel_invoice({"payment_hash": m2})
        self.wait_payment_state(self.fiber1, m2, "Failed", timeout=120)
        self.wait_invoice_state(fiber3, m2, "Cancelled", timeout=120)
        payment_m2 = self.fiber1.get_client().get_payment({"payment_hash": m2})
        assert payment_m2["failed_error"] == "InvoiceCancelled", payment_m2
        assert payment_m2.get("payment_preimage") is None, payment_m2

        def assert_all_four_views_idle_with_balances(expected_bal):
            views = {
                "a_ab": self._wait_pending_tlcs(self.fiber1, channel_ab, []),
                "b_ab": self._wait_pending_tlcs(self.fiber2, channel_ab, []),
                "b_bc": self._wait_pending_tlcs(self.fiber2, channel_bc, []),
                "c_bc": self._wait_pending_tlcs(fiber3, channel_bc, []),
            }
            for key, ch in views.items():
                assert ch["pending_tlcs"] == [], (key, ch["pending_tlcs"])
                assert ch["state"]["state_name"] == "ChannelReady", (key, ch)
                assert int(ch["offered_tlc_balance"], 16) == 0, (key, ch)
                assert int(ch["received_tlc_balance"], 16) == 0, (key, ch)
                exp_local, exp_remote = expected_bal[key]
                assert int(ch["local_balance"], 16) == exp_local, (key, ch)
                assert int(ch["remote_balance"], 16) == exp_remote, (key, ch)
            return views

        views_after_cancel = assert_all_four_views_idle_with_balances(init_bal)
        bc_commit_b_before = self._assert_valid_h256(
            views_after_cancel["b_bc"]["latest_commitment_transaction_hash"],
            "b_bc latest_commitment_transaction_hash before unknown-hash payment",
        )
        bc_commit_c_before = self._assert_valid_h256(
            views_after_cancel["c_bc"]["latest_commitment_transaction_hash"],
            "c_bc latest_commitment_transaction_hash before unknown-hash payment",
        )

        # 4. 经同路由发送未知哈希普通付款（keysend=False），验证 B-C 承诺哈希推进且 4 视角仍全空。
        unknown_hash = self.generate_random_preimage()
        with pytest.raises(Exception, match="invoice not found"):
            fiber3.get_client().get_invoice({"payment_hash": unknown_hash})

        unknown_sent = self.fiber1.get_client().send_payment_with_router(
            {
                "router": build_multihop_router(hop_amount),
                "payment_hash": unknown_hash,
                "keysend": False,
            }
        )
        assert unknown_sent["payment_hash"] == unknown_hash, unknown_sent
        self.wait_payment_state(self.fiber1, unknown_hash, "Failed", timeout=120)
        unknown_failed = self.fiber1.get_client().get_payment(
            {"payment_hash": unknown_hash}
        )
        assert (
            unknown_failed["failed_error"] == "IncorrectOrUnknownPaymentDetails"
        ), unknown_failed
        assert unknown_failed.get("payment_preimage") is None, unknown_failed

        views_after_unknown = assert_all_four_views_idle_with_balances(init_bal)
        bc_commit_b_after = self._assert_valid_h256(
            views_after_unknown["b_bc"]["latest_commitment_transaction_hash"],
            "b_bc latest_commitment_transaction_hash after unknown-hash payment",
        )
        bc_commit_c_after = self._assert_valid_h256(
            views_after_unknown["c_bc"]["latest_commitment_transaction_hash"],
            "c_bc latest_commitment_transaction_hash after unknown-hash payment",
        )
        assert (
            bc_commit_b_after != bc_commit_b_before
        ), "B-C commitment hash on B did not advance after unknown-hash payment"
        assert (
            bc_commit_c_after != bc_commit_c_before
        ), "B-C commitment hash on C did not advance after unknown-hash payment"

        # 5. 补发 1 笔 1 CKB 正常多跳付款并结清，核对上下游余额按 B 费率精确守恒且 4 视角为空。
        normal_preimage = self.generate_random_preimage()
        normal_invoice = fiber3.get_client().new_invoice(
            {
                "amount": hex(hop_amount),
                "currency": "Fibd",
                "description": "list-tlc-03 post-cancel normal multihop",
                "expiry": hex(HOLD_INVOICE_EXPIRY_SECONDS),
                "payment_preimage": normal_preimage,
                "hash_algorithm": "sha256",
            }
        )
        normal_hash = normal_invoice["invoice"]["data"]["payment_hash"]
        self.fiber1.get_client().send_payment_with_router(
            {
                "router": build_multihop_router(hop_amount),
                "invoice": normal_invoice["invoice_address"],
            }
        )
        self.wait_payment_state(self.fiber1, normal_hash, "Success", timeout=120)
        self.wait_invoice_state(fiber3, normal_hash, "Paid", timeout=120)

        expected_final_bal = {
            "a_ab": (
                init_bal["a_ab"][0] - upstream_amount,
                init_bal["a_ab"][1] + upstream_amount,
            ),
            "b_ab": (
                init_bal["b_ab"][0] + upstream_amount,
                init_bal["b_ab"][1] - upstream_amount,
            ),
            "b_bc": (
                init_bal["b_bc"][0] - hop_amount,
                init_bal["b_bc"][1] + hop_amount,
            ),
            "c_bc": (
                init_bal["c_bc"][0] + hop_amount,
                init_bal["c_bc"][1] - hop_amount,
            ),
        }
        assert_all_four_views_idle_with_balances(expected_final_bal)
