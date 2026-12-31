"""v0.10.1 默认约束 V2 通道含在途持单原地升级至 CURRENT_DEV 后兑现（V2UP-19）。"""

from tempfile import TemporaryDirectory
import socket
import time

from framework.helper.channel_upgrade import migrate_stopped_store
from framework.helper.fiber_ops import (
    back_up_stopped_fibers,
    calculate_payment_hash,
    get_channel,
    start_fiber,
    wait_for_result,
)
from framework.test_fiber import FiberConfigPath

from ._helpers import MigrationFiberTest

CKB = 100_000_000
HOLD_FINAL_EXPIRY_DELTA = 43_200_000
EXPIRY_MARGIN_MS = 4 * 3600 * 1000 * 2 // 3 + 60_000


class TestPendingHoldInvoiceMigration(MigrationFiberTest):
    # TEST-MAP: V2UP-19
    def test_auto_migrate_v081_pending_hold_invoice(self):
        """
        1. 两个 v0.10.1 节点建默认约束公开 CKB V2 通道，发起 1 CKB 显式足量 final_expiry_delta 持单并确认两端 Committed。
        2. 核对扣裕量后的到期窗口充足，停机备份后由 CURRENT_DEV 预检并原地自动迁移两节点原目录。
        3. 重连后核对原通道身份、收方 Received、发方 Inflight 与原在途 TLC 金额/方向/hash 保持不变。
        4. 在 CURRENT_DEV 上交付原像兑现原持单，核对唯一一次到账、在途清零与随后双向付款成功。
        """
        # 1. 拓扑：node_a --(1000 CKB, 公开 V2, 默认约束)--> node_b；发起 1 CKB 持单。
        node_a = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        node_b = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        for peer in (node_a, node_b):
            info = peer.get_client().node_info()
            assert any("CHANNEL_V2" in f for f in info["features"]), info

        channel_id = self.open_channel(
            node_a, node_b, 1000 * CKB, 0, other_config={"public": True}
        )
        before_a = get_channel(node_a, channel_id)
        before_b = get_channel(node_b, channel_id)
        expected_a = int(before_a["local_balance"], 16)
        expected_b = int(before_b["local_balance"], 16)
        outpoint = before_a["channel_outpoint"]
        assert outpoint == before_b["channel_outpoint"]

        hold_amount = 1 * CKB
        preimage = self.generate_random_preimage()
        payment_hash = calculate_payment_hash(preimage, "sha256")
        invoice = node_b.get_client().new_invoice(
            {
                "amount": hex(hold_amount),
                "currency": "Fibd",
                "description": "v2up-19 default constraint hold invoice",
                "expiry": hex(3600),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "payment_hash": payment_hash,
                "hash_algorithm": "sha256",
            }
        )
        sent = node_a.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": "0x1",
                "tlc_expiry_limit": hex(172_800_000),
                "timeout": hex(600),
            }
        )
        assert sent["payment_hash"] == payment_hash
        self.wait_invoice_state(node_b, payment_hash, "Received", timeout=120)

        def committed_tlcs():
            rows = (get_channel(node_a, channel_id), get_channel(node_b, channel_id))
            out_tlcs = [
                t
                for t in rows[0]["pending_tlcs"]
                if t["payment_hash"] == payment_hash
                and t["status"] == {"Outbound": "Committed"}
            ]
            in_tlcs = [
                t
                for t in rows[1]["pending_tlcs"]
                if t["payment_hash"] == payment_hash
                and t["status"] == {"Inbound": "Committed"}
            ]
            if len(out_tlcs) == 1 and len(in_tlcs) == 1:
                return rows, out_tlcs[0], in_tlcs[0]
            return None

        rows_before, out_before, in_before = wait_for_result(
            "两端均已 Committed 原持单 TLC", committed_tlcs, timeout=120
        )
        assert int(out_before["amount"], 16) == hold_amount
        assert int(in_before["amount"], 16) == hold_amount
        assert int(rows_before[0]["offered_tlc_balance"], 16) == hold_amount
        assert int(rows_before[1]["received_tlc_balance"], 16) == hold_amount
        payment_before = node_a.get_client().get_payment({"payment_hash": payment_hash})
        assert payment_before["status"] == "Inflight", payment_before
        assert payment_before.get("payment_preimage") is None, payment_before

        # 2. 核对扣裕量后的到期窗口充足，再停机备份并原地迁移到 CURRENT_DEV。
        now_ms = int(time.time() * 1000)
        for tlc in (out_before, in_before):
            remaining_safe_ms = int(tlc["expiry"], 16) - now_ms - EXPIRY_MARGIN_MS
            assert remaining_safe_ms >= 600_000, (tlc, remaining_safe_ms)

        node_a.stop()
        node_b.stop()
        with TemporaryDirectory(prefix="v2up-19-default-backup-") as backup_dir:
            back_up_stopped_fibers((node_a, node_b), backup_dir)
            mig_a = migrate_stopped_store(node_a, FiberConfigPath.CURRENT_DEV)
            mig_b = migrate_stopped_store(node_b, FiberConfigPath.CURRENT_DEV)
        for migration_log in (mig_a, mig_b):
            assert b"20260925120000" in migration_log, migration_log[-3000:]
            assert b"Migration complete" in migration_log, migration_log[-3000:]

        # 3. 重连后核对原通道身份与原持单在途状态完整保留。
        node_a.connect_peer(node_b)
        for peer, other in ((node_a, node_b), (node_b, node_a)):
            self.wait_for_channel_state(
                peer.get_client(),
                other.get_pubkey(),
                "ChannelReady",
                timeout=120,
                channel_id=channel_id,
            )
        rows_after, out_after, in_after = wait_for_result(
            "升级后两端仍保留原 Committed TLC", committed_tlcs, timeout=120
        )
        assert rows_after[0]["channel_outpoint"] == outpoint
        assert rows_after[1]["channel_outpoint"] == outpoint
        assert out_after["id"] == out_before["id"]
        assert in_after["id"] == in_before["id"]
        assert int(out_after["amount"], 16) == hold_amount
        assert int(in_after["amount"], 16) == hold_amount
        assert int(rows_after[0]["offered_tlc_balance"], 16) == hold_amount
        assert int(rows_after[1]["received_tlc_balance"], 16) == hold_amount
        assert (
            node_b.get_client().get_invoice({"payment_hash": payment_hash})["status"]
            == "Received"
        )
        payment_after = node_a.get_client().get_payment({"payment_hash": payment_hash})
        assert payment_after["status"] == "Inflight", payment_after
        assert payment_after.get("payment_preimage") is None, payment_after

        # 4. 在 CURRENT_DEV 上交付原像兑现原持单，核对账本后继续双向付款。
        node_b.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        self.wait_payment_state(node_a, payment_hash, "Success", timeout=120)
        self.wait_invoice_state(node_b, payment_hash, "Paid", timeout=120)
        settled_payment = node_a.get_client().get_payment(
            {"payment_hash": payment_hash}
        )
        assert settled_payment["payment_preimage"] == preimage, settled_payment

        expected_a -= hold_amount
        expected_b += hold_amount
        for peer in (node_a, node_b):
            self.wait_channel_tlcs_settled(peer, channel_id, timeout=120)
        settled_a = get_channel(node_a, channel_id)
        settled_b = get_channel(node_b, channel_id)
        assert int(settled_a["local_balance"], 16) == expected_a
        assert int(settled_b["local_balance"], 16) == expected_b
        assert int(settled_a["offered_tlc_balance"], 16) == 0
        assert int(settled_b["received_tlc_balance"], 16) == 0

        for payer, payee, amount in (
            (node_a, node_b, 2 * CKB),
            (node_b, node_a, 1 * CKB),
        ):
            next_preimage = self.generate_random_preimage()
            next_hash = calculate_payment_hash(next_preimage, "sha256")
            next_inv = payee.get_client().new_invoice(
                {
                    "amount": hex(amount),
                    "currency": "Fibd",
                    "description": "v2up-19 default post-upgrade",
                    "payment_preimage": next_preimage,
                    "hash_algorithm": "sha256",
                }
            )
            next_sent = payer.get_client().send_payment(
                {"invoice": next_inv["invoice_address"], "max_parts": "0x1"}
            )
            assert next_sent["payment_hash"] == next_hash
            self.wait_payment_state(payer, next_hash, "Success", timeout=120)
            self.wait_invoice_state(payee, next_hash, "Paid", timeout=120)
            if payer is node_a:
                expected_a -= amount
                expected_b += amount
            else:
                expected_a += amount
                expected_b -= amount

        for peer in (node_a, node_b):
            self.wait_channel_tlcs_settled(peer, channel_id, timeout=120)
        assert int(get_channel(node_a, channel_id)["local_balance"], 16) == expected_a
        assert int(get_channel(node_b, channel_id)["local_balance"], 16) == expected_b

    @staticmethod
    def _wait_port_bindable(port, timeout=120):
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

    @staticmethod
    def _active_channel(fiber, channel_id):
        channels = fiber.get_client().list_channels({})["channels"]
        matches = [c for c in channels if c["channel_id"] == channel_id]
        assert len(matches) == 1, (channel_id, channels)
        channel = matches[0]
        assert "pending_tlcs" in channel, channel
        assert isinstance(channel["pending_tlcs"], list), channel
        return channel

    @staticmethod
    def _wait_peer_disconnected(observer, target_pubkey, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            peers = observer.get_client().list_peers()["peers"]
            if all(peer["pubkey"] != target_pubkey for peer in peers):
                return
            time.sleep(0.5)
        raise AssertionError(
            f"peer {target_pubkey} still connected on {observer.rpc_port} after {timeout}s"
        )

    def _stop_and_wait_ports(self, fiber):
        p2p_port = int(fiber.fiber_config["fiber_listening_addr"].rsplit("/", 1)[-1])
        rpc_port = int(fiber.rpc_port)
        fiber.stop()
        self._wait_port_bindable(rpc_port, timeout=120)
        self._wait_port_bindable(p2p_port, timeout=120)

    # TEST-MAP: LIST-TLC-04
    def test_v0101_upgrade_omits_persisted_removed_tlcs_and_keeps_active_hold(self):
        """
        1. 两台 v0.10.1 节点建立公开 V2 通道并挂齐 3 笔显式足量有效期持单（C1、C2 拟取消，H_keep 作正对照）。
        2. 连续取消 C1、C2 后，核对 v0.10.1 节点在空闲及离线重启读回后均同时保留 H_keep 与已取消的 RemoveAckConfirmed 残留。
        3. 停机经 migrate_stopped_store 将收款方原地升级至 CURRENT_DEV，在未重连旧对端前核对残留立即消失且原通道与 H_keep 完整保留。
        4. 旧版付款方重连升级后的收款方，取消 H_keep 核对新版空闲列表清空，再完成 1 笔 1 CKB 混跑付款与余额核对。
        """
        # 1. 启动两台 v0.10.1 节点（核对 CHANNEL_V2），建公开通道并挂齐 3 笔 1 CKB 持单。
        node_a = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        node_b = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        old_b_commit = node_b.get_client().node_info()["commit_hash"]
        for peer in (node_a, node_b):
            info = peer.get_client().node_info()
            assert any("CHANNEL_V2" in f for f in info["features"]), info

        channel_id = self.open_channel(
            node_a, node_b, 1000 * CKB, 0, other_config={"public": True}
        )
        before_a = self._active_channel(node_a, channel_id)
        before_b = self._active_channel(node_b, channel_id)
        outpoint = before_a["channel_outpoint"]
        assert outpoint and outpoint == before_b["channel_outpoint"], (
            before_a,
            before_b,
        )
        init_a_local = int(before_a["local_balance"], 16)
        init_a_remote = int(before_a["remote_balance"], 16)
        init_b_local = int(before_b["local_balance"], 16)
        init_b_remote = int(before_b["remote_balance"], 16)

        hold_amount = 1 * CKB
        holds = []
        for label in ("c1", "c2", "h_keep"):
            preimage = self.generate_random_preimage()
            payment_hash = calculate_payment_hash(preimage, "sha256")
            invoice = node_b.get_client().new_invoice(
                {
                    "amount": hex(hold_amount),
                    "currency": "Fibd",
                    "description": f"list-tlc-04 {label}",
                    "expiry": hex(3600),
                    "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            holds.append((payment_hash, invoice["invoice_address"]))

        for payment_hash, invoice_address in holds:
            sent = node_a.get_client().send_payment(
                {
                    "invoice": invoice_address,
                    "max_parts": "0x1",
                    "tlc_expiry_limit": hex(172_800_000),
                    "timeout": hex(600),
                }
            )
            assert sent["payment_hash"] == payment_hash, sent

        for payment_hash, _ in holds:
            self.wait_invoice_state(node_b, payment_hash, "Received", timeout=120)

        expected_hashes = {h for h, _ in holds}

        def all_three_committed():
            ch_a = self._active_channel(node_a, channel_id)
            ch_b = self._active_channel(node_b, channel_id)
            a_ok = (
                len(ch_a["pending_tlcs"]) == 3
                and {t["payment_hash"] for t in ch_a["pending_tlcs"]} == expected_hashes
                and all(
                    t["status"] == {"Outbound": "Committed"}
                    and int(t["amount"], 16) == hold_amount
                    for t in ch_a["pending_tlcs"]
                )
            )
            b_ok = (
                len(ch_b["pending_tlcs"]) == 3
                and {t["payment_hash"] for t in ch_b["pending_tlcs"]} == expected_hashes
                and all(
                    t["status"] == {"Inbound": "Committed"}
                    and int(t["amount"], 16) == hold_amount
                    for t in ch_b["pending_tlcs"]
                )
            )
            return (ch_a, ch_b) if (a_ok and b_ok) else None

        ch_a_held, ch_b_held = wait_for_result(
            "v0.10.1 双端均已 Committed 3 笔持单", all_three_committed, timeout=120
        )
        c1, _ = holds[0]
        c2, _ = holds[1]
        h_keep, _ = holds[2]
        h_keep_tlc_b = next(
            t for t in ch_b_held["pending_tlcs"] if t["payment_hash"] == h_keep
        )
        h_keep_id_b = h_keep_tlc_b["id"]
        now_ms = int(time.time() * 1000)
        assert (
            int(h_keep_tlc_b["expiry"], 16) - now_ms - EXPIRY_MARGIN_MS >= 600_000
        ), h_keep_tlc_b
        assert int(ch_a_held["offered_tlc_balance"], 16) == 3 * hold_amount
        assert int(ch_b_held["received_tlc_balance"], 16) == 3 * hold_amount

        # 2. 连续取消 C1、C2（保留 H_keep），验证 v0.10.1 空闲及离线重启读回均保留 RemoveAckConfirmed 残留。
        node_b.get_client().cancel_invoice({"payment_hash": c1})
        node_b.get_client().cancel_invoice({"payment_hash": c2})
        for cancelled_hash in (c1, c2):
            self.wait_payment_state(node_a, cancelled_hash, "Failed", timeout=120)
            self.wait_invoice_state(node_b, cancelled_hash, "Cancelled", timeout=120)
            failed = node_a.get_client().get_payment({"payment_hash": cancelled_hash})
            assert failed["failed_error"] == "InvoiceCancelled", failed
            assert failed.get("payment_preimage") is None, failed

        def check_v0101_residue(ch_b):
            keep_entries = [
                t
                for t in ch_b["pending_tlcs"]
                if t["payment_hash"] == h_keep
                and t["id"] == h_keep_id_b
                and t["status"] == {"Inbound": "Committed"}
                and int(t["amount"], 16) == hold_amount
            ]
            removed_entries = [
                t
                for t in ch_b["pending_tlcs"]
                if t["payment_hash"] in {c1, c2}
                and t["status"] == {"Inbound": "RemoveAckConfirmed"}
                and int(t["amount"], 16) == hold_amount
            ]
            return (
                len(keep_entries) == 1
                and len(removed_entries) >= 1
                and int(ch_b["received_tlc_balance"], 16) == hold_amount
                and int(ch_b["offered_tlc_balance"], 16) == 0
            )

        wait_for_result(
            "v0.10.1 取消 C1/C2 后同时存在 H_keep 与 RemoveAckConfirmed 残留",
            lambda: check_v0101_residue(self._active_channel(node_b, channel_id)),
            timeout=120,
        )

        node_a.get_client().disconnect_peer({"pubkey": node_b.get_pubkey()})
        self._wait_peer_disconnected(node_a, node_b.get_pubkey(), timeout=60)
        self._wait_peer_disconnected(node_b, node_a.get_pubkey(), timeout=60)
        self._stop_and_wait_ports(node_a)
        self._stop_and_wait_ports(node_b)

        # 用原 v0.10.1 离线重启 node_b（node_a 保持停机），确认残留确已落盘可读回。
        start_fiber(node_b, peers=(), log_level="debug", timeout=120)
        assert node_b.get_client().list_peers()["peers"] == []
        ch_b_reloaded_old = self._active_channel(node_b, channel_id)
        assert ch_b_reloaded_old["channel_outpoint"] == outpoint, ch_b_reloaded_old
        assert check_v0101_residue(ch_b_reloaded_old), ch_b_reloaded_old

        # 3. 停机原地升级 node_b 至 CURRENT_DEV；在 node_a 仍停机未重连前核对残留消失且 H_keep 完整保留。
        self._stop_and_wait_ports(node_b)
        with TemporaryDirectory(prefix="list-tlc-04-backup-") as backup_dir:
            back_up_stopped_fibers((node_b,), backup_dir)
            mig_b = migrate_stopped_store(node_b, FiberConfigPath.CURRENT_DEV)
        assert b"Migration complete" in mig_b, mig_b[-3000:]
        assert node_b.get_client().node_info()["commit_hash"] != old_b_commit
        assert node_b.get_client().list_peers()["peers"] == []

        ch_b_upgraded_offline = self._active_channel(node_b, channel_id)
        assert (
            ch_b_upgraded_offline["channel_outpoint"] == outpoint
        ), ch_b_upgraded_offline
        assert len(ch_b_upgraded_offline["pending_tlcs"]) == 1, ch_b_upgraded_offline[
            "pending_tlcs"
        ]
        kept = ch_b_upgraded_offline["pending_tlcs"][0]
        assert kept["id"] == h_keep_id_b, kept
        assert kept["payment_hash"] == h_keep, kept
        assert kept["status"] == {"Inbound": "Committed"}, kept
        assert int(kept["amount"], 16) == hold_amount, kept
        assert int(ch_b_upgraded_offline["received_tlc_balance"], 16) == hold_amount
        assert int(ch_b_upgraded_offline["offered_tlc_balance"], 16) == 0

        # 4. 启动旧版 node_a 重连升级后的 node_b，取消 H_keep 核对新版清空并完成 1 CKB 混跑付款。
        start_fiber(node_a, peers=(), log_level="debug", timeout=120)
        node_a.connect_peer(node_b)
        self.wait_channel_peer_connect(timeout=120)
        for peer, other in ((node_a, node_b), (node_b, node_a)):
            self.wait_for_channel_state(
                peer.get_client(),
                other.get_pubkey(),
                "ChannelReady",
                timeout=120,
                channel_id=channel_id,
            )

        node_b.get_client().cancel_invoice({"payment_hash": h_keep})
        self.wait_payment_state(node_a, h_keep, "Failed", timeout=120)
        self.wait_invoice_state(node_b, h_keep, "Cancelled", timeout=120)
        failed_keep = node_a.get_client().get_payment({"payment_hash": h_keep})
        assert failed_keep["failed_error"] == "InvoiceCancelled", failed_keep
        assert failed_keep.get("payment_preimage") is None, failed_keep

        def upgraded_b_empty():
            ch = self._active_channel(node_b, channel_id)
            return ch if ch["pending_tlcs"] == [] else None

        ch_b_idle = wait_for_result(
            "升级后的 node_b 在取消 H_keep 后空闲列表清空",
            upgraded_b_empty,
            timeout=120,
        )
        assert ch_b_idle["pending_tlcs"] == [], ch_b_idle["pending_tlcs"]
        assert int(ch_b_idle["offered_tlc_balance"], 16) == 0, ch_b_idle
        assert int(ch_b_idle["received_tlc_balance"], 16) == 0, ch_b_idle
        assert int(ch_b_idle["local_balance"], 16) == init_b_local, ch_b_idle
        assert int(ch_b_idle["remote_balance"], 16) == init_b_remote, ch_b_idle

        self.wait_channel_tlcs_settled(node_a, channel_id, timeout=120)
        ch_a_idle = self._active_channel(node_a, channel_id)
        assert int(ch_a_idle["offered_tlc_balance"], 16) == 0, ch_a_idle
        assert int(ch_a_idle["received_tlc_balance"], 16) == 0, ch_a_idle
        assert int(ch_a_idle["local_balance"], 16) == init_a_local, ch_a_idle
        assert int(ch_a_idle["remote_balance"], 16) == init_a_remote, ch_a_idle

        settle_amount = 1 * CKB
        normal_preimage = self.generate_random_preimage()
        normal_hash = calculate_payment_hash(normal_preimage, "sha256")
        normal_inv = node_b.get_client().new_invoice(
            {
                "amount": hex(settle_amount),
                "currency": "Fibd",
                "description": "list-tlc-04 post-upgrade mixed payment",
                "expiry": hex(3600),
                "payment_preimage": normal_preimage,
                "hash_algorithm": "sha256",
            }
        )
        sent_mixed = node_a.get_client().send_payment(
            {"invoice": normal_inv["invoice_address"], "max_parts": "0x1"}
        )
        assert sent_mixed["payment_hash"] == normal_hash, sent_mixed
        self.wait_payment_state(node_a, normal_hash, "Success", timeout=120)
        self.wait_invoice_state(node_b, normal_hash, "Paid", timeout=120)

        ch_b_final = wait_for_result(
            "混跑付款结清后 node_b 列表为空", upgraded_b_empty, timeout=120
        )
        self.wait_channel_tlcs_settled(node_a, channel_id, timeout=120)
        ch_a_final = self._active_channel(node_a, channel_id)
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
