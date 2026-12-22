"""
私网地址节点公告（Private-Address NodeAnnouncement）Gossip 同步与防误封长期回归测试。

来源：nervosnetwork/fiber#1879 / nervosnetwork/fiber#1888（默认关闭
announce_private_addr 时，主动同步与被动推送忽略仅含私网/不可达地址的合法
NodeAnnouncement 且不计入恶意违规分，避免约 30 秒后误封对端并保证后续公网同步、
重启重连与通道业务正常）。关联伴随场景：nervosnetwork/fiber#1646。
"""

from pathlib import Path
import re
import socket
import time

from framework.basic_fiber import FiberTest, XUDT_TX_HASH
from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.fiber_rpc import FiberRPCClient
from framework.helper.fiber_ops import get_channel, wait_for_result
from framework.helper.udt_contract import UdtContract
from framework.test_fiber import Fiber
from framework.util import generate_account_privakey

CKB = 100000000
# Fiber 编译期写死 ACTIVE_SYNC_FAILURE_RETRY_DELAY = 10s，默认封禁阈值 100 分
# （4 轮 × 25 分 ≈ 30–35s）。观测 46 秒可完整覆盖 ≥4 轮重试窗口。
ANTI_BAN_OBSERVATION_SECONDS = 46.0
PASSIVE_POST_OBSERVATION_SECONDS = 15.0
PROD_GOSSIP_STORE_MAINTENANCE_MS = "20000"
PROD_GOSSIP_NETWORK_MAINTENANCE_MS = "60000"

_PEER_ID_RE = re.compile(r"peer id PeerId\(([^)]+)\)")


