"""MPP 实时分片耗尽重拆分与非可重试失败终态阻断恢复的黑盒回归用例。

覆盖 nervosnetwork/fiber#1927（follow-up to nervosnetwork/fiber#1900，对应 nervosnetwork/acceptance-internal#1929）：
- MPPH-01：实时 MPP 分片经 4 条无出向余额中继通道耗尽单分片重试上限后，自动重拆分至两条在线小额通道并双端守恒结算。
- MPPH-02：双片持单隔离一片后取消发票，重启发款方并上线备选通道不复活补发，恢复隔离中继后干净收敛为 Failed 且资金守恒。
- MPPH-03：实时分片耗尽且仅存离线公开通道时立即落盘放弃决策、不误选离线通道，重启重连离线通道不复活，取消后干净收敛为 Failed。
"""

import socket
import time

from framework.basic_fiber import FiberTest, XUDT_TX_HASH
from framework.fiber_rpc import FiberRPCClient, FiberRPCTransportError
from framework.helper.fiber_ops import (
    calculate_payment_hash,
    clear_bootnodes,
    get_channel,
    wait_for_result,
)
from framework.helper.udt_contract import UdtContract
from framework.test_fiber import Fiber

CKB = 100_000_000
NON_RESURRECTION_OBSERVE_SECONDS = 15


