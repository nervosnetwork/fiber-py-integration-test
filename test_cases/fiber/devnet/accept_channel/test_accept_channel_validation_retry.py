"""accept_channel 参数校验失败后保留待接受通道并支持重试的长期黑盒回归。

来源：nervosnetwork/fiber#1861（修复 nervosnetwork/fiber#1855），验证入站
accept_channel 在 max_tlc_number_in_flight 超限、双边 CKB/xUDT 总出资溢出、
tlc_fee_proportional_millionths 超限及基础出资不足等参数校验失败后，返回参数
错误而非 actor 启动 panic，在发起方与接收方双端保留待接受请求，且修正参数后可
重试开通、完成付款并在重启后无残留记录。
"""

import socket
import time

import pytest

from framework.basic_fiber import FiberTest
from framework.basic_share_fiber import SharedFiberTest
from framework.config import DEFAULT_MIN_DEPOSIT_CKB

CKB = 100000000
MAX_TLC_NUMBER_IN_FLIGHT = 125
MAX_U64 = (1 << 64) - 1
MAX_U128 = (1 << 128) - 1


def _wait_pending_offer(client, peer_pubkey, temp_channel_id, timeout=15):
    """等待 list_channels(only_pending=True) 出现指定临时通道 ID。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = client.list_channels({"pubkey": peer_pubkey, "only_pending": True})[
            "channels"
        ]
        for channel in pending:
            if channel["channel_id"] == temp_channel_id:
                return channel
        time.sleep(0.5)
    raise AssertionError(
        f"未在 {timeout}s 内于 only_pending 列表观察到临时通道 {temp_channel_id}"
    )


def _assert_pending_offers_on_both_sides(
    initiator_client,
    initiator_pubkey,
    acceptor_client,
    acceptor_pubkey,
    expected_temp_ids,
):
    """双端独立核对 expected_temp_ids 均保留在 only_pending=True 且处于 NegotiatingFunding。"""
    init_pending = {
        ch["channel_id"]: ch
        for ch in initiator_client.list_channels(
            {"pubkey": acceptor_pubkey, "only_pending": True}
        )["channels"]
    }
    acc_pending = {
        ch["channel_id"]: ch
        for ch in acceptor_client.list_channels(
            {"pubkey": initiator_pubkey, "only_pending": True}
        )["channels"]
    }
    for temp_id in expected_temp_ids:
        assert (
            temp_id in init_pending
        ), f"发起方 only_pending 列表丢失临时通道 {temp_id}，实际={list(init_pending)}"
        assert init_pending[temp_id]["state"]["state_name"] == "NegotiatingFunding"
        assert (
            temp_id in acc_pending
        ), f"接收方 only_pending 列表丢失临时通道 {temp_id}，实际={list(acc_pending)}"
        assert acc_pending[temp_id]["state"]["state_name"] == "NegotiatingFunding"


def _get_channel_by_id(client, peer_pubkey, channel_id):
    """查询指定对端下的单个通道记录。"""
    channels = client.list_channels({"pubkey": peer_pubkey})["channels"]
    matched = [ch for ch in channels if ch["channel_id"] == channel_id]
    assert len(matched) == 1, f"期望找到唯一通道 {channel_id}，实际={channels}"
    return matched[0]


def _assert_no_pending_offer(client, peer_pubkey, temp_channel_id):
    """核对指定临时通道 ID 已从 only_pending 列表中清除。"""
    pending = client.list_channels({"pubkey": peer_pubkey, "only_pending": True})[
        "channels"
    ]
    pending_ids = [ch["channel_id"] for ch in pending]
    assert (
        temp_channel_id not in pending_ids
    ), f"临时通道 {temp_channel_id} 仍残留在 only_pending 列表中：{pending_ids}"


def _assert_validation_error_not_spawn_panic(exc_info, expected_substring):
    """核对 RPC 返回参数校验错误且不是 ChannelActor 启动 panic。"""
    err_msg = str(exc_info.value)
    assert "Failed to spawn actor" not in err_msg, f"不应返回 actor 启动失败：{err_msg}"
    assert "Actor panicked" not in err_msg, f"不应返回 actor panic：{err_msg}"
    assert (
        expected_substring in err_msg
    ), f"预期错误信息包含 '{expected_substring}'，实际为：{err_msg}"


def _disconnect_peer_if_connected(closer_fiber, target_fiber, timeout=10):
    """由对端主动断开 P2P 连接并等待连接拆除，避免待重启节点监听端口进入 TIME_WAIT。"""
    target_pubkey = target_fiber.get_pubkey()
    peers = closer_fiber.get_client().list_peers().get("peers") or []
    for peer in peers:
        if peer.get("pubkey") == target_pubkey:
            peer_id = peer.get("peer_id")
            if peer_id:
                closer_fiber.get_client().disconnect_peer({"peer_id": peer_id})
            else:
                closer_fiber.get_client().disconnect_peer({"pubkey": target_pubkey})
            break
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = closer_fiber.get_client().list_peers().get("peers") or []
        if not any(peer.get("pubkey") == target_pubkey for peer in remaining):
            return
        time.sleep(0.3)


def _find_bindable_ports(start_port, count):
    """按顺序查找 count 个当前可直接绑定的本地 TCP 端口，避免 tentacle 0.7.8 命中 TIME_WAIT。"""
    found = []
    port = start_port
    while len(found) < count and port < start_port + 200:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", port))
            found.append(port)
        except OSError:
            pass
        finally:
            sock.close()
        port += 1
    if len(found) < count:
        raise RuntimeError(f"无法从端口 {start_port} 起找到 {count} 个可绑定端口")
    return found


def _wait_port_bindable(port, timeout=90):
    """等待本地 TCP 端口可重新绑定。"""
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", int(port)))
            return
        except OSError as err:
            last_err = err
            time.sleep(0.5)
        finally:
            sock.close()
    raise TimeoutError(f"端口 {port} 在 {timeout}s 内未能重新绑定：{last_err}")


def _wait_node_rpc_ready(fiber, timeout=60):
    """等待重启后的 Fiber 节点 RPC 就绪。"""
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        try:
            return fiber.get_client().node_info()
        except Exception as err:
            last_err = err
            time.sleep(0.5)
    raise TimeoutError(
        f"节点 RPC 端口 {fiber.rpc_port} 在 {timeout}s 内未就绪：{last_err}"
    )


class TestAcceptChannelValidationRetry(SharedFiberTest):
    # 关闭接收方 fiber2 的 CKB 自动接受，保证手动 accept_channel 路径可稳定重复。
    shared_fiber2_extra_config = {
        "fiber_auto_accept_channel_ckb_funding_amount": 0,
    }

    @classmethod
    def setup_class(cls):
        (
            cls.fiber1_rpc_port,
            cls.fiber1_p2p_port,
            cls.fiber2_rpc_port,
            cls.fiber2_p2p_port,
        ) = _find_bindable_ports(8640, 4)
        super().setup_class()

    # TEST-MAP: ACVR-01
    def test_ckb_accept_channel_invalid_params_preserves_offer_and_retries(self):
        """
        1. 核对接收方关闭自动接受，由 fiber1 向 fiber2 发起 200 CKB 公开通道并确认双端均见待接受 ID。
        2. 对同一临时 ID 依次以超限 max_tlc_number_in_flight、双边 CKB 总金额溢出、超限费率与零出资调用 accept_channel，确认均被拒绝且双端始终保留该临时 ID。
        3. 改用合法参数重试 accept_channel，确认双端进入 ChannelReady、无残留 pending 记录且余额与费率正确。
        4. 通过该通道由 fiber1 向 fiber2 完成一笔 10 CKB 发票付款，核对双端余额精确守恒且无残留 TLC。
        """
        # 拓扑：fiber1（发起方）<-> fiber2（接收方，关闭自动接受），CKB 公开双向通道
        sender = self.fiber1.get_client()
        receiver = self.fiber2.get_client()
        sender_pubkey = self.fiber1.get_pubkey()
        receiver_pubkey = self.fiber2.get_pubkey()

        # 1. 核对接收方配置并由 fiber1 发起 200 CKB 公开通道，确认双端待接受队列均出现同一临时 ID。
        receiver_info = receiver.node_info()
        assert int(receiver_info["auto_accept_channel_ckb_funding_amount"], 16) == 0

        open_funding = 200 * CKB
        accept_funding = 200 * CKB
        opening = sender.open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(open_funding),
                "public": True,
            }
        )
        temp_channel_id = opening["temporary_channel_id"]
        _wait_pending_offer(sender, receiver_pubkey, temp_channel_id)
        _wait_pending_offer(receiver, sender_pubkey, temp_channel_id)
        _assert_pending_offers_on_both_sides(
            sender, sender_pubkey, receiver, receiver_pubkey, [temp_channel_id]
        )

        # 2. 连续以四类非法参数调用 accept_channel，每次失败后均双端核对临时 ID 未被销毁。
        with pytest.raises(Exception) as exc_tlc:
            receiver.accept_channel(
                {
                    "temporary_channel_id": temp_channel_id,
                    "funding_amount": hex(accept_funding),
                    "max_tlc_number_in_flight": hex(MAX_TLC_NUMBER_IN_FLIGHT + 1),
                }
            )
        _assert_validation_error_not_spawn_panic(
            exc_tlc, "Local max TLC number in flight"
        )
        _assert_pending_offers_on_both_sides(
            sender, sender_pubkey, receiver, receiver_pubkey, [temp_channel_id]
        )

        # 单边金额低于 u64::MAX 可通过基础预留校验，但叠加对端金额超过 max_ckb_amount。
        overflow_funding = MAX_U64 - 50 * CKB
        with pytest.raises(Exception) as exc_overflow:
            receiver.accept_channel(
                {
                    "temporary_channel_id": temp_channel_id,
                    "funding_amount": hex(overflow_funding),
                }
            )
        _assert_validation_error_not_spawn_panic(exc_overflow, "total funding amount")
        _assert_pending_offers_on_both_sides(
            sender, sender_pubkey, receiver, receiver_pubkey, [temp_channel_id]
        )

        with pytest.raises(Exception) as exc_fee:
            receiver.accept_channel(
                {
                    "temporary_channel_id": temp_channel_id,
                    "funding_amount": hex(accept_funding),
                    "tlc_fee_proportional_millionths": hex(MAX_U64 + 1),
                }
            )
        _assert_validation_error_not_spawn_panic(
            exc_fee, "tlc_fee_proportional_millionths"
        )
        _assert_pending_offers_on_both_sides(
            sender, sender_pubkey, receiver, receiver_pubkey, [temp_channel_id]
        )

        with pytest.raises(Exception) as exc_zero:
            receiver.accept_channel(
                {
                    "temporary_channel_id": temp_channel_id,
                    "funding_amount": "0x0",
                }
            )
        _assert_validation_error_not_spawn_panic(
            exc_zero, "should be greater than or equal to"
        )
        _assert_pending_offers_on_both_sides(
            sender, sender_pubkey, receiver, receiver_pubkey, [temp_channel_id]
        )

        # 3. 修正为合法参数重试 accept_channel，等待双端进入 ChannelReady 并核对初始状态。
        accepted = receiver.accept_channel(
            {
                "temporary_channel_id": temp_channel_id,
                "funding_amount": hex(accept_funding),
                "max_tlc_number_in_flight": hex(100),
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        channel_id = accepted["channel_id"]
        self.wait_for_channel_state(
            sender, receiver_pubkey, "ChannelReady", 120, channel_id=channel_id
        )
        self.wait_for_channel_state(
            receiver, sender_pubkey, "ChannelReady", 120, channel_id=channel_id
        )
        _assert_no_pending_offer(sender, receiver_pubkey, temp_channel_id)
        _assert_no_pending_offer(receiver, sender_pubkey, temp_channel_id)

        expected_balance = open_funding - DEFAULT_MIN_DEPOSIT_CKB
        sender_ch_before = _get_channel_by_id(sender, receiver_pubkey, channel_id)
        receiver_ch_before = _get_channel_by_id(receiver, sender_pubkey, channel_id)
        assert int(sender_ch_before["local_balance"], 16) == expected_balance
        assert int(sender_ch_before["remote_balance"], 16) == expected_balance
        assert int(receiver_ch_before["local_balance"], 16) == expected_balance
        assert int(receiver_ch_before["remote_balance"], 16) == expected_balance
        assert int(receiver_ch_before["tlc_fee_proportional_millionths"], 16) == 1000

        # 4. 经新开通通道发起并结清 10 CKB 发票付款，双端核对余额增减与发票状态。
        pay_amount = 10 * CKB
        invoice = receiver.new_invoice(
            {
                "amount": hex(pay_amount),
                "currency": "Fibd",
                "description": "acvr-01-ckb-payment",
                "expiry": "0xe10",
                "final_cltv": "0x28",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        payment_hash = invoice["invoice"]["data"]["payment_hash"]
        payment = sender.send_payment({"invoice": invoice["invoice_address"]})
        assert payment["payment_hash"] == payment_hash
        self.wait_payment_state(self.fiber1, payment_hash, "Success", timeout=60)
        assert receiver.get_invoice({"payment_hash": payment_hash})["status"] == "Paid"

        sender_ch_after = _get_channel_by_id(sender, receiver_pubkey, channel_id)
        receiver_ch_after = _get_channel_by_id(receiver, sender_pubkey, channel_id)
        assert (
            int(sender_ch_before["local_balance"], 16)
            - int(sender_ch_after["local_balance"], 16)
            == pay_amount
        )
        assert (
            int(receiver_ch_after["local_balance"], 16)
            - int(receiver_ch_before["local_balance"], 16)
            == pay_amount
        )
        assert sender_ch_after["pending_tlcs"] == []
        assert receiver_ch_after["pending_tlcs"] == []

    # TEST-MAP: ACVR-02
    def test_udt_accept_channel_invalid_params_preserves_offer_and_retries(self):
        """
        1. 为接收方 fiber2 准备同种 xUDT 资产，由 fiber1 发起低于自动接受门槛的 100,000 UDT 公开通道并确认双端均见临时 ID。
        2. 对同一临时 ID 依次传入导致双边 UDT 总量溢出 u128::MAX 的 funding_amount 与超限 max_tlc_number_in_flight=126，确认均返回参数错误且双端保留临时 ID。
        3. 改用合法参数（50,000 UDT、max_tlc_number_in_flight=100）重试 accept_channel，确认双端进入 ChannelReady 且 UDT 余额正确。
        4. 经该 xUDT 通道完成一笔 10,000 UDT 发票付款，双端核对 UDT 余额精确守恒且无残留 TLC。
        """
        # 拓扑：fiber1（发起方）<-> fiber2（接收方），xUDT 双边出资公开通道
        sender = self.fiber1.get_client()
        receiver = self.fiber2.get_client()
        sender_pubkey = self.fiber1.get_pubkey()
        receiver_pubkey = self.fiber2.get_pubkey()
        udt_script = self.get_account_udt_script(self.fiber1.account_private)

        # 1. 为 fiber2 签发同种 xUDT 资产，由 fiber1 发起低于默认 auto_accept_amount 的通道保持手动接受。
        self.faucet(
            self.fiber2.account_private,
            1000,
            self.fiber1.account_private,
            500000,
        )
        open_udt = 100000
        accept_udt = 50000
        opening = sender.open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(open_udt),
                "public": True,
                "funding_udt_type_script": udt_script,
            }
        )
        temp_channel_id = opening["temporary_channel_id"]
        _wait_pending_offer(sender, receiver_pubkey, temp_channel_id)
        _wait_pending_offer(receiver, sender_pubkey, temp_channel_id)
        _assert_pending_offers_on_both_sides(
            sender, sender_pubkey, receiver, receiver_pubkey, [temp_channel_id]
        )

        # 2. 分别触发 UDT 双边总金额 u128 溢出与 max_tlc_number_in_flight 超限，双端核对临时 ID 保留。
        with pytest.raises(Exception) as exc_udt_overflow:
            receiver.accept_channel(
                {
                    "temporary_channel_id": temp_channel_id,
                    "funding_amount": hex(MAX_U128 - 50000),
                }
            )
        _assert_validation_error_not_spawn_panic(
            exc_udt_overflow, "total UDT funding amount"
        )
        _assert_pending_offers_on_both_sides(
            sender, sender_pubkey, receiver, receiver_pubkey, [temp_channel_id]
        )

        with pytest.raises(Exception) as exc_tlc:
            receiver.accept_channel(
                {
                    "temporary_channel_id": temp_channel_id,
                    "funding_amount": hex(accept_udt),
                    "max_tlc_number_in_flight": hex(MAX_TLC_NUMBER_IN_FLIGHT + 1),
                }
            )
        _assert_validation_error_not_spawn_panic(
            exc_tlc, "Local max TLC number in flight"
        )
        _assert_pending_offers_on_both_sides(
            sender, sender_pubkey, receiver, receiver_pubkey, [temp_channel_id]
        )

        # 3. 修正为合法 UDT 出资与 TLC 上限重试 accept_channel，等待双端就绪并核对 UDT 初始余额。
        accepted = receiver.accept_channel(
            {
                "temporary_channel_id": temp_channel_id,
                "funding_amount": hex(accept_udt),
                "max_tlc_number_in_flight": hex(100),
            }
        )
        channel_id = accepted["channel_id"]
        self.wait_for_channel_state(
            sender, receiver_pubkey, "ChannelReady", 120, channel_id=channel_id
        )
        self.wait_for_channel_state(
            receiver, sender_pubkey, "ChannelReady", 120, channel_id=channel_id
        )
        _assert_no_pending_offer(sender, receiver_pubkey, temp_channel_id)
        _assert_no_pending_offer(receiver, sender_pubkey, temp_channel_id)

        sender_ch_before = _get_channel_by_id(sender, receiver_pubkey, channel_id)
        receiver_ch_before = _get_channel_by_id(receiver, sender_pubkey, channel_id)
        assert int(sender_ch_before["local_balance"], 16) == open_udt
        assert int(sender_ch_before["remote_balance"], 16) == accept_udt
        assert int(receiver_ch_before["local_balance"], 16) == accept_udt
        assert int(receiver_ch_before["remote_balance"], 16) == open_udt

        # 4. 经该通道完成 10,000 UDT 发票付款，双端核对 UDT 余额增减与发票终态。
        pay_udt = 10000
        invoice = receiver.new_invoice(
            {
                "amount": hex(pay_udt),
                "currency": "Fibd",
                "description": "acvr-02-udt-payment",
                "expiry": "0xe10",
                "final_cltv": "0x28",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "udt_type_script": udt_script,
            }
        )
        payment_hash = invoice["invoice"]["data"]["payment_hash"]
        payment = sender.send_payment({"invoice": invoice["invoice_address"]})
        assert payment["payment_hash"] == payment_hash
        self.wait_payment_state(self.fiber1, payment_hash, "Success", timeout=60)
        assert receiver.get_invoice({"payment_hash": payment_hash})["status"] == "Paid"

        sender_ch_after = _get_channel_by_id(sender, receiver_pubkey, channel_id)
        receiver_ch_after = _get_channel_by_id(receiver, sender_pubkey, channel_id)
        assert int(sender_ch_after["local_balance"], 16) == open_udt - pay_udt
        assert int(sender_ch_after["remote_balance"], 16) == accept_udt + pay_udt
        assert int(receiver_ch_after["local_balance"], 16) == accept_udt + pay_udt
        assert int(receiver_ch_after["remote_balance"], 16) == open_udt - pay_udt
        assert sender_ch_after["pending_tlcs"] == []
        assert receiver_ch_after["pending_tlcs"] == []


class TestAcceptChannelValidationRetryRestart(FiberTest):
    start_fiber_config = {
        "fiber_auto_accept_channel_ckb_funding_amount": 0,
    }
    ckb_rpc_port = 8146
    ckb_p2p_port = 8157

    def setup_method(self, method):
        (
            self.fiber1_rpc_port,
            self.fiber1_p2p_port,
            self.fiber2_rpc_port,
            self.fiber2_p2p_port,
        ) = _find_bindable_ports(8650, 4)
        super().setup_method(method)

    # TEST-MAP: ACVR-03
    def test_concurrent_offers_isolation_and_restart_after_retry_has_no_orphan(self):
        """
        1. 关闭自动接受，由 fiber1 向 fiber2 并发发起两条 CKB 公开通道（200 CKB 与 300 CKB），确认双端均见两个临时 ID。
        2. 对第一条通道触发 max_tlc_number_in_flight=126 与总金额溢出报错，确认双端两条待接受请求均完好无损。
        3. 对第一条通道修正参数重试至双端 ChannelReady，验证旧临时 ID 不可重复接受且第二条仍待接受，随后接受第二条至双端就绪。
        4. 干净断开并重启接收方 fiber2 后重连，确认双端两条通道保持 ChannelReady、only_pending 为空，并完成一笔 5 CKB 付款。
        """
        # 拓扑：fiber1（发起方）<-> fiber2（接收方，关闭自动接受），同对端两条并发 CKB 通道与接收方重启
        sender = self.fiber1.get_client()
        receiver = self.fiber2.get_client()
        sender_pubkey = self.fiber1.get_pubkey()
        receiver_pubkey = self.fiber2.get_pubkey()

        # 1. 并发发起两条 CKB 公开通道，核对双端 only_pending 列表均包含两个临时 ID。
        open_a = sender.open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(200 * CKB),
                "public": True,
            }
        )
        open_b = sender.open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(300 * CKB),
                "public": True,
            }
        )
        temp_id_a = open_a["temporary_channel_id"]
        temp_id_b = open_b["temporary_channel_id"]
        assert temp_id_a != temp_id_b
        _wait_pending_offer(sender, receiver_pubkey, temp_id_a)
        _wait_pending_offer(sender, receiver_pubkey, temp_id_b)
        _wait_pending_offer(receiver, sender_pubkey, temp_id_a)
        _wait_pending_offer(receiver, sender_pubkey, temp_id_b)
        _assert_pending_offers_on_both_sides(
            sender, sender_pubkey, receiver, receiver_pubkey, [temp_id_a, temp_id_b]
        )

        # 2. 对第一条通道触发两类校验失败，核对两条待接受通道在双端均不受影响。
        with pytest.raises(Exception) as exc_tlc:
            receiver.accept_channel(
                {
                    "temporary_channel_id": temp_id_a,
                    "funding_amount": hex(200 * CKB),
                    "max_tlc_number_in_flight": hex(MAX_TLC_NUMBER_IN_FLIGHT + 1),
                }
            )
        _assert_validation_error_not_spawn_panic(
            exc_tlc, "Local max TLC number in flight"
        )
        _assert_pending_offers_on_both_sides(
            sender, sender_pubkey, receiver, receiver_pubkey, [temp_id_a, temp_id_b]
        )

        with pytest.raises(Exception) as exc_overflow:
            receiver.accept_channel(
                {
                    "temporary_channel_id": temp_id_a,
                    "funding_amount": hex(MAX_U64 - 50 * CKB),
                }
            )
        _assert_validation_error_not_spawn_panic(exc_overflow, "total funding amount")
        _assert_pending_offers_on_both_sides(
            sender, sender_pubkey, receiver, receiver_pubkey, [temp_id_a, temp_id_b]
        )

        # 3. 修正参数接受第一条至双端就绪，确认旧临时 ID 已消耗而第二条仍待接受，再接受第二条至双端就绪。
        accepted_a = receiver.accept_channel(
            {
                "temporary_channel_id": temp_id_a,
                "funding_amount": hex(200 * CKB),
                "max_tlc_number_in_flight": hex(100),
            }
        )
        channel_id_a = accepted_a["channel_id"]
        self.wait_for_channel_state(
            sender, receiver_pubkey, "ChannelReady", 120, channel_id=channel_id_a
        )
        self.wait_for_channel_state(
            receiver, sender_pubkey, "ChannelReady", 120, channel_id=channel_id_a
        )
        _assert_no_pending_offer(sender, receiver_pubkey, temp_id_a)
        _assert_no_pending_offer(receiver, sender_pubkey, temp_id_a)
        _assert_pending_offers_on_both_sides(
            sender, sender_pubkey, receiver, receiver_pubkey, [temp_id_b]
        )

        with pytest.raises(Exception) as exc_reuse:
            receiver.accept_channel(
                {
                    "temporary_channel_id": temp_id_a,
                    "funding_amount": hex(200 * CKB),
                }
            )
        assert "No channel with temp id" in str(exc_reuse.value)

        accepted_b = receiver.accept_channel(
            {
                "temporary_channel_id": temp_id_b,
                "funding_amount": hex(200 * CKB),
            }
        )
        channel_id_b = accepted_b["channel_id"]
        self.wait_for_channel_state(
            sender, receiver_pubkey, "ChannelReady", 120, channel_id=channel_id_b
        )
        self.wait_for_channel_state(
            receiver, sender_pubkey, "ChannelReady", 120, channel_id=channel_id_b
        )
        assert (
            sender.list_channels({"pubkey": receiver_pubkey, "only_pending": True})[
                "channels"
            ]
            == []
        )
        assert (
            receiver.list_channels({"pubkey": sender_pubkey, "only_pending": True})[
                "channels"
            ]
            == []
        )

        # 4. 断开并重启接收方 fiber2 后重连，确认两条通道状态稳定、无旧临时 ID 复活且可正常付款。
        _disconnect_peer_if_connected(self.fiber1, self.fiber2)
        self.fiber2.stop()
        _wait_port_bindable(self.fiber2_p2p_port, timeout=90)
        _wait_port_bindable(self.fiber2_rpc_port, timeout=90)
        self.fiber2.start(fnn_log_level=self.fnn_log_level)
        _wait_node_rpc_ready(self.fiber2, timeout=60)
        self.fiber1.connect_peer(self.fiber2)

        self.wait_for_channel_state(
            sender, receiver_pubkey, "ChannelReady", 120, channel_id=channel_id_a
        )
        self.wait_for_channel_state(
            receiver, sender_pubkey, "ChannelReady", 120, channel_id=channel_id_a
        )
        self.wait_for_channel_state(
            sender, receiver_pubkey, "ChannelReady", 120, channel_id=channel_id_b
        )
        self.wait_for_channel_state(
            receiver, sender_pubkey, "ChannelReady", 120, channel_id=channel_id_b
        )
        assert (
            sender.list_channels({"pubkey": receiver_pubkey, "only_pending": True})[
                "channels"
            ]
            == []
        )
        assert (
            receiver.list_channels({"pubkey": sender_pubkey, "only_pending": True})[
                "channels"
            ]
            == []
        )

        sender_ch_a_before = _get_channel_by_id(sender, receiver_pubkey, channel_id_a)
        receiver_ch_a_before = _get_channel_by_id(receiver, sender_pubkey, channel_id_a)
        sender_ch_b_before = _get_channel_by_id(sender, receiver_pubkey, channel_id_b)
        receiver_ch_b_before = _get_channel_by_id(receiver, sender_pubkey, channel_id_b)
        sender_a_bal_before = int(sender_ch_a_before["local_balance"], 16)
        receiver_a_bal_before = int(receiver_ch_a_before["local_balance"], 16)
        sender_b_bal_before = int(sender_ch_b_before["local_balance"], 16)
        receiver_b_bal_before = int(receiver_ch_b_before["local_balance"], 16)

        channel_a_outpoint = sender_ch_a_before["channel_outpoint"]
        assert channel_a_outpoint, f"通道 {channel_id_a} 缺少 channel_outpoint"

        pay_amount = 5 * CKB
        invoice = receiver.new_invoice(
            {
                "amount": hex(pay_amount),
                "currency": "Fibd",
                "description": "acvr-03-post-restart-payment",
                "expiry": "0xe10",
                "final_cltv": "0x28",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        payment_hash = invoice["invoice"]["data"]["payment_hash"]
        router = sender.build_router(
            {
                "amount": hex(pay_amount),
                "hops_info": [
                    {
                        "pubkey": receiver_pubkey,
                        "channel_outpoint": channel_a_outpoint,
                    }
                ],
            }
        )
        assert len(router["router_hops"]) == 1
        payment = sender.send_payment_with_router(
            {
                "router": router["router_hops"],
                "invoice": invoice["invoice_address"],
            }
        )
        assert payment["payment_hash"] == payment_hash
        self.wait_payment_state(self.fiber1, payment_hash, "Success", timeout=60)
        assert receiver.get_invoice({"payment_hash": payment_hash})["status"] == "Paid"

        sender_ch_a_after = _get_channel_by_id(sender, receiver_pubkey, channel_id_a)
        receiver_ch_a_after = _get_channel_by_id(receiver, sender_pubkey, channel_id_a)
        sender_ch_b_after = _get_channel_by_id(sender, receiver_pubkey, channel_id_b)
        receiver_ch_b_after = _get_channel_by_id(receiver, sender_pubkey, channel_id_b)
        assert (
            sender_a_bal_before - int(sender_ch_a_after["local_balance"], 16)
            == pay_amount
        )
        assert (
            int(receiver_ch_a_after["local_balance"], 16) - receiver_a_bal_before
            == pay_amount
        )
        assert sender_ch_a_after["pending_tlcs"] == []
        assert receiver_ch_a_after["pending_tlcs"] == []
        assert int(sender_ch_b_after["local_balance"], 16) == sender_b_bal_before
        assert int(receiver_ch_b_after["local_balance"], 16) == receiver_b_bal_before