class TestPrivateAddrNodeAnnouncement(FiberTest):
    # 使用独立端口段并按测试方法单调递增 P2P/RPC 端口，避免 tentacle 0.7.8
    # （默认关闭 SO_REUSEADDR）在 Linux 下跨用例复用端口撞上 TIME_WAIT。
    ckb_rpc_port = 8154
    ckb_p2p_port = 8165
    _port_offset = 0

    def setup_method(self, method):
        type(self)._port_offset += 40
        self._base_port = 8800 + type(self)._port_offset
        self._node_seq = 0
        self.did_pass = None
        self.beginNum = hex(self.node.getClient().get_tip_block_number())
        self.fibers = []
        self.new_fibers = []
        self.udtContract = UdtContract(XUDT_TX_HASH, 0)
        self.node.getClient().clear_tx_pool()
        for _ in range(5):
            self.Miner.miner_with_version(self.node, "0x0")
        self.node.start_miner()
        self.logger.debug(f"\nSetting up method: {method.__name__}")

    def _start_node(
        self,
        role_name,
        *,
        account_private_key=None,
        announce_listening_addr=False,
        announce_private_addr=False,
        announced_addrs=None,
        announce_node_interval_seconds=None,
        min_outbound_peers=0,
        gossip_store_maintenance_interval_ms=None,
        gossip_network_maintenance_interval_ms=None,
        gossip_active_sync_peers=None,
        auto_accept_channel_ckb_funding_amount=None,
        startup_timeout=60,
    ):
        """按公开配置与环境变量启动一个独立 devnet 节点并挂入框架清理列表。"""
        idx = self._node_seq
        self._node_seq += 1
        rpc_port = self._base_port + idx * 2
        p2p_port = self._base_port + idx * 2 + 1
        privkey = account_private_key or generate_account_privakey()
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()

        fiber = Fiber.init_by_port(
            self.fiber_version,
            privkey,
            f"fiber/{role_name}-{idx}",
            str(rpc_port),
            str(p2p_port),
        )
        fiber.p2p_port = p2p_port
        self.fibers.append(fiber)
        self.new_fibers.append(fiber)

        update_config = {
            "ckb_rpc_url": self.node.rpcUrl,
            "ckb_tx_tracing_polling_interval_ms": 300,
            "ckb_udt_whitelist": True,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                deploy_hash, deploy_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": deploy_hash,
            "xudt_cell_deps_index": deploy_index,
            "fiber_announce_private_addr": bool(announce_private_addr),
            "fiber_watchtower_check_interval_seconds": 1,
        }
        if announced_addrs is not None:
            update_config["fiber_announced_addrs"] = list(announced_addrs)
        if gossip_active_sync_peers is not None:
            update_config["fiber_gossip_network_num_targeted_active_syncing_peers"] = (
                gossip_active_sync_peers
            )
        if auto_accept_channel_ckb_funding_amount is not None:
            update_config["fiber_auto_accept_channel_ckb_funding_amount"] = (
                auto_accept_channel_ckb_funding_amount
            )

        env = {
            "FIBER_ANNOUNCE_LISTENING_ADDR": (
                "true" if announce_listening_addr else "false"
            ),
            "FIBER_ANNOUNCE_PRIVATE_ADDR": (
                "true" if announce_private_addr else "false"
            ),
            "FIBER_MIN_OUTBOUND_PEERS": str(min_outbound_peers),
        }
        if announce_node_interval_seconds is not None:
            env["FIBER_ANNOUNCE_NODE_INTERVAL_SECONDS"] = str(
                announce_node_interval_seconds
            )
        if gossip_store_maintenance_interval_ms is not None:
            env["FIBER_GOSSIP_STORE_MAINTENANCE_INTERVAL_MS"] = str(
                gossip_store_maintenance_interval_ms
            )
        if gossip_network_maintenance_interval_ms is not None:
            env["FIBER_GOSSIP_NETWORK_MAINTENANCE_INTERVAL_MS"] = str(
                gossip_network_maintenance_interval_ms
            )

        fiber.extra_env = env
        fiber.prepare(update_config=update_config)
        fiber.start(fnn_log_level="debug", timeout=startup_timeout)
        wait_for_result(
            f"{role_name} node_info 就绪",
            lambda: _rpc(fiber).node_info(),
            timeout=30,
        )
        return fiber

    def _inject_node_into_hub(
        self,
        hub,
        role_name,
        *,
        announce_private_addr,
        announced_addrs,
        min_timestamp_gt=None,
    ):
        """启动一个临时公告源节点，待其公告被 hub 收录后停止该临时节点并返回其公钥。"""
        if min_timestamp_gt is not None:
            time.sleep(1.1)
        source = self._start_node(
            role_name,
            announce_listening_addr=False,
            announce_private_addr=announce_private_addr,
            announced_addrs=announced_addrs,
            announce_node_interval_seconds=1,
            min_outbound_peers=0,
        )
        source_ann = _wait_own_announcement_persisted(source, role_name)
        source_pubkey = _rpc(source).node_info()["pubkey"]
        if min_timestamp_gt is not None:
            assert int(source_ann["timestamp"], 16) > min_timestamp_gt, (
                source_ann,
                min_timestamp_gt,
            )
        _rpc(source).connect_peer({"address": _listen_multiaddr(hub), "save": False})
        wait_for_result(
            f"hub 收录 {role_name} 的节点公告",
            lambda: source_pubkey in _graph_nodes_map(_rpc(hub)),
            timeout=30,
        )
        source.stop()
        return source_pubkey

    # TEST-MAP: PNA-01
    def test_private_only_hub_stays_connected_and_opens_channel(self):
        """验证零通道默认节点连接仅含私网地址的 Hub 时不误封且随后可正常开通道。

        拓扑：hub_a (仅宣告 127.0.0.1) <- client_b (默认 announce_private_addr=false)

        1. 启动仅宣告 127.0.0.1 的 hub_a 并确认其公告已落库。
        2. 启动默认生产维护计时的零通道 client_b 并手动连接 hub_a。
        3. 确认 client_b 完成主动同步且不收录 hub_a，连续观察 46 秒双端均在线且零违规日志。
        4. 由 client_b 向 hub_a 发起 300 CKB 私有通道，验证双端均进入 ChannelReady 且余额一致。
        """
        # 1. 启动仅宣告 127.0.0.1 的 hub_a 并确认其公告已持久化至自身 graph_nodes。
        hub_a = self._start_node(
            "hub-a",
            account_private_key=self.account1_private_key,
            announce_listening_addr=True,
            announce_private_addr=True,
            announce_node_interval_seconds=1,
            auto_accept_channel_ckb_funding_amount=DEFAULT_MIN_DEPOSIT_CKB,
        )
        client_a = _rpc(hub_a)
        pubkey_a = client_a.node_info()["pubkey"]
        hub_a_ann = _wait_own_announcement_persisted(hub_a, "hub_a")
        assert any("127.0.0.1" in addr for addr in hub_a_ann["addresses"]), hub_a_ann

        # 2. 启动默认配置与生产维护计时（20s/60s）的零通道 client_b，手动连接 hub_a。
        client_b_node = self._start_node(
            "client-b",
            account_private_key=self.account2_private_key,
            announce_listening_addr=False,
            announce_private_addr=False,
            announced_addrs=[],
            min_outbound_peers=0,
            gossip_store_maintenance_interval_ms=PROD_GOSSIP_STORE_MAINTENANCE_MS,
            gossip_network_maintenance_interval_ms=PROD_GOSSIP_NETWORK_MAINTENANCE_MS,
        )
        client_b = _rpc(client_b_node)
        pubkey_b = client_b.node_info()["pubkey"]
        client_b.connect_peer({"address": _listen_multiaddr(hub_a), "save": False})

        # 3. 确认主动同步完成且未收录 hub_a，连续观察 46 秒双端持续在线、零违规日志。
        wait_for_result(
            "client_b 完成主动图同步",
            lambda: client_b.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        assert pubkey_a not in _graph_nodes_map(client_b)
        _observe_mutual_connection_without_violations(
            client_b_node,
            client_b,
            hub_a,
            client_a,
            duration_s=ANTI_BAN_OBSERVATION_SECONDS,
            context="PNA-01",
        )
        assert pubkey_a not in _graph_nodes_map(client_b)
        assert pubkey_a in _graph_nodes_map(client_a)

        # 4. 跨越 46 秒存活窗后，由 client_b 向 hub_a 发起 300 CKB 私有通道并双端验证就绪。
        funding_amount = 200 * CKB + DEFAULT_MIN_DEPOSIT_CKB
        open_res = client_b.open_channel(
            {
                "pubkey": pubkey_a,
                "funding_amount": hex(funding_amount),
                "public": False,
            }
        )
        assert open_res.get("temporary_channel_id")
        channel_id_b = self.wait_for_channel_state(
            client_b, pubkey_a, "ChannelReady", timeout=90
        )
        channel_id_a = self.wait_for_channel_state(
            client_a, pubkey_b, "ChannelReady", timeout=90, channel_id=channel_id_b
        )
        assert channel_id_a == channel_id_b
        ch_b = get_channel(client_b_node, channel_id_b)
        ch_a = get_channel(hub_a, channel_id_a)
        assert int(ch_b["local_balance"], 16) == 200 * CKB
        assert int(ch_a["remote_balance"], 16) == 200 * CKB
        assert int(ch_a["local_balance"], 16) == 0
        assert int(ch_b["remote_balance"], 16) == 0
        _assert_no_gossip_violations(client_b_node, "PNA-01-after-open")

    # TEST-MAP: PNA-02
    def test_active_sync_advances_past_private_hub_without_rebroadcasting(self):
        """验证主动同步跨过私网公告收录后续公网节点，且不落库也不转播私网公告。

        拓扑：hub_a (私网 + 公网 public_p) <- client_b (关闭私网) <- observer_d (开启私网)

        1. 启动 hub_a 持久化自身私网公告，再收录时间戳更晚的公网节点 public_p。
        2. client_b（announce_private_addr=false）连接 hub_a，确认收到 public_p 且不含 hub_a。
        3. 第三方 observer_d（announce_private_addr=true）仅连接 client_b，确认收到 public_p 且不含 hub_a。
        4. 双端核对连接均保持存活且 client_b 无违规日志。
        """
        # 1. 启动 hub_a 并确认自身私网公告落库，随后注入时间戳严格更晚的公网节点 public_p。
        hub_a = self._start_node(
            "hub-a",
            announce_listening_addr=True,
            announce_private_addr=True,
            announce_node_interval_seconds=1,
        )
        client_a = _rpc(hub_a)
        pubkey_a = client_a.node_info()["pubkey"]
        hub_a_ann = _wait_own_announcement_persisted(hub_a, "hub_a")
        hub_a_ts = int(hub_a_ann["timestamp"], 16)

        pubkey_p = self._inject_node_into_hub(
            hub_a,
            "public-p",
            announce_private_addr=False,
            announced_addrs=["/ip4/1.2.3.4/tcp/8228"],
            min_timestamp_gt=hub_a_ts,
        )
        assert int(_graph_nodes_map(client_a)[pubkey_p]["timestamp"], 16) > hub_a_ts

        # 2. client_b 连接 hub_a，验证主动同步跨过 hub_a 收到 public_p 且不收录 hub_a。
        client_b_node = self._start_node(
            "client-b",
            announce_listening_addr=False,
            announce_private_addr=False,
            announced_addrs=[],
            min_outbound_peers=0,
        )
        client_b = _rpc(client_b_node)
        pubkey_b = client_b.node_info()["pubkey"]
        client_b.connect_peer({"address": _listen_multiaddr(hub_a), "save": False})
        wait_for_result(
            "client_b 完成主动图同步",
            lambda: client_b.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        wait_for_result(
            "client_b 收录公网节点 public_p",
            lambda: pubkey_p in _graph_nodes_map(client_b),
            timeout=30,
        )
        b_graph = _graph_nodes_map(client_b)
        assert pubkey_a not in b_graph
        assert any(
            "/ip4/1.2.3.4/tcp/8228" in addr for addr in b_graph[pubkey_p]["addresses"]
        )

        # 3. 第三方 observer_d（开启私网）仅连接 client_b，确认只收到 public_p、收不到 hub_a。
        observer_d = self._start_node(
            "observer-d",
            announce_listening_addr=False,
            announce_private_addr=True,
            announced_addrs=[],
            min_outbound_peers=0,
        )
        client_d = _rpc(observer_d)
        pubkey_d = client_d.node_info()["pubkey"]
        client_d.connect_peer(
            {"address": _listen_multiaddr(client_b_node), "save": False}
        )
        wait_for_result(
            "observer_d 完成主动图同步",
            lambda: client_d.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        wait_for_result(
            "observer_d 从 client_b 收录 public_p",
            lambda: pubkey_p in _graph_nodes_map(client_d),
            timeout=30,
        )
        d_graph = _graph_nodes_map(client_d)
        assert pubkey_a not in d_graph

        # 4. 核对三端连接均存活且 client_b 日志无违规告警。
        assert pubkey_a in _peer_pubkeys(client_b)
        assert pubkey_b in _peer_pubkeys(client_a)
        assert pubkey_d in _peer_pubkeys(client_b)
        assert pubkey_b in _peer_pubkeys(client_d)
        _assert_no_gossip_violations(client_b_node, "PNA-02")

    # TEST-MAP: PNA-03
    def test_passive_push_ignores_private_announcements_without_penalty(self):
        """验证被动推送连续收到 5 条不同私网段公告不罚分且不阻塞后续公网推送。

        拓扑：hub_a (active_sync_peers=16) <- client_b (关闭私网)，依次向 hub_a 注入 p_pre、E1..E5、p2

        1. 启动 hub_a 与 client_b 并完成主动同步。
        2. 注入公网哨兵 p_pre 至 hub_a 并确认 client_b 被动收到，证明被动订阅已生效。
        3. 连续注入 5 个覆盖 127.0.0.1 / 10.x / 192.168.x 的私网节点 E1..E5 至 hub_a。
        4. 注入公网哨兵 p2 并持续观察 15 秒，验证双端在线、p2 抵达、全部私网节点未收录且零违规日志。
        """
        # 1. 启动 hub_a（扩大主动同步对端上限以收录全部临时节点）与 client_b 并完成初始同步。
        hub_a = self._start_node(
            "hub-a",
            announce_listening_addr=True,
            announce_private_addr=True,
            announce_node_interval_seconds=1,
            gossip_active_sync_peers=16,
        )
        client_a = _rpc(hub_a)
        pubkey_a = client_a.node_info()["pubkey"]
        _wait_own_announcement_persisted(hub_a, "hub_a")

        client_b_node = self._start_node(
            "client-b",
            announce_listening_addr=False,
            announce_private_addr=False,
            announced_addrs=[],
            min_outbound_peers=0,
        )
        client_b = _rpc(client_b_node)
        client_b.connect_peer({"address": _listen_multiaddr(hub_a), "save": False})
        wait_for_result(
            "client_b 完成主动图同步",
            lambda: client_b.node_info()["synced_to_graph"] is True,
            timeout=30,
        )

        # 2. 前置屏障：注入公网哨兵 p_pre 并确认 client_b 收到，证明 hub_a -> client_b 被动订阅活跃。
        pubkey_p_pre = self._inject_node_into_hub(
            hub_a,
            "p-pre",
            announce_private_addr=False,
            announced_addrs=["/ip4/8.8.4.4/tcp/8228"],
        )
        wait_for_result(
            "client_b 被动收到 p_pre",
            lambda: pubkey_p_pre in _graph_nodes_map(client_b),
            timeout=30,
        )

        # 3. 连续注入 5 个仅含私网地址的节点 E1..E5 至 hub_a（若错误计 25 分将超 100 分封禁阈值）。
        private_addrs = [
            "/ip4/127.0.0.1/tcp/19101",
            "/ip4/10.0.0.11/tcp/19102",
            "/ip4/10.20.30.40/tcp/19103",
            "/ip4/192.168.1.50/tcp/19104",
            "/ip4/192.168.100.60/tcp/19105",
        ]
        private_pubkeys = []
        for idx, addr in enumerate(private_addrs, start=1):
            pk = self._inject_node_into_hub(
                hub_a,
                f"priv-e{idx}",
                announce_private_addr=True,
                announced_addrs=[addr],
            )
            private_pubkeys.append(pk)

        # 4. 后置屏障：注入公网哨兵 p2，验证被动通道仍畅通、未收录私网节点且 15 秒内双端在线零违规。
        pubkey_p2 = self._inject_node_into_hub(
            hub_a,
            "public-p2",
            announce_private_addr=False,
            announced_addrs=["/dns4/p2-public.example/tcp/8228"],
        )
        wait_for_result(
            "client_b 被动收到 p2",
            lambda: pubkey_p2 in _graph_nodes_map(client_b),
            timeout=30,
        )
        _observe_mutual_connection_without_violations(
            client_b_node,
            client_b,
            hub_a,
            client_a,
            duration_s=PASSIVE_POST_OBSERVATION_SECONDS,
            context="PNA-03",
        )
        a_graph = _graph_nodes_map(client_a)
        b_graph = _graph_nodes_map(client_b)
        assert all(pk in a_graph for pk in private_pubkeys)
        assert pubkey_p_pre in b_graph and pubkey_p2 in b_graph
        assert pubkey_a not in b_graph
        for pk in private_pubkeys:
            assert pk not in b_graph, f"私网节点 {pk} 不应进入 client_b.graph_nodes"

    # TEST-MAP: PNA-04
    def test_mixed_address_announcement_and_private_addr_opt_in(self):
        """验证含公网地址的混合公告不被误丢，且开启 announce_private_addr=true 行为无回归。

        拓扑：mixed_m (127.0.0.1 + dns4) <- default_b (关闭私网)；
              mixed_m + priv_a (仅 127.0.0.1) <- private_enabled_b2 (开启私网)

        1. 启动仅含私网地址的 priv_a 与混合公私网地址的 mixed_m 并确认两者公告已落库。
        2. 默认节点 default_b（announce_private_addr=false）连接 mixed_m，验证正常收录且双端在线零违规。
        3. 开启私网节点 private_enabled_b2 连接 mixed_m 与 priv_a，验证两者均被完整收录（含 127.0.0.1）。
        """
        # 1. 启动仅私网 priv_a 与同时宣告私网 + dns4 公网地址的 mixed_m。
        priv_a = self._start_node(
            "priv-a",
            announce_listening_addr=True,
            announce_private_addr=True,
            announce_node_interval_seconds=1,
        )
        pubkey_a = _rpc(priv_a).node_info()["pubkey"]
        _wait_own_announcement_persisted(priv_a, "priv_a")

        mixed_m = self._start_node(
            "mixed-m",
            announce_listening_addr=False,
            announce_private_addr=True,
            announced_addrs=[
                "/ip4/127.0.0.1/tcp/19228",
                "/dns4/mixed-node.example/tcp/8228",
            ],
            announce_node_interval_seconds=1,
        )
        client_m = _rpc(mixed_m)
        pubkey_m = client_m.node_info()["pubkey"]
        m_ann = _wait_own_announcement_persisted(mixed_m, "mixed_m")
        assert len(m_ann["addresses"]) == 2, m_ann

        # 2. default_b（关闭私网）连接 mixed_m，验证混合公告不被丢弃且双端保持在线零违规。
        default_b = self._start_node(
            "default-b",
            announce_listening_addr=False,
            announce_private_addr=False,
            announced_addrs=[],
            min_outbound_peers=0,
        )
        client_b = _rpc(default_b)
        pubkey_b = client_b.node_info()["pubkey"]
        client_b.connect_peer({"address": _listen_multiaddr(mixed_m), "save": False})
        wait_for_result(
            "default_b 完成主动图同步",
            lambda: client_b.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        wait_for_result(
            "default_b 收录混合地址节点 mixed_m",
            lambda: pubkey_m in _graph_nodes_map(client_b),
            timeout=30,
        )
        b_m = _graph_nodes_map(client_b)[pubkey_m]
        assert any(
            "/dns4/mixed-node.example/tcp/8228" in addr for addr in b_m["addresses"]
        ), b_m
        assert pubkey_m in _peer_pubkeys(client_b)
        assert pubkey_b in _peer_pubkeys(client_m)
        _assert_no_gossip_violations(default_b, "PNA-04-default-b")

        # 3. private_enabled_b2（开启私网）连接 mixed_m 与 priv_a，验证开关开启无回归。
        private_enabled_b2 = self._start_node(
            "private-enabled-b2",
            announce_listening_addr=False,
            announce_private_addr=True,
            announced_addrs=[],
            min_outbound_peers=0,
        )
        client_b2 = _rpc(private_enabled_b2)
        client_b2.connect_peer({"address": _listen_multiaddr(mixed_m), "save": False})
        client_b2.connect_peer({"address": _listen_multiaddr(priv_a), "save": False})
        wait_for_result(
            "private_enabled_b2 同时收录 mixed_m 与仅私网 priv_a",
            lambda: pubkey_m in _graph_nodes_map(client_b2)
            and pubkey_a in _graph_nodes_map(client_b2),
            timeout=30,
        )
        b2_a = _graph_nodes_map(client_b2)[pubkey_a]
        assert any("127.0.0.1" in addr for addr in b2_a["addresses"]), b2_a
        _assert_no_gossip_violations(private_enabled_b2, "PNA-04-b2")

    # TEST-MAP: PNA-05
    def test_reconnect_and_restart_do_not_ban_private_hub(self):
        """验证断连重连与保留数据目录重启后重拉私网公告均不触发二次误封或同步卡死。

        拓扑：hub_a (私网 + p_init / p_reconnect / p_restart) <- client_b (关闭私网，save=false)

        1. 建立初始同步状态（client_b 同步 p_init 且不含 hub_a）。
        2. 执行 disconnect_peer，断连期间向 hub_a 注入 p_reconnect，重连后验证收到 p_reconnect 并观察 46 秒。
        3. 停止 client_b 并向 hub_a 注入 p_restart，同数据目录重启后先断言零对端且 synced_to_graph=false。
        4. 手动重连 hub_a，验证 synced_to_graph 恢复 true、收到全部 3 个公网哨兵且 46 秒零违规。
        """
        # 1. 启动 hub_a、注入 p_init，让默认维护计时的 client_b 以 save=false 建立初始同步。
        hub_a = self._start_node(
            "hub-a",
            announce_listening_addr=True,
            announce_private_addr=True,
            announce_node_interval_seconds=1,
            gossip_active_sync_peers=16,
        )
        client_a = _rpc(hub_a)
        pubkey_a = client_a.node_info()["pubkey"]
        hub_a_ts = int(
            _wait_own_announcement_persisted(hub_a, "hub_a")["timestamp"], 16
        )
        pubkey_p_init = self._inject_node_into_hub(
            hub_a,
            "p-init",
            announce_private_addr=False,
            announced_addrs=["/ip4/1.2.3.5/tcp/8228"],
            min_timestamp_gt=hub_a_ts,
        )

        client_b_node = self._start_node(
            "client-b",
            announce_listening_addr=False,
            announce_private_addr=False,
            announced_addrs=[],
            min_outbound_peers=0,
            gossip_store_maintenance_interval_ms=PROD_GOSSIP_STORE_MAINTENANCE_MS,
            gossip_network_maintenance_interval_ms=PROD_GOSSIP_NETWORK_MAINTENANCE_MS,
        )
        client_b = _rpc(client_b_node)
        pubkey_b = client_b.node_info()["pubkey"]
        client_b.connect_peer({"address": _listen_multiaddr(hub_a), "save": False})
        wait_for_result(
            "client_b 首次同步完成并收到 p_init",
            lambda: client_b.node_info()["synced_to_graph"] is True
            and pubkey_p_init in _graph_nodes_map(client_b),
            timeout=30,
        )
        assert pubkey_a not in _graph_nodes_map(client_b)

        # 2. 阶段一：disconnect_peer 后注入 p_reconnect，重连验证同步推进并持续观察 46 秒。
        client_b.disconnect_peer({"pubkey": pubkey_a})
        wait_for_result(
            "双端均确认断连",
            lambda: pubkey_a not in _peer_pubkeys(client_b)
            and pubkey_b not in _peer_pubkeys(client_a),
            timeout=20,
        )
        pubkey_p_reconn = self._inject_node_into_hub(
            hub_a,
            "p-reconnect",
            announce_private_addr=False,
            announced_addrs=["/ip4/1.1.1.1/tcp/8228"],
            min_timestamp_gt=hub_a_ts,
        )
        client_b.connect_peer({"address": _listen_multiaddr(hub_a), "save": False})
        wait_for_result(
            "client_b 重连后同步到 p_reconnect",
            lambda: pubkey_p_reconn in _graph_nodes_map(client_b),
            timeout=30,
        )
        _observe_mutual_connection_without_violations(
            client_b_node,
            client_b,
            hub_a,
            client_a,
            duration_s=ANTI_BAN_OBSERVATION_SECONDS,
            context="PNA-05-reconnect",
        )
        assert pubkey_a not in _graph_nodes_map(client_b)

        # 3. 阶段二：停机 client_b 并注入 p_restart，同数据目录重启后先核对零对端与 false 初态。
        client_b_node.stop()
        wait_for_result(
            "hub_a 感知 client_b 离线",
            lambda: pubkey_b not in _peer_pubkeys(client_a),
            timeout=20,
        )
        pubkey_p_restart = self._inject_node_into_hub(
            hub_a,
            "p-restart",
            announce_private_addr=False,
            announced_addrs=["/ip4/9.9.9.9/tcp/8228"],
            min_timestamp_gt=hub_a_ts,
        )
        _wait_tcp_port_bindable(client_b_node.p2p_port)
        client_b_node.start(fnn_log_level="debug", timeout=60)
        wait_for_result(
            "重启后 client_b node_info 就绪",
            lambda: client_b.node_info(),
            timeout=30,
        )
        restarted_info = client_b.node_info()
        assert int(restarted_info["peers_count"], 16) == 0, restarted_info
        assert restarted_info["synced_to_graph"] is False, restarted_info
        assert pubkey_p_restart not in _graph_nodes_map(client_b)

        # 4. 手动重连 hub_a，验证恢复 synced_to_graph=true、收到 p_restart 且 46 秒零违规。
        client_b.connect_peer({"address": _listen_multiaddr(hub_a), "save": False})
        wait_for_result(
            "client_b 重启重连后完成主动同步并收到 p_restart",
            lambda: client_b.node_info()["synced_to_graph"] is True
            and pubkey_p_restart in _graph_nodes_map(client_b),
            timeout=30,
        )
        _observe_mutual_connection_without_violations(
            client_b_node,
            client_b,
            hub_a,
            client_a,
            duration_s=ANTI_BAN_OBSERVATION_SECONDS,
            context="PNA-05-restart",
        )
        b_graph = _graph_nodes_map(client_b)
        assert pubkey_a not in b_graph
        assert {pubkey_p_init, pubkey_p_reconn, pubkey_p_restart}.issubset(b_graph)
        assert {pubkey_a, pubkey_p_init, pubkey_p_reconn, pubkey_p_restart}.issubset(
            _graph_nodes_map(client_a)
        )

    # TEST-MAP: PNA-06
    def test_quic_only_unreachable_announcement_does_not_ban_peer(self):
        """验证仅宣告当前被判不可达的 QUIC 地址节点不会在 30 秒内遭默认节点误封（fiber#1646 伴随）。

        拓扑：quic_q (仅宣告 /ip4/1.2.3.4/udp/8228/quic-v1) <- client_b (关闭私网，经 TCP 直连)

        1. 启动仅宣告 QUIC 地址的 quic_q，确认其自身 graph_nodes 仅包含该 QUIC 地址。
        2. 默认生产维护计时的零通道 client_b 通过 TCP 监听地址连接 quic_q。
        3. 确认主动同步完成且未收录 quic_q，连续观察 46 秒双端在线且零违规日志。
        """
        # 1. 启动仅宣告 QUIC 地址的 quic_q 并确认公告落库且不含 TCP 监听地址。
        quic_q = self._start_node(
            "quic-only-q",
            announce_listening_addr=False,
            announce_private_addr=True,
            announced_addrs=["/ip4/1.2.3.4/udp/8228/quic-v1"],
            announce_node_interval_seconds=1,
        )
        client_q = _rpc(quic_q)
        pubkey_q = client_q.node_info()["pubkey"]
        q_ann = _wait_own_announcement_persisted(quic_q, "quic_q")
        assert (
            len(q_ann["addresses"]) == 1 and "quic-v1" in q_ann["addresses"][0]
        ), q_ann

        # 2. 启动默认客户端 client_b，通过 quic_q 的 TCP 监听地址建立连接。
        client_b_node = self._start_node(
            "client-b",
            announce_listening_addr=False,
            announce_private_addr=False,
            announced_addrs=[],
            min_outbound_peers=0,
            gossip_store_maintenance_interval_ms=PROD_GOSSIP_STORE_MAINTENANCE_MS,
            gossip_network_maintenance_interval_ms=PROD_GOSSIP_NETWORK_MAINTENANCE_MS,
        )
        client_b = _rpc(client_b_node)
        client_b.connect_peer({"address": _listen_multiaddr(quic_q), "save": False})

        # 3. 确认同步完成且不收录 quic_q，连续观察 46 秒双端均在线且无违规告警。
        wait_for_result(
            "client_b 完成对 quic_q 的主动图同步",
            lambda: client_b.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        assert pubkey_q not in _graph_nodes_map(client_b)
        _observe_mutual_connection_without_violations(
            client_b_node,
            client_b,
            quic_q,
            client_q,
            duration_s=ANTI_BAN_OBSERVATION_SECONDS,
            context="PNA-06",
        )
        assert pubkey_q not in _graph_nodes_map(client_b)

    # TEST-MAP: PNA-07
    def test_active_channel_peer_not_silently_gossip_banned_and_payment_conserves_balance(
        self,
    ):
        """验证已有活跃通道的对端在主动与被动私网推送下不进入 10 分钟静默 gossip 封禁且付款守恒。

        拓扑：hub_a (仅私网) <== 300 CKB 私有通道 ==> client_b (关闭私网)，向 hub_a 注入 4 私网 + p_after

        1. hub_a 与 client_b 建连并开立 300 CKB 私有通道至双端 ChannelReady，记录初始余额。
        2. 向 hub_a 连续注入 4 个私网节点并断连重连一次以同时覆盖主动与被动私网同步，待通道恢复 enabled 后观察 46 秒。
        3. 向 hub_a 注入新公网哨兵 p_after，验证 client_b 正常收到（功能性证明未进入静默 gossip 封禁）。
        4. 由 client_b 向 hub_a 发起 10 CKB 付款，双端验证 Success/Paid、零在途 TLC 与精确余额守恒。
        """
        # 1. 启动 hub_a 与 client_b，建立 300 CKB 私有通道并记录双端初始余额。
        hub_a = self._start_node(
            "hub-a",
            account_private_key=self.account1_private_key,
            announce_listening_addr=True,
            announce_private_addr=True,
            announce_node_interval_seconds=1,
            gossip_active_sync_peers=16,
            auto_accept_channel_ckb_funding_amount=DEFAULT_MIN_DEPOSIT_CKB,
        )
        client_a = _rpc(hub_a)
        pubkey_a = client_a.node_info()["pubkey"]
        _wait_own_announcement_persisted(hub_a, "hub_a")

        client_b_node = self._start_node(
            "client-b",
            account_private_key=self.account2_private_key,
            announce_listening_addr=False,
            announce_private_addr=False,
            announced_addrs=[],
            min_outbound_peers=0,
        )
        client_b = _rpc(client_b_node)
        pubkey_b = client_b.node_info()["pubkey"]
        client_b.connect_peer({"address": _listen_multiaddr(hub_a), "save": False})
        wait_for_result(
            "client_b 完成初始主动图同步",
            lambda: client_b.node_info()["synced_to_graph"] is True,
            timeout=30,
        )

        funding_amount = 200 * CKB + DEFAULT_MIN_DEPOSIT_CKB
        client_b.open_channel(
            {
                "pubkey": pubkey_a,
                "funding_amount": hex(funding_amount),
                "public": False,
            }
        )
        channel_id = self.wait_for_channel_state(
            client_b, pubkey_a, "ChannelReady", timeout=90
        )
        self.wait_for_channel_state(
            client_a, pubkey_b, "ChannelReady", timeout=90, channel_id=channel_id
        )
        ch_a0 = get_channel(hub_a, channel_id)
        ch_b0 = get_channel(client_b_node, channel_id)
        a_local_0 = int(ch_a0["local_balance"], 16)
        b_local_0 = int(ch_b0["local_balance"], 16)

        # 2. 向 hub_a 注入 4 个私网节点并执行一次断连重连，待双端通道恢复 enabled 后观察 46 秒。
        for idx in range(1, 5):
            self._inject_node_into_hub(
                hub_a,
                f"priv-ch-e{idx}",
                announce_private_addr=True,
                announced_addrs=[f"/ip4/192.168.55.{idx}/tcp/1920{idx}"],
            )

        client_b.disconnect_peer({"pubkey": pubkey_a})
        wait_for_result(
            "有通道场景下双端完成断连",
            lambda: pubkey_a not in _peer_pubkeys(client_b)
            and pubkey_b not in _peer_pubkeys(client_a),
            timeout=20,
        )
        client_b.connect_peer({"address": _listen_multiaddr(hub_a), "save": False})
        wait_for_result(
            "有通道场景下双端完成重连与通道恢复 enabled",
            lambda: pubkey_a in _peer_pubkeys(client_b)
            and pubkey_b in _peer_pubkeys(client_a)
            and get_channel(client_b_node, channel_id)["state"]["state_name"]
            == "ChannelReady"
            and get_channel(client_b_node, channel_id).get("enabled") is True
            and get_channel(hub_a, channel_id)["state"]["state_name"] == "ChannelReady"
            and get_channel(hub_a, channel_id).get("enabled") is True,
            timeout=45,
        )
        _observe_mutual_connection_without_violations(
            client_b_node,
            client_b,
            hub_a,
            client_a,
            duration_s=ANTI_BAN_OBSERVATION_SECONDS,
            context="PNA-07",
        )

        # 3. 注入新公网哨兵 p_after，验证 client_b 正常收到以功能性证明 hub_a 未被静默封禁。
        pubkey_p_after = self._inject_node_into_hub(
            hub_a,
            "public-p-after",
            announce_private_addr=False,
            announced_addrs=["/ip4/4.2.2.1/tcp/8228"],
        )
        wait_for_result(
            "client_b 收到 p_after（证明 hub_a 未进入静默 gossip 封禁）",
            lambda: pubkey_p_after in _graph_nodes_map(client_b),
            timeout=30,
        )

        # 4. 由 client_b 向 hub_a 发起 10 CKB 付款，双端验证状态、零在途 TLC 与精确余额守恒。
        pay_amount = 10 * CKB
        invoice_res = client_a.new_invoice(
            {
                "amount": hex(pay_amount),
                "currency": "Fibd",
                "description": "pna07-active-channel-payment",
            }
        )
        pay_res = client_b.send_payment({"invoice": invoice_res["invoice_address"]})
        payment_hash = pay_res["payment_hash"]
        wait_for_result(
            "client_b 付款达到 Success 且 hub_a 发票达到 Paid",
            lambda: client_b.get_payment({"payment_hash": payment_hash})["status"]
            == "Success"
            and client_a.get_invoice({"payment_hash": payment_hash})["status"]
            == "Paid",
            timeout=45,
        )
        ch_a1 = get_channel(hub_a, channel_id)
        ch_b1 = get_channel(client_b_node, channel_id)
        assert ch_a1["state"]["state_name"] == "ChannelReady"
        assert ch_b1["state"]["state_name"] == "ChannelReady"
        assert int(ch_a1["local_balance"], 16) - a_local_0 == pay_amount
        assert b_local_0 - int(ch_b1["local_balance"], 16) == pay_amount
        assert int(ch_a1["remote_balance"], 16) == int(ch_b1["local_balance"], 16)
        assert int(ch_b1["remote_balance"], 16) == int(ch_a1["local_balance"], 16)
        assert int(ch_a1["offered_tlc_balance"], 16) == 0
        assert int(ch_a1["received_tlc_balance"], 16) == 0
        assert int(ch_b1["offered_tlc_balance"], 16) == 0
        assert int(ch_b1["received_tlc_balance"], 16) == 0
        _assert_no_gossip_violations(client_b_node, "PNA-07-final")


def _rpc(fiber):
    return FiberRPCClient(fiber.get_client().url, try_count=1, timeout=5)


def _peer_pubkeys(client):
    return {peer["pubkey"] for peer in client.list_peers()["peers"]}


def _graph_nodes_map(client):
    nodes = {}
    after = None
    while True:
        params = {"limit": hex(500)}
        if after is not None:
            params["after"] = after
        res = client.graph_nodes(params)
        batch = res.get("nodes", [])
        for node in batch:
            nodes[node["pubkey"]] = node
        if not batch or len(batch) < 500:
            break
        after = res.get("last_cursor")
        if not after:
            break
    return nodes


def _listen_multiaddr(fiber):
    info = _rpc(fiber).node_info()
    for addr in info.get("addresses", []):
        match = re.search(r"/p2p/([^/]+)$", addr)
        if match:
            return f"/ip4/127.0.0.1/tcp/{fiber.p2p_port}/p2p/{match.group(1)}"
    log_text = (Path(fiber.tmp_path) / "node.log").read_text(errors="replace")
    match = _PEER_ID_RE.search(log_text)
    if match:
        return f"/ip4/127.0.0.1/tcp/{fiber.p2p_port}/p2p/{match.group(1)}"
    raise AssertionError(
        f"无法从 node_info 或 node.log 解析节点 peer_id: {fiber.tmp_path}"
    )


def _wait_own_announcement_persisted(fiber, label, timeout=20):
    client = _rpc(fiber)
    pubkey = client.node_info()["pubkey"]
    return wait_for_result(
        f"{label} 自身 NodeAnnouncement 已持久化至 graph_nodes",
        lambda: _graph_nodes_map(client).get(pubkey),
        timeout=timeout,
    )


def _assert_no_gossip_violations(fiber, context):
    log_path = Path(fiber.tmp_path) / "node.log"
    if not log_path.is_file():
        return
    bad_lines = [
        line
        for line in log_path.read_text(errors="replace").splitlines()
        if "Malicious gossip peer found" in line
        or "PolicyRejectedMessage" in line
        or "Active sync response from peer" in line
    ]
    assert (
        not bad_lines
    ), f"[{context}] 节点 {fiber.tmp_path} 出现非预期 gossip 违规日志:\n" + "\n".join(
        bad_lines[:10]
    )


def _observe_mutual_connection_without_violations(
    observer_fiber,
    observer_client,
    peer_fiber,
    peer_client,
    *,
    duration_s,
    context,
    sample_interval_s=3.0,
):
    observer_pubkey = observer_client.node_info()["pubkey"]
    peer_pubkey = peer_client.node_info()["pubkey"]
    deadline = time.monotonic() + duration_s
    while True:
        assert peer_pubkey in _peer_pubkeys(
            observer_client
        ), f"[{context}] 观测窗内 {peer_pubkey} 从 observer list_peers 断开"
        assert observer_pubkey in _peer_pubkeys(
            peer_client
        ), f"[{context}] 观测窗内 {observer_pubkey} 从 peer list_peers 断开"
        _assert_no_gossip_violations(observer_fiber, context)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(sample_interval_s, remaining))


def _wait_tcp_port_bindable(port, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", int(port)))
                return
            except OSError:
                time.sleep(0.5)
    raise TimeoutError(f"TCP 端口 {port} 在 {timeout}s 内未释放")
