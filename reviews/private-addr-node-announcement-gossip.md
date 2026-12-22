# 私网地址节点公告（Private-Address NodeAnnouncement）Gossip 同步与防误封用例

## 导读

- **这个改动要做什么**：修复节点在默认不接收私网地址时，收到对端发来的仅含私网或不可达地址的节点公告后反复重拉并误封对端的问题，同时避免私网公告成为无惩罚的重复验签入口。
- **行为变化**：
  - **改动前**（`v0.10.1`、`v0.11.0-rc2` 及 [nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) 父提交 `5a890875` 之前版本，含 native 与 wasm32）：默认关闭私网地址接收时，收到仅含私网或不可达地址（如 `127.0.0.1`、局域网地址或当前被判不可达的 QUIC 地址）的节点公告会返回通用处理错误，触发 25 分违规惩罚并中止主动同步且不推进游标；随后每 10 秒向同一对端重新拉取同一公告，约 30 秒（4 轮累计 100 分）即将无通道对端踢断并封禁 10 分钟，图同步永远无法完成。
  - **改动后**（[nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) 及后续版本，含 native 与 wasm32）：本地策略忽略合法的私网节点公告，不再计入恶意违规分；主动同步先校验前置字段、消息体积与签名，合法则不落库、不转播但正常推进同步游标，使后续公网公告与正常同步继续推进；被动推送直接忽略私网公告且不做签名校验；主动同步对已验签私网公告按完整签名载荷摘要维护有界缓存（上限 4096），并对单对端单维护窗口的未缓存验签数按 2000 限额执行无惩罚延后，在维护周期刷新后恢复。
