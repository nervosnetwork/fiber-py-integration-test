# MPP 实时分片耗尽重拆分与非可重试失败终态阻断恢复用例

## 导读

- **这个改动要做什么**：在 [nervosnetwork/fiber#1900](https://github.com/nervosnetwork/fiber/pull/1900) 的重启恢复骨架之上，[nervosnetwork/fiber#1927](https://github.com/nervosnetwork/fiber/pull/1927) 加固付款侧 MPP（多路径付款）失败处理、重拆分与离线自有通道过滤：1）当多片 MPP 中一片收到不可重试终态错误（如 `InvoiceCancelled`）而仍有在途兄弟分片时，先持久落盘会话级 `Failed` 状态，防止重启后被启动恢复误复活重发；2）当单个 MPP 分片在可重试错误下耗尽单分片重试上限（`try_limit = 3`）变为 `AttemptStatus::Failed` 时，若会话仍有剩余重试预算，通过带 `pending_resplit_retries` 保护的 `ScheduledRetry` 自动触发重拆分，不再让实时付款永久卡住；3）离线自有通道在 `NetworkGraph` 中被显式屏蔽，防止路由误选离线公开通道。
- **行为变化**：
  - **实时分片耗尽重拆分**：改动前，MPP 分片在可重试错误下连续失败 4 次（耗尽单分片 `try_limit=3`）转为 `Failed` 后，`OnRemoveTlcEvent` 不再安排重拆分，即使此时网络中存在总容量足够的多条小额在线通道，实时付款也会卡在 `Inflight` 直至持单超时；改动后，自动按剩余金额重拆分到其余小额通道并完成支付。
  - **实时无备用路及时收口**：改动前，分片耗尽且无任何在线备用路径时，会话未落盘失败决策（`failed_error` 为空），重启后仍可能被误恢复；改动后，实时重拆分发现无路可走时会立即持久化失败决策并记录 `failed_error`（在途兄弟分片未结清前有效状态仍保持 `Inflight`），重启后不再复活。
  - **不可重试失败阻断重启复活**：改动前，多片中一片因 `InvoiceCancelled` 等永久错误失败而另一片仍在途时，会话状态未落盘 `Failed`，节点重启并重连备选通道后会向已取消发票继续补发无效替换分片；改动后，永久失败先落盘会话 `Failed`（对外仍由 `effective_status()` 维持 `Inflight` 保护在途兄弟），重启后彻底阻断补发，待兄弟分片返回后干净收敛为 `Failed`。
- **最怕出什么问题**：
  - 实时重拆分未扣除已在途分片金额导致超付，或未能绕开已耗尽的阻塞中继路径；
  - 永久性错误在仍有在途兄弟分片时提前对外暴露 `Failed`（破坏在途保护），或未持久化终态导致重启后向已取消发票反复补发 TLC；
  - 实时分片耗尽后无路可走却仍残留为可恢复状态，导致离线通道上线后错误复活已放弃付款，或误将离线公开自有通道选入路径。
- **能测到什么**：在本地 CKB devnet 上使用未修改的 `release` 构型 `fnn` 节点与纯公开 JSON-RPC 及正常进程启停，确定性覆盖：1）实时 MPP 单片经 4 条 0 出向余额通道耗尽后自动重拆分至两条小额在线通道并双端精确守恒结算；2）双片持单隔离一片后取消发票、重启发款方并上线备选通道不复活补发，恢复隔离中继后干净收敛为 `Failed` 且零资金损耗；3）实时分片耗尽且仅存离线公开通道时记录失败决策且重启重连离线通道不复活，取消后干净收敛为 `Failed`。
- **测不到的**：`handle_check_payment_status` 60 秒周期检查与 20ms `ScheduledRetry` 计时器精确交错、`OnRemoveTlcEvent` 幂等重放（写 `Attempt` 后未确认 `OnChainTlcRemoveCompleted` 的崩溃窗口）、以及已关闭通道 `CompleteClosedLocalAdd` 排队 `AddTlc` 的瞬间崩溃窗口无法仅靠黑盒公开接口稳定卡点，按项目偏好标为 `[not_applicable]`，其中上游 [nervosnetwork/fiber#1927](https://github.com/nervosnetwork/fiber/pull/1927) 已在 `crates/fiber-lib/src/fiber/payment/tests.rs` 覆盖基础单测，且验收中通过独立 Rust PoC 发现 `RelayV2RemoveEffect` 启动重放窗口存在真实缺陷并单独提报上游（[nervosnetwork/fiber#1946](https://github.com/nervosnetwork/fiber/issues/1946)）。

依据：[nervosnetwork/fiber#1927](https://github.com/nervosnetwork/fiber/pull/1927)（合并提交 `9f5c6869289333d3d41332f6340c2fe9b24edb14`，PR HEAD `0c11afaedc78de5033849a6544aac80a8ccf2591`，对应 [nervosnetwork/acceptance-internal#1929](https://github.com/nervosnetwork/acceptance-internal/issues/1929)）；变更文件为 `crates/fiber-lib/src/fiber/channel.rs`、`crates/fiber-lib/src/fiber/graph.rs`、`crates/fiber-lib/src/fiber/network.rs`、`crates/fiber-lib/src/fiber/payment.rs` 与 `crates/fiber-lib/src/fiber/payment/tests.rs`。

## 新旧版本节点兼容性评估

- 本次改动仅影响付款发起方本地会话状态持久化、内存路由图离线自有通道屏蔽与内部重启恢复流程，**不涉及 P2P 线协议消息、链上合约或数据库存储 schema 变更**。
- 新版本付款节点可与旧版本中继/收款节点正常互通；旧版本数据目录升级至新版本后可直接启动，已有未决 MPP 会话按新谓词接管恢复，无数据迁移或互操作断连风险。

## 已决定

1. 自动化回归落于既有 MPP 目录 `test_cases/fiber/devnet/send_payment/mpp/test_mpp_resplit_and_terminal_recovery.py`，直接复用 `Makefile` 与 `.github/workflows/fiber.yml` 的 `fiber_test_send_payment_mpp` 入口，不修改 CI 配置或共享基类。
2. 3 条用例均涉及独立多节点拓扑及停机/重启，继承 `FiberTest` 并采用不冲突端口段与独立临时目录，确保单跑、换序互不污染。
3. 所有用例均以双端/多端独立视角核对 `get_payment`、`get_invoice`、`list_channels(include_closed=true)` 余额及 `pending_tlcs` 记录，验证精确资金守恒与零残留 TLC。

## 用例

公共约定：
- **测试层与二进制**：未修改的 `CURRENT_DEV`（`release` 构型 `fnn`）与本地 CKB devnet，无需额外环境变量。
- **独立客户端**：轮询状态统一使用 `try_count=1`、`timeout=10s` 客户端，不依赖客户端自动重试。
- **耗时预算**：每条用例约 `2–3` 分钟（含 5–6 节点建链、图同步、停启与观察窗）；通道就绪与路由同步上限 `120s`，付款与发票收敛上限 `90s`，非复活观察窗显式覆盖 `15s`（超过 `10s` 防抖窗口）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `MPPH-01` | - [x] 建立实时 6 节点拓扑：`sender --(650 CKB)--> hold_relay --(2000 CKB)--> receiver`、`sender --(500 CKB)--> blocked_relay <==(4 × 2000 CKB，receiver 单边出资、blocked_relay 出向余额 0)== receiver`，以及两条已在线小额路径 `sender --(250 CKB)--> split_relay_1 --(2000 CKB)--> receiver` 与 `sender --(250 CKB)--> split_relay_2 --(2000 CKB)--> receiver`（全部 0 费率）；`receiver` 创建 `1000 CKB`、`allow_mpp=true` 持单发票，`sender` 以 `max_parts=4` 发起支付，待发票达 `Received` 后用 1 CKB 直连持单探针读取 `sender -> blocked_relay` 单调递增 TLC ID 并取消探针，最后由 `receiver` 结算（预计 `2.5` 分钟） | `sender` 先拆出 `hold_relay` 与 `blocked_relay` 两片，`blocked_relay` 路径连续 4 次失败耗尽单分片重试上限（`sender -> blocked_relay` 当前 `offered_tlc_balance == 0` 且 1 CKB 直连探针 `tlc_id >= 4`，证明此前确已发出 0..3 共 4 次 TLC）；随后 `sender` 无需重启即自动将剩余金额重拆分经 `split_relay_1` 与 `split_relay_2` 两条小额路径同时发出，三路在途 TLC 之和精确等于 `1000 CKB`、`receiver` 发票自动变为 `Received`；结算后 `receiver` 为 `Paid`、`sender` 为 `Success` 且原像匹配、`fee == 0`，全部 6 节点通道保持 `ChannelReady`、在途 TLC 归零、`sender` 净扣与 `receiver` 净收精确为 `1000 CKB`、`blocked_relay` 余额不变 | MPP 单分片因可重试错误耗尽 `try_limit` 后不触发实时重拆分导致付款永久卡死，或重拆分未扣除在途分片导致超付 | P0 |
| `MPPH-02` | - [x] 建立 5 节点拓扑：`sender --(600 CKB)--> hold_relay --(2000 CKB)--> receiver`、`sender --(600 CKB)--> cancel_relay --(2000 CKB)--> receiver` 与发款前停机下线的 `sender --(2000 CKB)--> backup_relay --(2000 CKB)--> receiver`；`receiver` 创建 `1000 CKB` 持单 MPP 发票，`sender` 以 `max_parts=2` 支付至双片均双端 `Committed` 且发票 `Received`；先停 `hold_relay` 隔离分片 1，再由 `receiver` 调用 `cancel_invoice` 使 `cancel_relay` 分片返回不可重试错误并完成失败握手；停 `cancel_relay` 并保留数据目录重启 `sender`，启动重连 `backup_relay` 观察 `15s` 并用 1 CKB 直连持单探针读取 `sender -> backup_relay` TLC ID，最后恢复重连 `hold_relay` 与 `cancel_relay`（预计 `3` 分钟） | `cancel_invoice` 后 `cancel_relay` 两端 TLC 清零而 `sender` `get_payment` 因在途兄弟分片保持 `Inflight`；重启 `sender` 并上线 `backup_relay` 后完整 `15s` 内，`sender` 保持 `Inflight`、`backup_relay` 通道零该哈希挂单且 1 CKB 直连探针 `tlc_id == 0`（严格证明期间从未发出过任何瞬态复活分片）；恢复 `hold_relay` 后分片 1 失败回传，`sender` 干净收敛为 `Failed`（无原像、含 `failed_error`），全部 5 节点通道保持 `ChannelReady`、TLC 归零且余额与发款前完全守恒 | 多片中一片因不可重试业务错误失败而兄弟分片仍在途时，未持久化终态导致重启后向已取消发票继续补发无效分片，或提前暴露 `Failed` 破坏在途保护 | P0 |
| `MPPH-03` | - [x] 建立 5 节点拓扑：`sender --(650 CKB)--> hold_relay --(2000 CKB)--> receiver`、`sender --(500 CKB)--> blocked_relay <==(4 × 2000 CKB，receiver 单边出资)== receiver` 与发款前停机下线的公开通道 `sender --(2000 CKB)--> offline_relay --(2000 CKB)--> receiver`；`receiver` 创建 `1000 CKB` 持单 MPP 发票，`sender` 以 `max_parts=4` 发起支付至 `hold_relay` 持单在途、`blocked_relay` 耗尽失败且记录 `failed_error`（并以 1 CKB 直连探针验证 `blocked_relay` `tlc_id >= 4`）；随后停 `blocked_relay` 与 `hold_relay` 并保留数据目录重启 `sender`，启动重连 `offline_relay` 观察 `15s` 并以 1 CKB 直连探针验证 `offline_relay` `tlc_id == 0`，最后恢复 `hold_relay` 并由 `receiver` 取消发票（预计 `3` 分钟） | `blocked_relay` 耗尽 4 次尝试（探针 `tlc_id >= 4`）后，`sender` 实时重拆分未误选离线公开通道 `offline_relay`，因无可用在线路径落盘会话失败决策（`get_payment` 记录非空 `failed_error` 且因在途分片有效状态保持 `Inflight`，`receiver` 发票仍 `Open`）；重启 `sender` 并上线 `offline_relay` 后 `15s` 内，`receiver` 发票保持 `Open` 且 `offline_relay` 探针 `tlc_id == 0`（未复活已放弃实时付款）；恢复 `hold_relay` 并 `cancel_invoice` 后 `sender` 干净收敛为 `Failed`，全部通道保持 `ChannelReady`、TLC 归零且余额与发款前完全守恒 | 实时分片耗尽且无在线备用路径时遗漏失败落盘或误选离线公开通道，导致重启后意外复活已放弃的实时付款 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- MPP 失败处理、实时重拆分与离线通道屏蔽（nervosnetwork/fiber#1927）
  - 实时分片耗尽重拆分
    - 单片经 4 条 0 余额通道耗尽后自动重拆分至两条在线小额通道并守恒结算：`MPPH-01` [primary] -> `SPEC-01`
    - 单片耗尽且仅存离线公开通道时及时落盘放弃决策、重启重连离线通道不复活：`MPPH-03` [primary] -> `SPEC-01`, `SPEC-03`
  - 不可重试失败与在途兄弟共存
    - 一片隔离在途、一片收到 `InvoiceCancelled` 后持久化终态并阻断重启后经备选通道复活，兄弟回传后干净失败：`MPPH-02` [primary] -> `SPEC-02`
  - [not_applicable] `handle_check_payment_status` 60s 巡检与 20ms `ScheduledRetry` 计时器精确并发窗口 — 内部内存计时器竞态无公开屏障；上游 Rust 单测 `test_mpp_attempt_exhaustion_schedules_resplit_and_guards_check_payment_status` 已覆盖计数守卫
  - [not_applicable] `OnRemoveTlcEvent` 写 `Attempt` 后未确认 `OnChainTlcRemoveCompleted` 的精确崩溃重放窗口 — 依赖进程内写库与回执间精确崩溃注入；上游单测 `test_replayed_remove_tlc_fail_decouples_terminal_from_mpp_resplit` 覆盖幂等重放本身，验收另以独立 Rust PoC 实证启动重放窗口存在提前判 `Failed` 缺陷并提报 [nervosnetwork/fiber#1946](https://github.com/nervosnetwork/fiber/issues/1946)
  - [not_applicable] 已关闭通道 `CompleteClosedLocalAdd` 队列排空后 `PaymentTlcUpdated` 触发延迟恢复 — 依赖通道关闭瞬间队列残留与进程内事件顺序；上游 Rust 测试 `test_complete_closed_local_add_failed_mpp_shard_recovery_and_terminal_skip` 与 `test_closed_local_add_payment_tlc_updated_triggers_mpp_recovery` 已覆盖
  - [not_applicable] 新建通道 `on_new_channel_ready` 内部事件先后顺序（`ChannelReady` 先于 `OwnedChannelUpdateEvent::Up`）— 依赖进程内事件竞态，上游 Rust 端到端测试 `test_new_channel_ready_recovers_persisted_failed_mpp_part` 已覆盖
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：实时 MPP 单分片耗尽单次尝试上限后自动重拆分并在无路时落盘放弃

- Condition: `allow_mpp = true` 且 `max_parts > 1` 的实时付款中，一个分片因可重试错误（如 `TemporaryChannelFailure`）连续失败超过单分片 `try_limit = 3` 转为 `AttemptStatus::Failed`，且会话仍有剩余金额与重试预算（`session.retry_times() < session.try_limit`）。
- Expected: 若存在总容量足够覆盖剩余金额的在线路径（包括需要拆分成多条更小额分片的组合），节点自动触发重拆分并补齐剩余金额，结算后总收款与净扣款精确守恒；若当前无任何在线可用路径，节点记录失败原因并落盘终态决策（有在途兄弟时对外有效状态仍为 `Inflight`），重启后不再复活。
- Observable: `get_payment`（状态、`failed_error`、`payment_preimage`、`fee`）、`get_invoice`、`list_channels(include_closed=true)` 中各路径 `pending_tlcs`（含 `RemoveAckConfirmed` 次数与在途金额）及全部节点最终余额。
- Basis: [nervosnetwork/fiber#1927](https://github.com/nervosnetwork/fiber/pull/1927) `can_resplit_mpp_after_failure`、`ScheduledRetry` 与 `pending_resplit_retries`。
- Source: explicit
- Testing: required

### SPEC-02：不可重试失败在存在在途兄弟分片时仍持久化终态并阻断重启复活

- Condition: 多片 MPP 付款已发出多个分片，其中一片仍在途未决，另一片收到不可重试错误（如 `InvoiceCancelled`）。
- Expected: 节点在更新分片前先持久化会话级 `PaymentStatus::Failed`，对外查询在兄弟分片仍未决期间通过 `effective_status()` 维持 `Inflight`；若节点随后重启并有新的可用通道上线，不得为该已终结会话补发替换分片；待剩余在途兄弟分片失败回传后，付款干净收敛为 `Failed` 且各方通道余额无损耗。
- Observable: `cancel_invoice` 后各通道 `pending_tlcs`、重启并上线备选通道后 `15s` 观察窗内备选通道零该哈希 TLC、恢复在途节点后 `get_payment` 终态 `Failed` 及全通道余额守恒。
- Basis: [nervosnetwork/fiber#1927](https://github.com/nervosnetwork/fiber/pull/1927) `is_terminal_attempt_failure` 与 `set_attempt_fail_with_error`。
- Source: explicit
- Testing: required

### SPEC-03：离线公开自有通道不得在路由或重拆分阶段被误选

- Condition: 付款方存在一条先前已公开宣布、但在发款前或重启后处于离线状态的自有通道。
- Expected: 实时重拆分或路由构建不得选择该离线公开自有通道，不会产生对该离线通道的无效尝试，且离线通道随后重新上线不会复活已落盘终态的会话。
- Observable: 发款与重启重连前后离线通道两端的 `pending_tlcs` 集合与余额、`get_payment` 与 `get_invoice` 状态。
- Basis: [nervosnetwork/fiber#1927](https://github.com/nervosnetwork/fiber/pull/1927) `NetworkGraph::offline_owned_channels`。
- Source: explicit
- Testing: required

## 验证设计

- **独立预期**：每条用例的 32 字节原像与 `ckb_hash` 付款哈希均由测试进程独立生成；资金断言以发款前全部节点各通道两端快照为基线，逐通道核对镜像账本与总容量守恒，不以单端 `get_payment` 替代收款方发票状态与多端余额核对。
- **实际入口与观察**：通过 `test_cases/fiber/devnet/send_payment/mpp/test_mpp_resplit_and_terminal_recovery.py` 驱动未修改的 `release` 构型 `fnn` 与本地 CKB devnet，全部操作仅使用公开 JSON-RPC 与保留数据目录的进程启停，不修改二进制或直接操作 RocksDB。
- **缺陷敏感性**：以相同 3 条用例在修复前基线（`adeb65e`）与修复提交（`9f5c686`）做反事实红绿对照：修复前 `MPPH-01` 在 4 次失败耗尽后永久卡住不重拆分、`MPPH-02` 重启重连 `backup_relay` 后向已取消发票继续发出无效替换分片、`MPPH-03` 耗尽后未记录 `failed_error` 且重启后复活；修复提交全绿通过。
