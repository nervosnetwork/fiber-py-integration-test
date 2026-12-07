# `node_info` 初始图同步状态用例

## 导读

PR #1781 让运维方通过 `node_info` 查询当前进程是否已经从至少一个对端完成初始主动图同步。原先响应没有 `synced_to_graph`，现在会明确返回 `null`、`false` 或 `true`。其中 `true` 只表示本次启动以来达到过该里程碑。

最值得补的是三个真实节点行为：保留数据目录重启后的状态、已建连但不会主动同步时的状态，以及关闭图同步时 JSON 中显式存在的 `null`。上游已用进程内测试覆盖常规的 `false → true`、单对端完成就绪、断连后保留 `true` 和关闭时的 `None`，另有启用状态的类型化 RPC 测试。集成基线的 `test_network_sync_status` 是跳过的空用例，现有图同步测试验证对端退出后名额被释放。 [需求 #1594](https://github.com/nervosnetwork/fiber/issues/1594) · [PR #1781](https://github.com/nervosnetwork/fiber/pull/1781) · [上游网络测试](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lib/src/fiber/tests/network.rs#L1499-L1543) · [上游 RPC 测试](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lib/src/fiber/tests/rpc.rs#L590-L625) · [集成基线的 `node_info` 测试](../test_cases/fiber/devnet/node_info/test_node_info.py#L148) · [现有对端名额测试](../test_cases/fiber/devnet/graph_nodes/test_pr1441_active_sync_budget.py)

精准构造主动同步中止和迟到完成消息需要控制 P2P 消息时序，本批在公开接口层覆盖可重复构造的状态。基线为集成测试 `v0.11.0` 的 `0fe3dd7dc9e5a5c5e306f129dd5184b84a737db8`，验收目标为 Fiber `v0.11.0-rc2` 的 `b6f722f5a5459f56bc253547a713de69e4443b02`。 [集成测试基线](https://github.com/nervosnetwork/fiber-py-integration-test/tree/0fe3dd7dc9e5a5c5e306f129dd5184b84a737db8) · [Fiber RC2](https://github.com/nervosnetwork/fiber/releases/tag/v0.11.0-rc2)

## 需要你决定

无。

## 用例

在本地 devnet 用正式 FNN 和公开 JSON-RPC 验收。A 是独立启动的受测节点，B 是本地测试对端，C 只在重启场景中提供一条可识别的历史节点公告。连接断言按公钥核对。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `GRAPH-SYNC-01` | - [x] A 只与 B 同步并达到 `true` 后停机。让 B 收录新节点 C 的公告，停掉 B 和 C，再保留数据目录启动 A，最后恢复 B 并重连。 | A 在零对端时返回 `false`。只重连 B 后，A 可从 `graph_nodes` 查到此前缺少的 C 公告，且 `synced_to_graph` 返回 `true`。 | 重启后沿用上次进程的就绪状态，或本次重新同步后仍未就绪。 | P0 |
| `GRAPH-SYNC-02` | - [x] A 以默认主动同步目标启动，只接入关闭图同步的 B，由 B 发起连接。双向确认建连后，在 A 持续查询 `node_info`。 | 3 秒观察窗口内 B 始终在 A 的对端列表中，且 `synced_to_graph` 每次都是 JSON 布尔值 `false`。 | 普通 P2P 建连被误报为主动图同步已完成。 | P1 |
| `GRAPH-SYNC-03` | - [x] 在本地 devnet 以 `sync_network_graph=false` 启动 A，RPC 就绪后查询 `node_info`。 | JSON 对象包含 `synced_to_graph` 键，值为 `null`。 | 关闭图同步时遗漏字段，或返回会被调用方解读为同步状态的布尔值。 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- `node_info` 初始图同步状态
  - 图同步开启
    - 同一数据目录更换进程，隔离对端后重置并在本次完成后置位：GRAPH-SYNC-01 [primary] -> SPEC-01
    - 对端在线，唯一对端关闭图同步：GRAPH-SYNC-02 [primary] -> SPEC-01
    - 中止与迟到完成消息：[not_applicable] — 不符合用例偏好：精确触发需要控制 P2P 消息先后顺序。
  - 图同步关闭
    - 对外返回显式 `null`：GRAPH-SYNC-03 [primary] -> SPEC-02
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：启用时按当前进程报告首次主动同步

- Condition: `sync_network_graph` 开启。
- Expected: 当前进程至少与一个对端完成主动同步前为 `false`，完成后为 `true`，持续至当前进程退出。启动新进程后按新进程的完成状态判断。
- Observable: `node_info` 的 `synced_to_graph` 布尔值。`list_peers` 单独证明连接前提。
- Basis: [需求 #1594 对两个布尔值和进程生命周期的定义](https://github.com/nervosnetwork/fiber/issues/1594)。
- Source: explicit
- Testing: required

### SPEC-02：关闭时返回显式空值

- Condition: `sync_network_graph=false`。
- Expected: `node_info` 返回 `synced_to_graph: null`。
- Observable: JSON 对象的键存在且值为 `null`。
- Basis: [需求 #1594 对空值的定义](https://github.com/nervosnetwork/fiber/issues/1594) · [RC2 `node_info` RPC 文档](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lib/src/rpc/README.md#L771-L772)。
- Source: explicit
- Testing: required

## 验证设计

- 真实入口与判据。通过现有 `FiberRPCClient.node_info()` 取新响应，用字典下标和 Python `is True`、`is False`、`is None` 区分字段缺失、布尔值和 JSON `null`。预期由需求和运维操作决定。`list_peers` 另行确认连接条件。查询客户端设为单次尝试并限制单次请求耗时，按单调时钟控制轮询截止时间。用临时连接参数 `save: false` 直接发起连接 RPC，再显式确认所需对端已连接。 [RPC 客户端](../framework/fiber_rpc.py#L16) · [连接 RPC](../framework/fiber_rpc.py#L147)
- `GRAPH-SYNC-01` 复用 `test_change_node_info` 已连接的 A、B 和 A 修改配置后的同一次原目录重启。A 停机期间单独启动 C，确认 B 收录 C 的公告后停止 C、B。A、B 重启时关闭自动出站连线和出站被动同步，保留默认主动同步目标数。A 在零对端时须返回 `false`，且 `graph_nodes` 无 C。恢复 B 后确认它仍有 C 公告，手动接回 B，再观察 A 获得 C 公告且状态变为 `true`。原节点公告字段仍在 A、B 各自的图视图中按公钥核对。用例内启动、建连和等待目标状态各限 30 秒，停止过程沿用框架上限。 [原有重启用例](../test_cases/fiber/devnet/graph_nodes/test_graph_nodes.py#L127)
- `GRAPH-SYNC-02` 和 `GRAPH-SYNC-03` 共享一次启动和连接。A 使用默认配置，B 以 `sync_network_graph=false` 启动。B 的首个 `node_info` 响应以字典下标断言键存在且值为 `null`，覆盖 03。随后由 B 连接 A，双方各自用 `list_peers` 确认对方。约每 0.5 秒采样 A，连续观察 3 秒，每次确认 A 只连着 B 且返回 `false`，覆盖 02。RPC 就绪和连接各限 30 秒。 [RC2 协议启用条件](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lib/src/fiber/network.rs#L10517-L10560) · [RC2 公共配置](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lib/src/fiber/config.rs#L343-L350)
- 测试沿用 `graph_nodes` 的 devnet 集成入口。以上时限是测试预算，公共 CKB fixture 启停另计。 [测试文件](../test_cases/fiber/devnet/graph_nodes/test_graph_nodes.py) · [Makefile](../Makefile#L67) · [现有 CI 分组](../.github/workflows/fiber.yml#L221)