class TestMppResplitAndTerminalRecovery(FiberTest):
    """MPP 实时分片耗尽重拆分与非可重试失败阻断恢复的真实节点黑盒回归。"""

    tmp_path_name = "tmp-mpp-resplit-terminal"
    ckb_rpc_port = 28514
    ckb_p2p_port = 28525
    fiber1_rpc_port = 28628
    fiber1_p2p_port = 28627
    fiber2_rpc_port = 28629
    fiber2_p2p_port = 28630
    extra_fiber_rpc_port = 28651
    extra_fiber_p2p_port = 28802
    fnn_log_level = "info"

    _next_port_offset = 0

    def setup_method(self, method):
        self.did_pass = None
        self.beginNum = hex(self.node.getClient().get_tip_block_number())
        self.fibers = []
        self.new_fibers = []
        self.udtContract = UdtContract(XUDT_TX_HASH, 0)
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()
        self._base_udt_config = {
            "ckb_rpc_url": self.node.rpcUrl,
            "ckb_udt_whitelist": True,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                deploy_hash, deploy_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": deploy_hash,
            "xudt_cell_deps_index": deploy_index,
        }
        self.node.getClient().clear_tx_pool()
        for _ in range(5):
            self.Miner.miner_with_version(self.node, "0x0")
        self.node.start_miner()
        self.logger.info("Setting up %s", method.__name__)

    def teardown_method(self, method):
        try:
            super().teardown_method(method)
        finally:
            self.node.stop_miner()

    @staticmethod
    def _poll_client(fiber: Fiber, timeout: float = 10.0) -> FiberRPCClient:
        return FiberRPCClient(
            f"http://127.0.0.1:{fiber.rpc_port}",
            try_count=1,
            timeout=timeout,
        )

    @staticmethod
    def _p2p_port(fiber: Fiber) -> int:
        return int(fiber.fiber_config["fiber_listening_addr"].rsplit("/", 1)[-1])

    @staticmethod
    def _wait_local_port_bindable(port: int, timeout: float = 120.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("127.0.0.1", int(port)))
                return
            except OSError:
                time.sleep(0.5)
            finally:
                sock.close()
        raise TimeoutError(f"Port 127.0.0.1:{port} remained unbindable for {timeout}s")

    def _start_role_node(
        self, role: str, ckb_balance: int = 20000, timeout: int = 90
    ) -> Fiber:
        idx = type(self)._next_port_offset
        type(self)._next_port_offset += 1
        rpc_port = str(self.extra_fiber_rpc_port + idx)
        p2p_port = str(self.extra_fiber_p2p_port + idx)
        private_key = self.generate_account(ckb_balance)
        fiber = Fiber.init_by_port(
            self.fiber_version,
            private_key,
            f"fiber/{role}_{idx}",
            rpc_port,
            p2p_port,
        )
        self.fibers.append(fiber)
        fiber.prepare(update_config=dict(self._base_udt_config))
        fiber.start(fnn_log_level=self.fnn_log_level, timeout=timeout)
        self._wait_rpc_ready(fiber, timeout=timeout)
        fiber.get_client().try_count = 20
        fiber.get_client().timeout = 10
        return fiber

    def _wait_rpc_ready(self, fiber: Fiber, timeout: float = 90.0):
        client = self._poll_client(fiber, timeout=10.0)

        def read():
            try:
                return client.node_info()
            except FiberRPCTransportError:
                return None

        return wait_for_result(f"节点 {fiber.tmp_path} RPC 就绪", read, timeout=timeout)

    def _stop_node(self, fiber: Fiber):
        fiber.stop()
        self._wait_local_port_bindable(self._p2p_port(fiber), timeout=120.0)

    def _start_stopped_node(
        self, fiber: Fiber, *, dial_peers: tuple[Fiber, ...] = (), timeout: int = 90
    ):
        clear_bootnodes(f"{fiber.tmp_path}/config.yml")
        self._wait_local_port_bindable(self._p2p_port(fiber), timeout=120.0)
        fiber.start(fnn_log_level=self.fnn_log_level, timeout=timeout)
        self._wait_rpc_ready(fiber, timeout=timeout)
        for peer in dial_peers:
            fiber.connect_peer(peer)

    def _wait_peer_connected(self, left: Fiber, right: Fiber, timeout: float = 60.0):
        left_client = self._poll_client(left)
        right_client = self._poll_client(right)
        left_pubkey = left.get_pubkey()
        right_pubkey = right.get_pubkey()

        def read():
            left_peers = {p["pubkey"] for p in left_client.list_peers()["peers"]}
            right_peers = {p["pubkey"] for p in right_client.list_peers()["peers"]}
            return right_pubkey in left_peers and left_pubkey in right_peers

        wait_for_result("双端对等节点连接就绪", read, timeout=timeout)

    def _wait_peer_disconnected(
        self, observers: tuple[Fiber, ...], target_pubkey: str, timeout: float = 60.0
    ):
        clients = [self._poll_client(node) for node in observers]

        def read():
            return all(
                target_pubkey not in {p["pubkey"] for p in c.list_peers()["peers"]}
                for c in clients
            )

        wait_for_result("对端断连确认", read, timeout=timeout)

    def _wait_channel_ready_both_ends(
        self, left: Fiber, right: Fiber, channel_id: str, timeout: float = 120.0
    ):
        left_client = self._poll_client(left)
        right_client = self._poll_client(right)

        def read():
            left_ch = next(
                (
                    c
                    for c in left_client.list_channels({"include_closed": True})[
                        "channels"
                    ]
                    if c["channel_id"] == channel_id
                ),
                None,
            )
            right_ch = next(
                (
                    c
                    for c in right_client.list_channels({"include_closed": True})[
                        "channels"
                    ]
                    if c["channel_id"] == channel_id
                ),
                None,
            )
            if not left_ch or not right_ch:
                return None
            if (
                left_ch["state"]["state_name"] == "ChannelReady"
                and right_ch["state"]["state_name"] == "ChannelReady"
            ):
                return left_ch, right_ch
            return None

        return wait_for_result(
            f"通道 {channel_id} 双端 ChannelReady", read, timeout=timeout
        )

    def _open_channel_checked(
        self,
        left: Fiber,
        right: Fiber,
        left_balance: int,
        right_balance: int = 0,
        left_fee: int = 0,
        right_fee: int = 0,
    ) -> str:
        left.connect_peer(right)
        self._wait_peer_connected(left, right, timeout=60.0)
        return self.open_channel(
            left, right, left_balance, right_balance, left_fee, right_fee
        )

    def _wait_route_ready(
        self,
        sender: Fiber,
        hops: list[tuple[Fiber, str | None]],
        amount: int = CKB,
        timeout: float = 120.0,
    ):
        client = self._poll_client(sender)
        hops_info = []
        for hop_node, outpoint in hops:
            entry = {"pubkey": hop_node.get_pubkey()}
            if outpoint is not None:
                entry["channel_outpoint"] = outpoint
            hops_info.append(entry)
        last_error: list[str] = []

        def read():
            try:
                res = client.build_router(
                    {"amount": hex(amount), "hops_info": hops_info}
                )
                return res if res and res.get("router_hops") else None
            except Exception as exc:
                last_error[:] = [str(exc)]
                return None

        try:
            return wait_for_result("路由路径 build_router 可达", read, timeout=timeout)
        except AssertionError as exc:
            detail = last_error[0] if last_error else "unknown"
            raise AssertionError(
                f"{exc}; hops_info={hops_info}; last_error={detail}"
            ) from exc

    def _wait_route_unavailable(
        self,
        sender: Fiber,
        hop_pubkeys: list[str],
        amount: int = CKB,
        timeout: float = 60.0,
    ):
        client = self._poll_client(sender)
        hops_info = [{"pubkey": pubkey} for pubkey in hop_pubkeys]

        def read():
            try:
                client.build_router({"amount": hex(amount), "hops_info": hops_info})
                return False
            except Exception:
                return True

        wait_for_result("下线路径 build_router 不可达", read, timeout=timeout)

    def _wait_invoice_status(
        self, receiver: Fiber, payment_hash: str, expected: str, timeout: float = 90.0
    ):
        client = self._poll_client(receiver)

        def read():
            res = client.get_invoice({"payment_hash": payment_hash})
            return res if res["status"] == expected else None

        return wait_for_result(
            f"收款方发票 {payment_hash} 变为 {expected}", read, timeout=timeout
        )

    def _wait_payment_status(
        self,
        sender: Fiber,
        payment_hash: str,
        expected: str,
        timeout: float = 90.0,
    ):
        client = self._poll_client(sender)

        def read():
            res = client.get_payment({"payment_hash": payment_hash})
            if res["status"] == expected:
                return res
            if expected == "Success" and res["status"] == "Failed":
                raise AssertionError(f"付款意外失败: {res}")
            if expected == "Failed" and res["status"] == "Success":
                raise AssertionError(f"付款意外成功: {res}")
            return None

        return wait_for_result(
            f"发款方付款 {payment_hash} 变为 {expected}", read, timeout=timeout
        )

    @staticmethod
    def _matching_tlcs(fiber: Fiber, channel_id: str, payment_hash: str) -> list[dict]:
        ch = get_channel(fiber, channel_id)
        return [
            tlc
            for tlc in ch.get("pending_tlcs", [])
            if tlc["payment_hash"] == payment_hash
        ]

    @staticmethod
    def _snapshot_channels(
        edges: list[tuple[Fiber, Fiber, str]],
    ) -> dict[str, tuple[int, int, int, int]]:
        snap = {}
        for left, right, ch_id in edges:
            l_ch = get_channel(left, ch_id)
            r_ch = get_channel(right, ch_id)
            assert l_ch["state"]["state_name"] == "ChannelReady", l_ch
            assert r_ch["state"]["state_name"] == "ChannelReady", r_ch
            snap[ch_id] = (
                int(l_ch["local_balance"], 16),
                int(l_ch["remote_balance"], 16),
                int(r_ch["local_balance"], 16),
                int(r_ch["remote_balance"], 16),
            )
        return snap

    def _assert_all_channels_settled_and_conserved(
        self,
        sender: Fiber,
        receiver: Fiber,
        edges: list[tuple[Fiber, Fiber, str]],
        before: dict[str, tuple[int, int, int, int]],
        expected_amount: int,
        expected_fee: int = 0,
        timeout: float = 60.0,
    ):
        def all_tlcs_zero():
            for left, right, ch_id in edges:
                for node in (left, right):
                    ch = get_channel(node, ch_id)
                    if (
                        int(ch["offered_tlc_balance"], 16) != 0
                        or int(ch["received_tlc_balance"], 16) != 0
                    ):
                        return False
            return True

        wait_for_result("全部通道在途 TLC 余额归零", all_tlcs_zero, timeout=timeout)

        sender_debit = 0
        receiver_credit = 0
        for left, right, ch_id in edges:
            l_ch = get_channel(left, ch_id)
            r_ch = get_channel(right, ch_id)
            assert l_ch["state"]["state_name"] == "ChannelReady", l_ch
            assert r_ch["state"]["state_name"] == "ChannelReady", r_ch
            assert int(l_ch["offered_tlc_balance"], 16) == 0, l_ch
            assert int(l_ch["received_tlc_balance"], 16) == 0, l_ch
            assert int(r_ch["offered_tlc_balance"], 16) == 0, r_ch
            assert int(r_ch["received_tlc_balance"], 16) == 0, r_ch

            l_before, _, r_before, _ = before[ch_id]
            l_after = int(l_ch["local_balance"], 16)
            lr_after = int(l_ch["remote_balance"], 16)
            r_after = int(r_ch["local_balance"], 16)
            rl_after = int(r_ch["remote_balance"], 16)

            assert l_after == rl_after, (ch_id, l_after, rl_after)
            assert r_after == lr_after, (ch_id, r_after, lr_after)
            assert l_after + r_after == l_before + r_before, (
                ch_id,
                l_after + r_after,
                l_before + r_before,
            )

            if left is sender:
                sender_debit += l_before - l_after
            elif right is sender:
                sender_debit += r_before - r_after

            if left is receiver:
                receiver_credit += l_after - l_before
            elif right is receiver:
                receiver_credit += r_after - r_before

        assert (
            receiver_credit == expected_amount
        ), f"收款方累计实收 {receiver_credit} != 预期金额 {expected_amount}"
        assert (
            sender_debit == expected_amount + expected_fee
        ), f"发款方累计扣款 {sender_debit} != 预期金额+费用 {expected_amount + expected_fee}"

    # TEST-MAP: MPPH-01
    def test_live_mpp_shard_exhaustion_resplits_and_settles(self):
        """
        1. 建立 hold_relay、4 条 0 出向余额 blocked_relay 及两条在线小额路径 split_relay_1/split_relay_2 拓扑，receiver 建 1000 CKB 持单 MPP 发票。
        2. sender 以 max_parts=4 发起实时支付，验证分片 2 在 blocked_relay 连续 4 次失败耗尽后自动重拆分经两条小额路径补齐至 receiver 发票 Received。
        3. receiver 凭原像结算发票，验证 sender 变为 Success、原像与零费率匹配、6 节点全部通道余额精确守恒且 blocked_relay 余额不变。
        """
        # 1. 建立拓扑（全部公开、0 费率，金额左端出资、右端 0，除 blocked_relay 4 条通道由 receiver 单边出资）：
        #    sender --(650 CKB)--> hold_relay --(2000 CKB)--> receiver
        #    sender --(500 CKB)--> blocked_relay <==(4 × 2000 CKB, receiver 出资)== receiver
        #    sender --(250 CKB)--> split_relay_1 --(2000 CKB)--> receiver
        #    sender --(250 CKB)--> split_relay_2 --(2000 CKB)--> receiver
        sender = self._start_role_node("sender", 20000)
        hold_relay = self._start_role_node("hold_relay", 20000)
        blocked_relay = self._start_role_node("blocked_relay", 20000)
        split_relay_1 = self._start_role_node("split_relay_1", 20000)
        split_relay_2 = self._start_role_node("split_relay_2", 20000)
        receiver = self._start_role_node("receiver", 30000)

        ch_s_hold = self._open_channel_checked(sender, hold_relay, 650 * CKB, 0, 0, 0)
        ch_hold_r = self._open_channel_checked(
            hold_relay, receiver, 2000 * CKB, 0, 0, 0
        )
        ch_s_blk = self._open_channel_checked(sender, blocked_relay, 500 * CKB, 0, 0, 0)
        blk_r_channels = [
            self._open_channel_checked(receiver, blocked_relay, 2000 * CKB, 0, 0, 1000)
            for _ in range(4)
        ]
        ch_s_sp1 = self._open_channel_checked(sender, split_relay_1, 250 * CKB, 0, 0, 0)
        ch_sp1_r = self._open_channel_checked(
            split_relay_1, receiver, 2000 * CKB, 0, 0, 0
        )
        ch_s_sp2 = self._open_channel_checked(sender, split_relay_2, 250 * CKB, 0, 0, 0)
        ch_sp2_r = self._open_channel_checked(
            split_relay_2, receiver, 2000 * CKB, 0, 0, 0
        )

        all_edges = [
            (sender, hold_relay, ch_s_hold),
            (hold_relay, receiver, ch_hold_r),
            (sender, blocked_relay, ch_s_blk),
            *((receiver, blocked_relay, ch_id) for ch_id in blk_r_channels),
            (sender, split_relay_1, ch_s_sp1),
            (split_relay_1, receiver, ch_sp1_r),
            (sender, split_relay_2, ch_s_sp2),
            (split_relay_2, receiver, ch_sp2_r),
        ]
        for left, right, ch_id in all_edges:
            self._wait_channel_ready_both_ends(left, right, ch_id)

        self._wait_route_ready(sender, [(hold_relay, None), (receiver, None)])
        self._wait_route_ready(sender, [(split_relay_1, None), (receiver, None)])
        self._wait_route_ready(sender, [(split_relay_2, None), (receiver, None)])
        for ch_id in blk_r_channels:
            outpoint = get_channel(receiver, ch_id)["channel_outpoint"]
            self._wait_route_ready(
                sender, [(blocked_relay, None), (receiver, outpoint)]
            )

        before = self._snapshot_channels(all_edges)

        amount = 1000 * CKB
        preimage = self.generate_random_preimage()
        payment_hash = calculate_payment_hash(preimage, "ckb_hash")
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": payment_hash,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": True,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )

        # 2. 发起实时 MPP 支付，等待分片 2 在 blocked_relay 4 次失败耗尽后自动重拆分并抵达 Received。
        resp = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(4),
                "max_fee_amount": hex(10 * CKB),
            }
        )
        assert resp["payment_hash"] == payment_hash

        self._wait_invoice_status(receiver, payment_hash, "Received", timeout=90)

        # 确认重拆分确实同时动用了 hold_relay、split_relay_1 与 split_relay_2 三路且合计精确等于 1000 CKB。
        s_blk = get_channel(sender, ch_s_blk)
        assert int(s_blk["offered_tlc_balance"], 16) == 0, s_blk
        r_hold_in = int(get_channel(receiver, ch_hold_r)["received_tlc_balance"], 16)
        r_sp1_in = int(get_channel(receiver, ch_sp1_r)["received_tlc_balance"], 16)
        r_sp2_in = int(get_channel(receiver, ch_sp2_r)["received_tlc_balance"], 16)
        assert r_hold_in > 0 and r_sp1_in > 0 and r_sp2_in > 0, (
            r_hold_in,
            r_sp1_in,
            r_sp2_in,
        )
        assert r_hold_in + r_sp1_in + r_sp2_in == amount, (
            r_hold_in,
            r_sp1_in,
            r_sp2_in,
            amount,
        )

        # 通过向 blocked_relay 发起 1 CKB 直连持单探针读取该通道单调递增 TLC ID，
        # 严格证明 sender 此前已向 blocked_relay 至少发出 4 次 TLC（ID 0..3，耗尽单分片 try_limit=3）。
        probe_preimage = self.generate_random_preimage()
        probe_hash = calculate_payment_hash(probe_preimage, "ckb_hash")
        probe_invoice = blocked_relay.get_client().new_invoice(
            {
                "amount": hex(CKB),
                "currency": "Fibd",
                "payment_hash": probe_hash,
                "hash_algorithm": "ckb_hash",
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        sender.get_client().send_payment(
            {
                "invoice": probe_invoice["invoice_address"],
                "max_fee_amount": "0x0",
            }
        )
        self._wait_invoice_status(blocked_relay, probe_hash, "Received", timeout=60)
        probe_tlcs = self._matching_tlcs(sender, ch_s_blk, probe_hash)
        assert len(probe_tlcs) == 1, probe_tlcs
        next_blk_tlc_id = int(probe_tlcs[0]["id"], 16)
        blocked_relay.get_client().cancel_invoice({"payment_hash": probe_hash})
        self._wait_payment_status(sender, probe_hash, "Failed", timeout=60)
        assert (
            next_blk_tlc_id >= 4
        ), f"预期 blocked_relay 通道此前已发出 >= 4 次失败 TLC，实际探针 TLC ID={next_blk_tlc_id}"

        # 3. 结算发票并校验全链路精确守恒与零残留 TLC。
        receiver.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        self._wait_invoice_status(receiver, payment_hash, "Paid", timeout=90)
        done = self._wait_payment_status(sender, payment_hash, "Success", timeout=90)
        assert done.get("payment_preimage") == preimage, done
        assert int(done["fee"], 16) == 0, done
        assert not done.get("failed_error"), done

        self._assert_all_channels_settled_and_conserved(
            sender, receiver, all_edges, before, expected_amount=amount, expected_fee=0
        )
        # blocked_relay 通道余额应与发款前完全一致。
        s_blk_after = int(get_channel(sender, ch_s_blk)["local_balance"], 16)
        assert s_blk_after == before[ch_s_blk][0], (s_blk_after, before[ch_s_blk])

    # TEST-MAP: MPPH-02
    def test_non_retryable_mpp_cancel_with_active_sibling_blocks_restart_recovery(self):
        """
        1. 建立 hold_relay、cancel_relay 与发款前下线的 backup_relay 拓扑，支付 1000 CKB 持单 MPP 至双片双端 Committed 且发票 Received。
        2. 停 hold_relay 隔离在途分片 1，由 receiver 取消发票使 cancel_relay 分片收到不可重试错误并完成失败握手，确认 sender 仍保持 Inflight。
        3. 停 cancel_relay 并重启 sender，上线 backup_relay 观察 15s 确认零新增任何该哈希 TLC；恢复 hold_relay 后验证付款干净收敛为 Failed 且余额完全守恒。
        """
        # 1. 建立拓扑（全部公开、0 费率，左端出资、右端 0）：
        #    sender --(600 CKB)--> hold_relay --(2000 CKB)--> receiver
        #    sender --(600 CKB)--> cancel_relay --(2000 CKB)--> receiver
        #    sender --(2000 CKB)--> backup_relay --(2000 CKB)--> receiver（发款前停机下线）
        sender = self._start_role_node("sender", 20000)
        hold_relay = self._start_role_node("hold_relay", 20000)
        cancel_relay = self._start_role_node("cancel_relay", 20000)
        backup_relay = self._start_role_node("backup_relay", 20000)
        receiver = self._start_role_node("receiver", 20000)

        ch_s_hold = self._open_channel_checked(sender, hold_relay, 600 * CKB, 0, 0, 0)
        ch_hold_r = self._open_channel_checked(
            hold_relay, receiver, 2000 * CKB, 0, 0, 0
        )
        ch_s_cancel = self._open_channel_checked(
            sender, cancel_relay, 600 * CKB, 0, 0, 0
        )
        ch_cancel_r = self._open_channel_checked(
            cancel_relay, receiver, 2000 * CKB, 0, 0, 0
        )
        ch_s_bak = self._open_channel_checked(sender, backup_relay, 2000 * CKB, 0, 0, 0)
        ch_bak_r = self._open_channel_checked(
            backup_relay, receiver, 2000 * CKB, 0, 0, 0
        )

        all_edges = [
            (sender, hold_relay, ch_s_hold),
            (hold_relay, receiver, ch_hold_r),
            (sender, cancel_relay, ch_s_cancel),
            (cancel_relay, receiver, ch_cancel_r),
            (sender, backup_relay, ch_s_bak),
            (backup_relay, receiver, ch_bak_r),
        ]
        for left, right, ch_id in all_edges:
            self._wait_channel_ready_both_ends(left, right, ch_id)

        self._wait_route_ready(sender, [(hold_relay, None), (receiver, None)])
        self._wait_route_ready(sender, [(cancel_relay, None), (receiver, None)])
        self._wait_route_ready(sender, [(backup_relay, None), (receiver, None)])

        before = self._snapshot_channels(all_edges)

        backup_pubkey = backup_relay.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()
        self._stop_node(backup_relay)
        self._wait_route_unavailable(sender, [backup_pubkey, receiver_pubkey])

        amount = 1000 * CKB
        preimage = self.generate_random_preimage()
        payment_hash = calculate_payment_hash(preimage, "ckb_hash")
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": payment_hash,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": True,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )

        resp = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(2),
                "max_fee_amount": hex(10 * CKB),
            }
        )
        assert resp["payment_hash"] == payment_hash

        self._wait_invoice_status(receiver, payment_hash, "Received", timeout=90)

        def both_shards_committed():
            s_h = int(get_channel(sender, ch_s_hold)["offered_tlc_balance"], 16)
            s_c = int(get_channel(sender, ch_s_cancel)["offered_tlc_balance"], 16)
            r_h = int(get_channel(receiver, ch_hold_r)["received_tlc_balance"], 16)
            r_c = int(get_channel(receiver, ch_cancel_r)["received_tlc_balance"], 16)
            return (
                s_h > 0
                and s_c > 0
                and r_h > 0
                and r_c > 0
                and s_h + s_c == amount
                and r_h + r_c == amount
            )

        wait_for_result("双片双端 Committed 且合计等于 1000 CKB", both_shards_committed)

        # 2. 停止 hold_relay 隔离分片 1，再取消发票使 cancel_relay 分片收到不可重试错误并完成失败握手。
        hold_pubkey = hold_relay.get_pubkey()
        self._stop_node(hold_relay)
        self._wait_peer_disconnected((sender, receiver), hold_pubkey)

        receiver.get_client().cancel_invoice({"payment_hash": payment_hash})
        self._wait_invoice_status(receiver, payment_hash, "Cancelled", timeout=60)

        def cancel_shard_cleared():
            s_c = get_channel(sender, ch_s_cancel)
            c_s = get_channel(cancel_relay, ch_s_cancel)
            c_r = get_channel(cancel_relay, ch_cancel_r)
            r_c = get_channel(receiver, ch_cancel_r)
            return (
                int(s_c["offered_tlc_balance"], 16) == 0
                and int(c_s["received_tlc_balance"], 16) == 0
                and int(c_r["offered_tlc_balance"], 16) == 0
                and int(r_c["received_tlc_balance"], 16) == 0
                and self._matching_tlcs(sender, ch_s_cancel, payment_hash) == []
                and self._matching_tlcs(receiver, ch_cancel_r, payment_hash) == []
            )

        wait_for_result(
            "cancel_relay 分片失败握手完成", cancel_shard_cleared, timeout=60
        )

        # 兄弟分片仍在途时，sender 对外有效状态必须保持 Inflight（不得提前暴露 Failed）。
        mid_payment = self._poll_client(sender).get_payment(
            {"payment_hash": payment_hash}
        )
        assert mid_payment["status"] == "Inflight", mid_payment
        assert mid_payment.get("payment_preimage") is None, mid_payment

        # 3. 停 cancel_relay 并重启 sender，上线 backup_relay 观察 15s 确认不复活补发，随后恢复 hold_relay 收口。
        self._stop_node(cancel_relay)
        self._stop_node(sender)
        self._start_stopped_node(sender)

        self._start_stopped_node(backup_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(backup_relay, receiver, ch_bak_r)
        sender.connect_peer(backup_relay)
        self._wait_channel_ready_both_ends(sender, backup_relay, ch_s_bak)

        observe_until = time.monotonic() + NON_RESURRECTION_OBSERVE_SECONDS
        while time.monotonic() < observe_until:
            cur = self._poll_client(sender).get_payment({"payment_hash": payment_hash})
            assert cur["status"] == "Inflight", cur
            assert cur.get("payment_preimage") is None, cur
            assert self._matching_tlcs(sender, ch_s_bak, payment_hash) == [], (
                "永久失败会话重启后不得经 backup_relay 补发替换分片",
                get_channel(sender, ch_s_bak),
            )
            assert self._matching_tlcs(backup_relay, ch_bak_r, payment_hash) == [], (
                "backup_relay -> receiver 不得出现已取消发票的新分片",
                get_channel(backup_relay, ch_bak_r),
            )
            assert (
                int(get_channel(sender, ch_s_bak)["offered_tlc_balance"], 16) == 0
            ), get_channel(sender, ch_s_bak)
            time.sleep(1)

        # 通过向 backup_relay 发起 1 CKB 直连持单探针读取单调递增 TLC ID，
        # 严格证明整个 15s 观察窗内 sender -> backup_relay 从未发出过任何瞬态复活 TLC（ID 必为 0）。
        probe_preimage = self.generate_random_preimage()
        probe_hash = calculate_payment_hash(probe_preimage, "ckb_hash")
        probe_invoice = backup_relay.get_client().new_invoice(
            {
                "amount": hex(CKB),
                "currency": "Fibd",
                "payment_hash": probe_hash,
                "hash_algorithm": "ckb_hash",
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        sender.get_client().send_payment(
            {
                "invoice": probe_invoice["invoice_address"],
                "max_fee_amount": "0x0",
            }
        )
        self._wait_invoice_status(backup_relay, probe_hash, "Received", timeout=60)
        probe_tlcs = self._matching_tlcs(sender, ch_s_bak, probe_hash)
        assert len(probe_tlcs) == 1, probe_tlcs
        bak_tlc_id = int(probe_tlcs[0]["id"], 16)
        backup_relay.get_client().cancel_invoice({"payment_hash": probe_hash})
        self._wait_payment_status(sender, probe_hash, "Failed", timeout=60)
        assert (
            bak_tlc_id == 0
        ), f"永久失败会话重启后误经 backup_relay 发出过替换 TLC，探针 TLC ID={bak_tlc_id}"

        # 恢复 hold_relay 与 cancel_relay，验证分片 1 返回失败后整笔付款干净收敛为 Failed 且零损耗。
        self._start_stopped_node(hold_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(hold_relay, receiver, ch_hold_r)
        sender.connect_peer(hold_relay)
        self._wait_channel_ready_both_ends(sender, hold_relay, ch_s_hold)

        self._start_stopped_node(cancel_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(cancel_relay, receiver, ch_cancel_r)
        sender.connect_peer(cancel_relay)
        self._wait_channel_ready_both_ends(sender, cancel_relay, ch_s_cancel)

        final_payment = self._wait_payment_status(
            sender, payment_hash, "Failed", timeout=90
        )
        assert final_payment.get("payment_preimage") is None, final_payment
        assert final_payment.get("failed_error"), final_payment

        self._assert_all_channels_settled_and_conserved(
            sender, receiver, all_edges, before, expected_amount=0, expected_fee=0
        )

    # TEST-MAP: MPPH-03
    def test_live_mpp_exhaustion_without_online_route_persists_failure_and_blocks_resurrection(
        self,
    ):
        """
        1. 建立 hold_relay、4 条 0 出向余额 blocked_relay 与发款前下线的公开通道 offline_relay 拓扑，receiver 建 1000 CKB 持单 MPP 发票。
        2. sender 发起支付至 hold_relay 持单在途且 blocked_relay 4 次失败耗尽，验证实时重拆分忽略离线公开通道并记录 failed_error（有效状态仍 Inflight）。
        3. 停 blocked_relay 与 hold_relay 并重启 sender，上线 offline_relay 观察 15s 确认不复活；恢复 hold_relay 并取消发票，验证收敛为 Failed 且资金守恒。
        """
        # 1. 建立拓扑（全部公开、0 费率）：
        #    sender --(650 CKB)--> hold_relay --(2000 CKB)--> receiver
        #    sender --(500 CKB)--> blocked_relay <==(4 × 2000 CKB, receiver 出资)== receiver
        #    sender --(2000 CKB)--> offline_relay --(2000 CKB)--> receiver（发款前停机下线）
        sender = self._start_role_node("sender", 20000)
        hold_relay = self._start_role_node("hold_relay", 20000)
        blocked_relay = self._start_role_node("blocked_relay", 20000)
        offline_relay = self._start_role_node("offline_relay", 20000)
        receiver = self._start_role_node("receiver", 30000)

        ch_s_hold = self._open_channel_checked(sender, hold_relay, 650 * CKB, 0, 0, 0)
        ch_hold_r = self._open_channel_checked(
            hold_relay, receiver, 2000 * CKB, 0, 0, 0
        )
        ch_s_blk = self._open_channel_checked(sender, blocked_relay, 500 * CKB, 0, 0, 0)
        blk_r_channels = [
            self._open_channel_checked(receiver, blocked_relay, 2000 * CKB, 0, 0, 1000)
            for _ in range(4)
        ]
        ch_s_off = self._open_channel_checked(
            sender, offline_relay, 2000 * CKB, 0, 0, 0
        )
        ch_off_r = self._open_channel_checked(
            offline_relay, receiver, 2000 * CKB, 0, 0, 0
        )

        all_edges = [
            (sender, hold_relay, ch_s_hold),
            (hold_relay, receiver, ch_hold_r),
            (sender, blocked_relay, ch_s_blk),
            *((receiver, blocked_relay, ch_id) for ch_id in blk_r_channels),
            (sender, offline_relay, ch_s_off),
            (offline_relay, receiver, ch_off_r),
        ]
        for left, right, ch_id in all_edges:
            self._wait_channel_ready_both_ends(left, right, ch_id)

        self._wait_route_ready(sender, [(hold_relay, None), (receiver, None)])
        self._wait_route_ready(sender, [(offline_relay, None), (receiver, None)])
        for ch_id in blk_r_channels:
            outpoint = get_channel(receiver, ch_id)["channel_outpoint"]
            self._wait_route_ready(
                sender, [(blocked_relay, None), (receiver, outpoint)]
            )

        before = self._snapshot_channels(all_edges)

        offline_pubkey = offline_relay.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()
        self._stop_node(offline_relay)
        self._wait_route_unavailable(sender, [offline_pubkey, receiver_pubkey])

        amount = 1000 * CKB
        preimage = self.generate_random_preimage()
        payment_hash = calculate_payment_hash(preimage, "ckb_hash")
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": payment_hash,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": True,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )

        # 2. 发起实时 MPP 支付，等待分片 2 耗尽且实时重拆分因无在线路径落盘 failed_error。
        resp = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(4),
                "max_fee_amount": hex(10 * CKB),
            }
        )
        assert resp["payment_hash"] == payment_hash

        sender_client = self._poll_client(sender)
        recv_client = self._poll_client(receiver)

        def exhausted_and_failed_error_recorded():
            payment = sender_client.get_payment({"payment_hash": payment_hash})
            if payment["status"] != "Inflight" or not payment.get("failed_error"):
                return None
            if (
                recv_client.get_invoice({"payment_hash": payment_hash})["status"]
                != "Open"
            ):
                return None
            s_hold = get_channel(sender, ch_s_hold)
            s_blk = get_channel(sender, ch_s_blk)
            if (
                int(s_hold["offered_tlc_balance"], 16) == 0
                or int(s_blk["offered_tlc_balance"], 16) != 0
                or self._matching_tlcs(sender, ch_s_blk, payment_hash) != []
            ):
                return None
            return payment

        exhausted_payment = wait_for_result(
            "分片 2 耗尽且实时重拆分落盘 failed_error",
            exhausted_and_failed_error_recorded,
            timeout=90,
        )
        assert exhausted_payment["status"] == "Inflight", exhausted_payment
        assert exhausted_payment.get("failed_error"), exhausted_payment

        # 通过向 blocked_relay 发起 1 CKB 直连持单探针读取单调递增 TLC ID，确认此前至少经历了 4 次失败尝试。
        blk_probe_preimage = self.generate_random_preimage()
        blk_probe_hash = calculate_payment_hash(blk_probe_preimage, "ckb_hash")
        blk_probe_invoice = blocked_relay.get_client().new_invoice(
            {
                "amount": hex(CKB),
                "currency": "Fibd",
                "payment_hash": blk_probe_hash,
                "hash_algorithm": "ckb_hash",
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        sender.get_client().send_payment(
            {
                "invoice": blk_probe_invoice["invoice_address"],
                "max_fee_amount": "0x0",
            }
        )
        self._wait_invoice_status(blocked_relay, blk_probe_hash, "Received", timeout=60)
        blk_probe_tlcs = self._matching_tlcs(sender, ch_s_blk, blk_probe_hash)
        assert len(blk_probe_tlcs) == 1, blk_probe_tlcs
        blk_next_id = int(blk_probe_tlcs[0]["id"], 16)
        blocked_relay.get_client().cancel_invoice({"payment_hash": blk_probe_hash})
        self._wait_payment_status(sender, blk_probe_hash, "Failed", timeout=60)
        assert (
            blk_next_id >= 4
        ), f"预期 blocked_relay 此前已发出 >= 4 次失败 TLC，实际探针 TLC ID={blk_next_id}"

        # 3. 停 blocked_relay 与 hold_relay 并重启 sender，上线 offline_relay 观察 15s 确认不复活。
        self._stop_node(blocked_relay)
        self._stop_node(hold_relay)
        self._stop_node(sender)
        self._start_stopped_node(sender)

        self._start_stopped_node(offline_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(offline_relay, receiver, ch_off_r)
        sender.connect_peer(offline_relay)
        self._wait_channel_ready_both_ends(sender, offline_relay, ch_s_off)

        observe_until = time.monotonic() + NON_RESURRECTION_OBSERVE_SECONDS
        while time.monotonic() < observe_until:
            cur = sender_client.get_payment({"payment_hash": payment_hash})
            assert cur["status"] == "Inflight", cur
            assert cur.get("failed_error"), cur
            assert (
                recv_client.get_invoice({"payment_hash": payment_hash})["status"]
                == "Open"
            )
            assert self._matching_tlcs(sender, ch_s_off, payment_hash) == [], (
                "已放弃的实时 MPP 会话重启后不得经 offline_relay 复活",
                get_channel(sender, ch_s_off),
            )
            assert (
                self._matching_tlcs(offline_relay, ch_off_r, payment_hash) == []
            ), get_channel(offline_relay, ch_off_r)
            time.sleep(1)

        # 通过向 offline_relay 发起 1 CKB 直连持单探针，严格证明 offline_relay 从未收到过任何复活 TLC（ID 必为 0）。
        off_probe_preimage = self.generate_random_preimage()
        off_probe_hash = calculate_payment_hash(off_probe_preimage, "ckb_hash")
        off_probe_invoice = offline_relay.get_client().new_invoice(
            {
                "amount": hex(CKB),
                "currency": "Fibd",
                "payment_hash": off_probe_hash,
                "hash_algorithm": "ckb_hash",
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        sender.get_client().send_payment(
            {
                "invoice": off_probe_invoice["invoice_address"],
                "max_fee_amount": "0x0",
            }
        )
        self._wait_invoice_status(offline_relay, off_probe_hash, "Received", timeout=60)
        off_probe_tlcs = self._matching_tlcs(sender, ch_s_off, off_probe_hash)
        assert len(off_probe_tlcs) == 1, off_probe_tlcs
        off_tlc_id = int(off_probe_tlcs[0]["id"], 16)
        offline_relay.get_client().cancel_invoice({"payment_hash": off_probe_hash})
        self._wait_payment_status(sender, off_probe_hash, "Failed", timeout=60)
        assert (
            off_tlc_id == 0
        ), f"已放弃的实时 MPP 会话重启后误经 offline_relay 发出过 TLC，探针 TLC ID={off_tlc_id}"

        # 恢复 hold_relay 与 blocked_relay 并取消发票，确认干净收敛为 Failed 且零资金损耗。
        self._start_stopped_node(hold_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(hold_relay, receiver, ch_hold_r)
        sender.connect_peer(hold_relay)
        self._wait_channel_ready_both_ends(sender, hold_relay, ch_s_hold)

        self._start_stopped_node(blocked_relay, dial_peers=(receiver,))
        sender.connect_peer(blocked_relay)
        self._wait_channel_ready_both_ends(sender, blocked_relay, ch_s_blk)
        for ch_id in blk_r_channels:
            self._wait_channel_ready_both_ends(receiver, blocked_relay, ch_id)

        receiver.get_client().cancel_invoice({"payment_hash": payment_hash})
        self._wait_invoice_status(receiver, payment_hash, "Cancelled", timeout=60)
        final_payment = self._wait_payment_status(
            sender, payment_hash, "Failed", timeout=90
        )
        assert final_payment.get("payment_preimage") is None, final_payment
        assert final_payment.get("failed_error"), final_payment

        self._assert_all_channels_settled_and_conserved(
            sender, receiver, all_edges, before, expected_amount=0, expected_fee=0
        )