- **最怕出什么问题**：默认配置节点连接本地/局域网私网对端约 30 秒后仍掉线或无法建通道；忽略私网公告导致同步游标停滞、阻断时间戳在其后的公网节点同步；被忽略的私网公告被意外存入本地图或转播给第三方节点；含公网地址的混合公告被整条误丢；开启私网地址接收发生回归；已有通道的对端被静默纳入 10 分钟 gossip 封禁而丢弃后续合法同步消息；伪造签名、超大体积或篡改签名的私网公告绕过校验推进游标或逃避封禁；超出验签预算误封诚实对端或无法恢复。
- **能测到什么**：在真实构建的 `fnn` 节点与本地 CKB devnet 上，仅通过公开配置、JSON-RPC（`connect_peer`、`disconnect_peer`、`list_peers`、`node_info`、`graph_nodes`、`open_channel`、`list_channels`、`new_invoice`、`get_invoice`、`send_payment`、`get_payment`）、断连重连/重启运维操作及节点日志，双端验证主动同步防误封与建通道、不落库不转播、公网公告传播不阻塞、连续被动推送、混合地址接收与私网开关回归、断连重连与同目录重启、仅宣告不可达 QUIC 地址伴随场景以及带活跃通道的非静默封禁与付款守恒。
- **测不到的（含集成无法覆盖项分流跟进）**：
  - 缺失签名、篡改签名或篡改非签名字段（含与已缓存合法公告共用相同节点与时间戳游标）的主动同步私网公告拒绝（纯内部协议帧校验，真实未修改 `fnn` 不构造伪造签名帧；[nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) 内部单测已覆盖缺失签名与篡改签名同游标，非签名字段篡改已在上游 PR Conversation 提醒补测）。
  - 超大私网公告的尺寸优先校验顺序及同页重复旧版超大私网公告拒绝（纯内部校验，真实 `fnn` 发布前即拦截超限公告；[nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) 已覆盖被动/主动超限与坏签排序，同页重复旧版超大私网公告已在上游 PR Conversation 提醒补测）。
  - 被动推送精确 0 次验签、主动同批/跨批 1 次验签缓存、单对端 2000 未缓存验签预算（含待处理积压联合计数、坏签扣预算、超限后缓存命中仍推进、跨对端隔离）与维护周期重置、以及 4096 FIFO 缓存驱逐边界（纯内部状态与计数观测；核心路径已由 [nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) 覆盖，联合计数/跨对端隔离/4096 驱逐及超预算边界活锁已通过 [nervosnetwork/fiber#1903](https://github.com/nervosnetwork/fiber/issues/1903) 与上游 PR Conversation 跟进）。
  - 错误链哈希、超前时间戳、不匹配 `/p2p` PeerId、空地址列表公告、公网节点后续发私网公告不覆盖既有公网记录、拒绝指标原因字符串及内存图结构对混合公告的私网地址剥离（`graph_nodes` RPC 按持久化 store 返回原始签名公告属既有设计，其余为纯内部校验，均已在上游 PR Conversation 同步单测补充建议）。

依据：[nervosnetwork/fiber#1879](https://github.com/nervosnetwork/fiber/issues/1879) · [nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888)（head `1d631bcd90b7f908ddcdeea2c48be6e9ca3769bf`，base `5a8908755b2c7f2aa43b1f18c2286333f1ea4805`） · [nervosnetwork/fiber#1646](https://github.com/nervosnetwork/fiber/issues/1646) · [nervosnetwork/fiber#1903](https://github.com/nervosnetwork/fiber/issues/1903) · `crates/fiber-lib/src/fiber/gossip.rs`、`crates/fiber-lib/src/fiber/graph.rs`、`crates/fiber-lib/src/fiber/network.rs`、`crates/fiber-lib/src/fiber/config.rs`、`crates/fiber-lib/src/utils/mod.rs`。

## 需要你决定

无。所有功能预期均来自 [nervosnetwork/fiber#1879](https://github.com/nervosnetwork/fiber/issues/1879) 与 [nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) 明确规范，且已完成 `old-fails / new-passes` 实节点对照验证。

## 用例

### 公共约定

- **环境与角色**：本地隔离 CKB devnet + `FiberConfigPath.CURRENT_DEV` 真实节点，全部通过框架配置与公开环境变量驱动，不依赖外部必填环境变量或私有测试钩子。
  - **公告持久化前置条件**：`fnn` 启动时仅将自身公告写入内存 `NetworkGraph`，不会立即落库至 gossip `store`。所有作为公告源的节点均配置 `FIBER_ANNOUNCE_NODE_INTERVAL_SECONDS=1`，在目标节点发起 `connect_peer` 前先轮询其自身 `graph_nodes()` 确认公告已持久化。
  - **出站隔离**：被测客户端 `client_b` 统一配置 `FIBER_MIN_OUTBOUND_PEERS=0`、`FIBER_ANNOUNCE_LISTENING_ADDR=false`、`fiber_announce_private_addr=False`；重启场景使用 `connect_peer(..., save=False)` 避免自动重连干扰重启初态断言。
  - `hub_a`（私网 Hub）：`announce_listening_addr=true`、`fiber_announce_private_addr=True`，监听 `127.0.0.1:<port>`，发布仅含 `127.0.0.1` 的节点公告。
  - `client_b`（默认客户端）：`fiber_announce_private_addr=False`、`FIBER_ANNOUNCE_LISTENING_ADDR=false`、零通道起步（`PNA-07` 除外）。
  - `public_p` / `p_pre` / `p2` / `p_reconnect` / `p_restart` / `p_after`（公网哨兵节点）：`fiber_announce_private_addr=False`、`FIBER_ANNOUNCE_LISTENING_ADDR=false`，通过 `fiber_announced_addrs` 宣告可达公网 IPv4 或 `/dns4/...` 地址，连入 `hub_a` 使其公告进入 `hub_a` 的持久化存储。
  - `observer_d`（第三方私网观察节点）：`fiber_announce_private_addr=True`、`FIBER_MIN_OUTBOUND_PEERS=0`，仅连接 `client_b` 不连接 `hub_a`，验证 `client_b` 未落库也未转播 `hub_a` 的私网公告。
- **双端验证与判定方式**：通过 `FiberRPCClient` 分别独立查询操作方与对端的 `node_info()`、`list_peers()`、`graph_nodes()`、`list_channels()`、`get_invoice()`、`get_payment()`，并核对 `client_b` 节点日志中无 `Malicious gossip peer found`、`PolicyRejectedMessage` 或 `Active sync response from peer ... rejected`。
- **计时与等待预算**：编译期写死 `ACTIVE_SYNC_FAILURE_RETRY_DELAY = 10s` 与默认 100 分封禁阈值（4 轮 × 25 分 ≈ 30–35s）。`PNA-01`、`PNA-05`、`PNA-06` 与 `PNA-07` 的防误封存活观测窗均为 **46 秒**（跨越 ≥4 轮 10s 重试周期）；`PNA-01`、`PNA-05`、`PNA-06` 显式将 `client_b` 维护间隔设为生产默认值 `20000ms / 60000ms`，`PNA-03` 与 `PNA-07` 沿用 devnet 缩短维护间隔（`1000ms`）并将 `hub_a` 主动同步上限设为 `16` 以稳定覆盖连续被动推送路径。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `PNA-01` | - [x] `hub_a` 已将仅含 `127.0.0.1` 的节点公告持久化至自身 `graph_nodes()`；零通道默认客户端 `client_b`（`announce_private_addr=false`，默认 `20s/60s` 维护计时）连接 `hub_a` 并持续观察 46 秒，随后由 `client_b` 向 `hub_a` 发起 `open_channel`（300 CKB，私有通道；单条耗时约 55–65 秒） | `client_b` 的 `synced_to_graph` 变为 `true`，`client_b.graph_nodes()` 不含 `hub_a`，46 秒内双端 `list_peers()` 始终互相在线且 `client_b` 日志无违规告警、`hub_a.graph_nodes()` 仍保留自身私网公告；随后双端 `list_channels()` 均进入 `ChannelReady` 且初始余额一致 | 复现 [nervosnetwork/fiber#1879](https://github.com/nervosnetwork/fiber/issues/1879) 核心缺陷：默认节点约 30 秒后误封私网对端导致断连与无法建通道 | P0 |
| `PNA-02` | - [x] `hub_a` 持久化自身私网公告后再收录公网节点 `public_p`（严格满足 `public_p.timestamp > hub_a.timestamp`）；`client_b`（`announce_private_addr=false`）连接 `hub_a` 同步后，第三方节点 `observer_d`（`announce_private_addr=true`）仅连接 `client_b` 同步图数据（单条耗时约 15–25 秒） | `client_b` 与 `observer_d` 的 `synced_to_graph` 均为 `true`；`client_b.graph_nodes()` 与 `observer_d.graph_nodes()` 均包含 `public_p`（含其公网地址）且均不包含 `hub_a`；三端 `list_peers()` 保持对应连接且 `client_b` 无违规告警 | 忽略私网公告时未能推进同步游标阻断后续公网公告，或误将私网公告落库并转播给第三方节点 | P0 |
| `PNA-03` | - [x] 在 `1s` 维护周期与 `hub_a` 主动同步上限 `16` 配置下，`client_b`（`announce_private_addr=false`）完成与 `hub_a` 的主动同步后先通过公网哨兵 `p_pre` 确认 `hub_a -> client_b` 被动订阅生效；再依次接入 5 个仅宣告私网地址的节点 `E1..E5`（覆盖 `127.0.0.1`、`10.x`、`192.168.x`）并确认全部进入 `hub_a.graph_nodes()`，最后接入公网哨兵 `p2` 并继续观察 15 秒（单条耗时约 35–50 秒） | `hub_a.graph_nodes()` 收录 `p_pre`、`E1..E5` 与 `p2`；`client_b.graph_nodes()` 收到 `p_pre` 与 `p2` 且不包含 `hub_a` 与 `E1..E5`；双端 `list_peers()` 始终保持互相在线，`client_b` 日志无任何违规告警 | 被动推送路径（`SaveMessages`）误对私网公告计违规分，连续推送 4 条以上触发对端误封 | P0 |
| `PNA-04` | - [x] 混合地址节点 `mixed_m`（`announce_private_addr=true`）同时宣告 `127.0.0.1` 与 `/dns4/mixed-node.example/tcp/8228` 并持久化；分别让默认节点 `default_b`（`announce_private_addr=false`）与开启私网节点 `private_enabled_b2`（`announce_private_addr=true`）同步 `mixed_m`，同时让 `private_enabled_b2` 同步仅含 `127.0.0.1` 的 `priv_a`（单条耗时约 15–25 秒） | `default_b` 正常收录 `mixed_m`（`synced_to_graph == true`，`graph_nodes()` 含其原始签名地址，双端 `list_peers()` 在线且无违规日志）；`private_enabled_b2` 正常收录 `mixed_m` 与仅私网节点 `priv_a`（含 `127.0.0.1`）且连接正常 | 含公网地址的混合公告被私网过滤器整条误丢，或开启 `announce_private_addr=true` 出现回归 | P1 |
| `PNA-05` | - [x] 基于 `hub_a`（含自身私网公告与公网 `p_init`）与默认维护计时 `client_b`（`save=false`）：第一阶段 `disconnect_peer(hub_a)` 后向 `hub_a` 注入新公网哨兵 `p_reconnect`，再重连观察 46 秒；第二阶段停 `client_b`、向 `hub_a` 注入 `p_restart`，保留原数据目录重启 `client_b` 后先验证零对端且 `synced_to_graph == false`，再手动重连观察 46 秒（单条耗时约 110–125 秒） | 断连阶段双端 `list_peers()` 均清空；重连后 `client_b.graph_nodes()` 新增 `p_reconnect`；重启后 `client_b` 零对端时 `synced_to_graph == false`，重连后变为 `true` 并新增 `p_restart`；两阶段 46 秒内双端持续在线、零违规日志，`client_b.graph_nodes()` 始终不含 `hub_a` 且完整保留 3 个公网哨兵 | 断连重连或同目录重启重置游标后重拉同一私网公告触发二次误封或同步停滞 | P1 |
| `PNA-06` | - [x] 节点 `quic_q`（`announce_listening_addr=false, announce_private_addr=true`，TCP 监听 `127.0.0.1`、`announced_addrs` 仅配 `/ip4/1.2.3.4/udp/8228/quic-v1`）已持久化公告且自身 `graph_nodes()` 仅含该 QUIC 地址；零通道 `client_b`（`announce_private_addr=false`，默认维护计时）经 TCP 地址连接 `quic_q` 并观察 46 秒（单条耗时约 50–55 秒） | `client_b` 的 `synced_to_graph` 变为 `true`，`client_b.graph_nodes()` 不含 `quic_q`，46 秒内双端 `list_peers()` 始终保持互相在线且 `client_b` 日志无违规告警 | [nervosnetwork/fiber#1646](https://github.com/nervosnetwork/fiber/issues/1646) 修复前，仅宣告 QUIC 地址的节点被判不可达而在 30 秒内遭默认节点误封 | P1 |
| `PNA-07` | - [x] 私网 `hub_a` 与默认客户端 `client_b` 建立真实通道（300 CKB，私有通道）达到 `ChannelReady` 后，向 `hub_a` 连续注入 4 个私网节点并让 `client_b` 断连重连以同时覆盖主动与被动私网同步且跨越 46 秒观测窗；随后向 `hub_a` 注入新公网哨兵 `p_after`，并由 `client_b` 向 `hub_a` 发起一笔 10 CKB 付款（单条耗时约 70–85 秒） | 双端通道重连后均恢复 `ChannelReady` 且 `enabled=true`，46 秒内持续在线零违规日志，`client_b.graph_nodes()` 收到 `p_after`（功能性证明 `hub_a` 未进入 10 分钟静默 gossip 封禁）；付款双端达到 `Success / Paid`，无残留 TLC，双端通道余额变动精确为 `+10 CKB / -10 CKB` | 有通道对端虽不被立即踢断，但误入 10 分钟 gossip 封禁后会静默丢弃后续合法同步消息 | P2 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 私网地址 `NodeAnnouncement` Gossip 处理（`announce_private_addr = false`）
  - 主动同步忽略合法私网公告、推进游标与防误封
    - 零通道直连私网 Hub 持续存活 >45s 并可后续开通道：PNA-01 [primary] -> SPEC-01
    - 混合序列（`public_p.timestamp > hub_a.timestamp`）跨过私网公告同步公网节点且不落库不转播给第三方：PNA-02 [primary] -> SPEC-01
    - 断连重连与同目录重启后游标恢复并继续同步新公网哨兵且无二次误封：PNA-05 [primary] -> SPEC-01
    - 仅宣告不可达 QUIC 地址节点主动同步不误封（[nervosnetwork/fiber#1646](https://github.com/nervosnetwork/fiber/issues/1646) 伴随路径）：PNA-06 [primary] -> SPEC-01
    - 已有活跃通道对端经主动/被动私网推送后不进入静默 10 分钟 gossip 封禁且付款守恒：PNA-07 [primary] -> SPEC-01, SPEC-02
    - 合法空地址列表 `addresses: []` 公告主动同步忽略并推进游标、公网节点后续发私网公告不覆盖既有公网记录：[not_applicable] — 不符合用例偏好（纯内部实现，真实未改造 `fnn` 不发布空地址公告；已在 [nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) PR Conversation 跟进建议补充上游单测）（SPEC-01）
  - 被动推送忽略私网公告且不惩罚、不验签
    - 被动订阅生效后连续收到 5 条不同私网段被动推送公告不惩罚且后续公网推送正常：PNA-03 [primary] -> SPEC-02
    - 被动推送重复拷贝精确 0 次验签且不写入主动同步缓存：[not_applicable] — 不符合用例偏好（纯内部计数与私有缓存观测；已由 [nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) 上游单测 `test_private_address_node_announcement_passive_cache_and_budget` 覆盖）（SPEC-02）
  - 混合公私网地址公告与开关兼容性
    - 混合私网+可达地址在 `announce_private_addr=false` 下正常收录及 `announce_private_addr=true` 收录私网节点回归：PNA-04 [primary] -> SPEC-03
    - 内存 `NetworkGraph.nodes` 对混合地址公告剔除私网地址（`graph_nodes` RPC 按 store 返回原始签名公告）：[not_applicable] — 不符合用例偏好（无公开 RPC 暴露内存过滤视图；已在上游 PR Conversation 同步说明并建议补充单测）（SPEC-03）
  - 主动同步前置校验、尺寸优先与签名强制校验
    - 超大私网公告尺寸优先排序（含同页重复旧版超大私网公告）、缺失/篡改签名与非签名字段篡改、错误链哈希/超前时间戳/不匹配 `/p2p` 及指标原因字符串：[not_applicable] — 不符合用例偏好（纯内部协议帧校验，真实未改造 `fnn` 不构造非法/超限协议帧；主路径已由 [nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) 上游单测覆盖，剩余边界缺口已在上游 PR Conversation `@quake` 跟进补测）（SPEC-04）
  - 主动同步摘要缓存与每对端每维护窗口验签预算保护
    - 同批/跨批重复 1 次验签缓存、单对端 2000 联合预算转 `Pending` 与 `Tick` 重置、跨对端隔离、4096 FIFO 缓存驱逐与超预算重同步边界：[not_applicable] — 不符合用例偏好（依赖内部计数/缓存观测；核心路径已由 [nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) 上游单测覆盖，超预算活锁边界已提报 [nervosnetwork/fiber#1903](https://github.com/nervosnetwork/fiber/issues/1903) 并于上游 PR Conversation 跟进）（SPEC-05）
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：主动同步忽略合法私网节点公告并推进游标、不惩罚对端
- Condition: 本节点配置 `announce_private_addr = false`，通过主动同步收到仅含不可达/私网地址（含当前被判不可达的 QUIC 地址）且通过前置校验、大小限制与签名验证的 `NodeAnnouncement`。
- Expected: 忽略该消息而不落库、不加入网络图、不转播给其他节点；同时推进本对端主动同步游标使同批次或后续公网公告正常同步，不产生任何恶意违规惩罚或断连，后续通道开立与支付正常。
- Observable: `client_b` 的 `node_info().synced_to_graph == true`；双端 `list_peers()` 跨越 46 秒持续互相在线；`client_b.graph_nodes()` 不含私网节点但包含时间戳在其后的公网节点；仅连 `client_b` 的第三方 `observer_d.graph_nodes()` 不含该私网节点；`client_b` 日志无 `Malicious gossip peer found` / `PolicyRejectedMessage`；后续 `open_channel` 双端均达 `ChannelReady`。
- Basis: [nervosnetwork/fiber#1879](https://github.com/nervosnetwork/fiber/issues/1879) · [nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) · `crates/fiber-lib/src/fiber/gossip.rs:1894-1949,2763-2830,3028-3041`。
- Source: explicit
- Testing: required

### SPEC-02：被动推送忽略私网节点公告、不惩罚且不影响后续公网推送
- Condition: 本节点配置 `announce_private_addr = false`，在被动过滤订阅生效后通过 `BroadcastMessagesFilterResult` 收到仅含不可达/私网地址的 `NodeAnnouncement`。
- Expected: 直接忽略而不执行签名校验、不落库、不计入恶意违规惩罚，不触发对端封禁或断连，也不阻塞同一对端后续公网消息的被动推送。
- Observable: 公网哨兵 `p_pre` 确认被动订阅生效后，连续向 `hub_a` 注入 5 个不同私网段节点（或带通道场景注入 4 个私网节点），`client_b.graph_nodes()` 不收录这些私网节点但正常收到后续公网哨兵 `p2` / `p_after`；双端 `list_peers()` 保持在线；`client_b` 日志无违规告警。
- Basis: [nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) · `crates/fiber-lib/src/fiber/gossip.rs:1927-1931,2772-2781,3518-3550`。
- Source: explicit
- Testing: required

### SPEC-03：混合可达地址公告处理与 `announce_private_addr = true` 兼容性
- Condition: （a）本节点 `announce_private_addr = false`，收到同时包含私网地址与至少一个可达公网地址（公网 IPv4 / `dns4`）的 `NodeAnnouncement`；（b）本节点 `announce_private_addr = true`，收到仅含私网地址的 `NodeAnnouncement`。
- Expected: 场景（a）下消息不被私网过滤器丢弃，正常验签入库并维持连接（`graph_nodes` RPC 返回持久化原始签名公告）；场景（b）下跳过私网过滤，完整收录私网节点及其私网地址。
- Observable: 场景（a）下 `default_b.graph_nodes()` 包含 `mixed_m` 及可达地址且双端保持连接无违规日志；场景（b）下 `private_enabled_b2.graph_nodes()` 包含 `mixed_m` 与 `priv_a`（含 `127.0.0.1`）。
- Basis: `crates/fiber-lib/src/fiber/gossip.rs:2763-2769` · `crates/fiber-lib/src/fiber/graph.rs:925-933,975-995` · `crates/fiber-lib/src/utils/mod.rs:20-35`。
- Source: explicit
- Testing: required

### SPEC-04：前置校验与尺寸检查优先于私网过滤，主动同步强制校验签名
- Condition: 本节点 `announce_private_addr = false`，收到带有错误 `chain_hash`、超前 `timestamp`、不匹配 `/p2p` PeerId、超过 `MAX_NODE_ANNOUNCEMENT_BYTES` 大小上限，或在主动同步路径下缺失签名、篡改签名或篡改非签名字段（含与已缓存合法私网公告同 `(node_id, timestamp)` 游标）的私网 `NodeAnnouncement`。
- Expected: 所有前置校验与大小校验均先于私网过滤执行；主动同步中未命中完整签名载荷摘要缓存且验签失败的私网公告必须按 `InvalidBroadcastMessage` 拒绝（100 分封禁）且不推进游标。
- Observable: 上游 Rust 单元/进程内层断言错误变体、`violation()`、`rejected_broadcast_metrics_reason()` 与游标不推进；黑盒层属 `[not_applicable]`，未覆盖边界缺口已在上游 PR Conversation `@quake` 跟进。
- Basis: [nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) · `crates/fiber-lib/src/fiber/gossip.rs:1889-1949,2681-2830,3028-3055`。
- Source: explicit
- Testing: not_tested — 不符合黑盒用例偏好（纯内部协议帧校验），主路径已由上游 Rust 单测覆盖，其余边界缺口已在上游 PR Conversation 跟进

### SPEC-05：主动同步私网公告全载荷摘要缓存与每对端维护窗口验签预算
- Condition: 本节点 `announce_private_addr = false`，在主动同步路径下重复接收相同合法私网公告，或在同一维护窗口内收到超量未缓存私网公告达到单对端 `MAX_PENDING_GOSSIP_MESSAGES_PER_PEER (2000)` 上限，及跨对端并发与 `4096` FIFO 缓存驱逐。
- Expected: 完整签名载荷 `blake2b_256` 摘要命中缓存时不重复验签仍推进游标；达到单对端 2000 预算上限时返回无惩罚 `PrivateAddressVerificationBudgetExceeded`（`Pending`）并在 `Tick` 清零后恢复。
- Observable: 上游 Rust 单元/进程内层断言内部计数、缓存命中、无惩罚延后与 `Tick` 重置；黑盒层属 `[not_applicable]`，超预算边界活锁已提报 [nervosnetwork/fiber#1903](https://github.com/nervosnetwork/fiber/issues/1903) 并在上游 PR Conversation 跟进。
- Basis: [nervosnetwork/fiber#1888](https://github.com/nervosnetwork/fiber/pull/1888) · [nervosnetwork/fiber#1903](https://github.com/nervosnetwork/fiber/issues/1903) · `crates/fiber-lib/src/fiber/gossip.rs:2013-2035,2782-2828,3587`。
- Source: explicit
- Testing: not_tested — 不符合黑盒用例偏好（纯内部计数/缓存状态），核心路径由上游 Rust 单测覆盖，超预算边界活锁已提报 nervosnetwork/fiber#1903 并于上游 PR Conversation 跟进

## 验证设计

- **自动化映射**：`test_cases/fiber/devnet/graph_nodes/test_private_addr_node_announcement.py`
  - `PNA-01` → `TestPrivateAddrNodeAnnouncement::test_private_only_hub_stays_connected_and_opens_channel`
  - `PNA-02` → `TestPrivateAddrNodeAnnouncement::test_active_sync_advances_past_private_hub_without_rebroadcasting`
  - `PNA-03` → `TestPrivateAddrNodeAnnouncement::test_passive_push_ignores_private_announcements_without_penalty`
  - `PNA-04` → `TestPrivateAddrNodeAnnouncement::test_mixed_address_announcement_and_private_addr_opt_in`
  - `PNA-05` → `TestPrivateAddrNodeAnnouncement::test_reconnect_and_restart_do_not_ban_private_hub`
  - `PNA-06` → `TestPrivateAddrNodeAnnouncement::test_quic_only_unreachable_announcement_does_not_ban_peer`
  - `PNA-07` → `TestPrivateAddrNodeAnnouncement::test_active_channel_peer_not_silently_gossip_banned_and_payment_conserves_balance`
- **独立预期与防假通过**：所有用例在连入前均先轮询公告源自身 `graph_nodes()` 确认公告已持久化（消除启动首连竞态）；`PNA-02` 强制校验 `public_p.timestamp > hub_a.timestamp` 以确保游标必须跨过 `hub_a`；`PNA-03` 以 `p_pre` 与 `p2` 双哨兵包裹 5 条私网节点证明被动订阅真实生效；`PNA-05` 在断连/重启期间分别注入新公网哨兵证明主动同步确实重新跨过私网公告；`PNA-07` 通过 `p_after` 抵达功能性证明非静默封禁，并按双端通道余额精确核对 10 CKB 守恒；所有连接存活观测均覆盖 46 秒以完整跨越编译期 10 秒重试 × 4 轮封禁窗口，并对照父提交 `5a890875` 验证旧版本 30 秒必现 4 次 `PolicyRejectedMessage` 断连封禁。
- **证明边界**：本套黑盒回归证明真实构建的 `fnn` 在公开配置、公开 RPC、重启重连与真实 CKB devnet 通道支付下的端到端功能与防误封行为；协议级伪造签名、超大体积、内部验签计数与缓存驱逐边界由 `nervosnetwork/fiber` Rust 单元/进程内层互补证明。
