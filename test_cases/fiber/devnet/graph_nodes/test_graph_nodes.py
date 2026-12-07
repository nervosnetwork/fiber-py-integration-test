import time

import pytest

from framework.basic_fiber import FiberTest
from framework.fiber_rpc import FiberRPCClient
from framework.helper.fiber_ops import wait_for_result
from framework.util import generate_account_privakey


class TestGraphNodes(FiberTest):
    """

    1. add nodes

    2. remove nodes
        todo
    3.  更新

    3. 测试迭代
    """

    # @pytest.mark.skip("todo 待确定")
    def test_add_nodes(self):
        """
        add nodes
        """
        # add nodes
        current_fiber = self.start_new_fiber(generate_account_privakey())
        for i in range(10):
            new_fiber = self.start_new_fiber(generate_account_privakey())
            current_fiber.connect_peer(new_fiber)
            current_fiber = new_fiber
        time.sleep(1)
        current_fiber.connect_peer(self.fiber1)

        current_fiber1 = self.start_new_fiber(generate_account_privakey())
        current_fiber1.connect_peer(self.fiber2)
        current_fiber2 = self.start_new_fiber(generate_account_privakey())
        current_fiber2.connect_peer(current_fiber)
        # Wait for every node to learn the full topology before comparing pages.
        expected_pubkeys = {fiber.get_pubkey() for fiber in self.fibers}
        assert len(expected_pubkeys) == 15
        deadline = time.monotonic() + 60
        while True:
            nodes_by_fiber = [
                fiber.get_client().graph_nodes()["nodes"] for fiber in self.fibers
            ]
            if all(
                len(nodes) == 15
                and {node["pubkey"] for node in nodes} == expected_pubkeys
                for nodes in nodes_by_fiber
            ):
                break
            if time.monotonic() >= deadline:
                counts = [len(nodes) for nodes in nodes_by_fiber]
                missing = {
                    index: sorted(expected_pubkeys - {node["pubkey"] for node in nodes})
                    for index, nodes in enumerate(nodes_by_fiber)
                    if {node["pubkey"] for node in nodes} != expected_pubkeys
                }
                pytest.fail(
                    f"graph_nodes did not converge: counts={counts}, missing={missing}"
                )
            time.sleep(1)
        # 测试迭代
        idx = 0

        for fiber in self.fibers:
            graph_nodes = fiber.get_client().graph_nodes()
            print(
                f"idx:{idx}, current:{len(graph_nodes['nodes'])}",
                len(graph_nodes["nodes"]),
            )
            idx += 1
            graph_nodes = get_graph_nodes(fiber, 3)
            total_graph_nodes = fiber.get_client().graph_nodes()
            assert len(graph_nodes) == len(total_graph_nodes["nodes"])
            assert graph_nodes == total_graph_nodes["nodes"]
            graph_nodes = get_graph_nodes(fiber, 1)
            assert len(graph_nodes) == len(total_graph_nodes["nodes"])
            assert graph_nodes == total_graph_nodes["nodes"]
            graph_nodes = get_graph_nodes(fiber, 10)
            assert len(graph_nodes) == len(total_graph_nodes["nodes"])
            assert graph_nodes == total_graph_nodes["nodes"]
            graph_nodes = get_graph_nodes(fiber, 25)
            assert len(graph_nodes) == len(total_graph_nodes["nodes"])
            assert graph_nodes == total_graph_nodes["nodes"]
            graph_nodes = get_graph_nodes(fiber, 1000)
            assert len(graph_nodes) == len(total_graph_nodes["nodes"])
            assert graph_nodes == total_graph_nodes["nodes"]

    def test_node_info(self):
        graph_nodes = self.fiber1.get_client().graph_nodes()
        print(graph_nodes)
        node_info = self.fiber1.get_client().node_info()
        if graph_nodes["nodes"][0]["pubkey"] != node_info["pubkey"]:
            graph_nodes["nodes"].reverse()
        for i in range(len(graph_nodes["nodes"])):
            node = graph_nodes["nodes"][i]
            node_info = self.fibers[i].get_client().node_info()
            # alias
            # assert node['alias'] == node_info['node_name']
            # assert node["alias"] == ""
            # addresses
            assert node["addresses"] == node_info["addresses"]
            # node_id
            assert node["pubkey"] == node_info["pubkey"]
            # timestamp
            assert int(node["timestamp"], 16) <= int(time.time() * 1000)
            # chain_hash
            assert node["chain_hash"] == node_info["chain_hash"]
            # auto_accept_min_ckb_funding_amount
            assert (
                node["auto_accept_min_ckb_funding_amount"]
                == node_info["open_channel_auto_accept_min_ckb_funding_amount"]
            )
            # udt_cfg_infos
            assert node["udt_cfg_infos"] == node_info["udt_cfg_infos"]

            # features
            assert (
                node["features"] == node_info["features"]
            ), f"node:{node}, node_info:{node_info}"

    # TEST-MAP: GRAPH-SYNC-01
    def test_change_node_info(self):
        """复用配置变更和重启过程验证 Fiber PR #1781 的图同步状态。

        1. 确认 A 只连着 B 且已同步，然后停止 A。
        2. 让 B 收录新节点 C 的公告，然后停止 C 和 B。
        3. 修改 A 的配置并保留数据目录启动，检查零对端、无 C 公告和 false。
        4. 恢复 B 并重新连接，检查 A 收到 C 的历史公告且状态变回 true。
        5. 在 A 和 B 的图视图中核对原有两节点的公告字段。
        """

        # 1. 复用框架已连接的 A、B，确认 A 首次同步完成后停机。
        fiber_a, fiber_b = self.fiber1, self.fiber2
        client_a = FiberRPCClient(fiber_a.get_client().url, try_count=1, timeout=2)
        client_b = FiberRPCClient(fiber_b.get_client().url, try_count=1, timeout=2)
        pubkey_a = client_a.node_info()["pubkey"]
        info_b = client_b.node_info()
        pubkey_b = info_b["pubkey"]
        address_b = info_b["addresses"][0]

        assert peer_pubkeys(client_a) == {pubkey_b}
        wait_for_result(
            "A 首次完成主动图同步",
            lambda: client_a.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        fiber_a.stop()

        # 2. B 在 A 停机期间收录 C 的公告，然后停止 C 和 B。
        fiber_c = self.start_new_fiber(generate_account_privakey(), startup_timeout=30)
        client_c = FiberRPCClient(fiber_c.get_client().url, try_count=1, timeout=2)
        info_c = client_c.node_info()
        pubkey_c = info_c["pubkey"]
        client_b.connect_peer({"address": info_c["addresses"][0], "save": False})
        wait_for_result(
            "B 只连接 C", lambda: peer_pubkeys(client_b) == {pubkey_c}, timeout=30
        )
        wait_for_result(
            "B 收录 C 的公告", lambda: pubkey_c in graph_pubkeys(client_b), timeout=30
        )
        fiber_c.stop()
        fiber_b.stop()

        # 3. 沿用原有配置变更，保留数据目录启动 A 并检查初始状态。
        # 由测试显式重连并等待主动同步从 B 获取历史公告。
        restart_env = {
            "FIBER_MIN_OUTBOUND_PEERS": "0",
            "FIBER_GOSSIP_NETWORK_NUM_TARGETED_OUTBOUND_PASSIVE_SYNCING_PEERS": "0",
        }
        fiber_a.extra_env.update(restart_env)
        fiber_b.extra_env.update(restart_env)
        fiber_a.prepare({"fiber_auto_accept_amount": "100000001"})
        fiber_a.start(fnn_log_level=self.fnn_log_level, timeout=30)
        restarted_info = client_a.node_info()
        assert restarted_info["pubkey"] == pubkey_a
        assert not peer_pubkeys(client_a)
        assert pubkey_c not in graph_pubkeys(client_a)
        assert restarted_info["synced_to_graph"] is False

        # 4. 只恢复并接入 B，检查 A 收到 C 的公告且重新达到 true。
        fiber_b.start(fnn_log_level=self.fnn_log_level, timeout=30)
        wait_for_result(
            "B 重启后仍保有 C 的公告",
            lambda: pubkey_c in graph_pubkeys(client_b),
            timeout=30,
        )
        client_a.connect_peer({"address": address_b, "save": False})
        wait_for_result(
            "A 重启后只连接 B", lambda: peer_pubkeys(client_a) == {pubkey_b}, timeout=30
        )
        wait_for_result(
            "A 从 B 收录 C 的历史公告",
            lambda: pubkey_c in graph_pubkeys(client_a),
            timeout=30,
        )
        wait_for_result(
            "A 在本次进程中完成主动图同步",
            lambda: client_a.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        assert peer_pubkeys(client_a) == {pubkey_b}

        # 5. 在两个图视图中按公钥核对 A、B 原有的公告字段。
        info_by_pubkey = {
            pubkey_a: client_a.node_info(),
            pubkey_b: client_b.node_info(),
        }
        udt_configs = {
            pubkey: info["udt_cfg_infos"] for pubkey, info in info_by_pubkey.items()
        }
        for client in (client_a, client_b):
            nodes = wait_for_result(
                "图视图包含 A、B 的当前 UDT 配置",
                lambda: graph_nodes_with_udt_configs(client, udt_configs),
                timeout=30,
            )
            for pubkey, node_info in info_by_pubkey.items():
                node = nodes[pubkey]
                assert node["addresses"] == node_info["addresses"]
                assert int(node["timestamp"], 16) <= int(time.time() * 1000)
                assert node["chain_hash"] == node_info["chain_hash"]
                assert (
                    node["auto_accept_min_ckb_funding_amount"]
                    == node_info["open_channel_auto_accept_min_ckb_funding_amount"]
                )
                assert node["udt_cfg_infos"] == node_info["udt_cfg_infos"]

    # TEST-MAP: GRAPH-SYNC-02
    # TEST-MAP: GRAPH-SYNC-03
    def test_graph_sync_status_with_disabled_peer(self):
        """
        1. 以默认配置启动 A，关闭 B 的图同步并检查 B 返回显式 null。
        2. 由 B 连接 A，在两端确认对方已连接。
        3. 连续观察 3 秒，确认 A 只与 B 连接且同步状态一直为 false。
        """

        # 1. 启动 A、B 并核对初始状态，B 的响应必须包含显式 null。
        fiber_a = self.start_new_fiber(generate_account_privakey(), startup_timeout=30)
        fiber_b = self.start_new_fiber(
            generate_account_privakey(),
            env={"FIBER_SYNC_NETWORK_GRAPH": "false"},
            startup_timeout=30,
        )
        client_a = FiberRPCClient(fiber_a.get_client().url, try_count=1, timeout=2)
        client_b = FiberRPCClient(fiber_b.get_client().url, try_count=1, timeout=2)
        info_a = client_a.node_info()
        info_b = client_b.node_info()
        assert info_a["synced_to_graph"] is False
        assert info_b["synced_to_graph"] is None

        # 2. 由 B 发起连接，两端都必须查到对方。
        pubkey_a = info_a["pubkey"]
        pubkey_b = info_b["pubkey"]
        client_b.connect_peer({"address": info_a["addresses"][0], "save": False})
        wait_for_result(
            "A 和 B 互相出现在对端列表中",
            lambda: peer_pubkeys(client_a) == {pubkey_b}
            and peer_pubkeys(client_b) == {pubkey_a},
            timeout=30,
        )

        # 3. 持续采样，确认 A 只连接 B 并保持 false。
        deadline = time.monotonic() + 3
        while True:
            assert peer_pubkeys(client_a) == {pubkey_b}
            assert client_a.node_info()["synced_to_graph"] is False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.5, remaining))


def peer_pubkeys(client):
    return {peer["pubkey"] for peer in client.list_peers()["peers"]}


def graph_pubkeys(client):
    return {node["pubkey"] for node in client.graph_nodes()["nodes"]}


def graph_nodes_with_udt_configs(client, expected_udt_configs):
    nodes = {node["pubkey"]: node for node in client.graph_nodes()["nodes"]}
    observed_udt_configs = {
        pubkey: node["udt_cfg_infos"]
        for pubkey, node in nodes.items()
        if pubkey in expected_udt_configs
    }
    if observed_udt_configs == expected_udt_configs:
        return nodes
    return None


def get_graph_nodes(fiber, page_size):
    after = None
    graph_nodes_ret = []
    while True:
        graph_nodes = fiber.get_client().graph_nodes(
            {"limit": hex(page_size), "after": after}
        )
        if len(graph_nodes["nodes"]) == 0:
            return graph_nodes_ret
        assert len(graph_nodes["nodes"]) <= page_size
        graph_nodes_ret.extend(graph_nodes["nodes"])
        after = graph_nodes["last_cursor"]
