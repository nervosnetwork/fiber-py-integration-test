# Watchtower 可配置费率与持久化 CPFP Sweeper 用例

## 导读

- **这个改动要做什么**：把 Watchtower 构造维权（revocation）和结算（settlement）交易时原本写死的 `1000` shannons/KB 费率改为可配置并自动适配 CKB 交易池最低费率，同时新增持久化的 CPFP + child-RBF 手续费加速模块（sweeper），覆盖 Watchtower、Funding 和 Shutdown 交易，让卡在交易池里的父交易能按间隔自动追加单层子交易提费并支持跨重启恢复。
- **行为变化**：改动前 → CKB 节点调高 `min_fee_rate` 时，Watchtower 固定按 `1000` shannons/KB 发交易会被交易池以 `-1104` 拒绝；待确认的 Watchtower / Funding / Shutdown 交易卡池后不会自动提费，Watchtower 周期扫描还可能反复重发冲突交易。改动后 → Watchtower 初始费率取 `max(watchtower_fee_rate, tx_pool_info.min_fee_rate)` 并受 `sweeper_max_fee_rate` 运营者上限约束；开启 sweeper 时，滞留交易池超过 `sweeper_bump_interval_seconds` 的父交易会自动挂单层 CPFP 子交易并按 CKB `min_replace_fee`（遵循 `min_rbf_rate`）执行子交易 RBF，父交易哈希不变，目标与额外手续费输入占用持久化到 RocksDB 并在重启后恢复。
- **最怕出什么问题**：高费率链上 Watchtower 仍用旧费率被拒或突破运营者费率上限；CPFP 没触发、叠出多层子链或破坏容量守恒；RBF 不达 CKB 替换门槛被拒或重复抓取钱包 cell；节点重启后丢失追踪记录或释放仍在池中使用的额外输入；广播超时/失败后误回滚已入池子交易，或失败后长期锁死钱包输入。
- **能测到什么**：在真实构建的 CKB + FNN devnet 节点上，通过公开配置项（`watchtower_fee_rate`、`sweeper_enabled`、`sweeper_fee_bump_percent`、`sweeper_bump_interval_seconds`、`sweeper_max_fee_rate`）、公开 RPC、停矿窗口、重启节点以及 `CkbRpcProxy` 外部 RPC 故障注入，独立从 CKB RPC 查询交易池、交易输入输出、费用与最终上链余额来验证：自定义费率与上限钳制（含正常结算与维权）、单层 CPFP 提费与关闭开关对照、子交易 RBF 替换与上限停止、重启后持久化恢复与额外输入保护、模糊广播超时保留与明确广播失败回滚释放。
- **测不到的**：
  - 同一承诺输出已存在 pending settlement 时再收到迟到的 revocation 触发 RBF 取代：真实未修改 FNN 节点在旧承诺上链前已持有撤销数据，直接走 revocation；若独立 watchtower 错过实时 `RevokeAndAck`，通道强关后没有公开 RPC 重放历史撤销数据，已由上游 `watchtower/actor/tests.rs` 与 `sweeper/tests.rs` 覆盖。
  - 额外输入防篡改校验（外部 lock、含 type script、非空 data 或容量不一致）：诚实 CKB 节点 indexer 不会返回与链上状态矛盾的 cell，已由上游 `sweeper/tests.rs::verify_extra_fee_input_cell_rejects_inconsistent_or_non_pure_ckb_cells` 覆盖。
  - 多轮选币中途容量不足（`nervosnetwork/fiber#1844`）在 60 秒临时占用 TTL 内的瞬间释放：需构造极高费率与极紧余额并在单次 tick 失败后毫秒级发起 Funding，已在 `nervosnetwork/fiber#1823`（`e9b7cec2`）修复并由上游 `sweeper/tests.rs::build_cpfp_child_tx_releases_newly_picked_cells_on_insufficient_capacity` 与 `build_cpfp_child_tx_releases_newly_picked_cells_when_subsequent_round_fails` 覆盖。
  - 浅重组 4 确认等待与 `Unknown` 宽限期、WASM 取消/超时及损坏库记录跳过：需构造分叉或进程内/WASM 环境，已由上游组件单测与 GitHub WASM CI 覆盖。

依据：[nervosnetwork/fiber#1823](https://github.com/nervosnetwork/fiber/pull/1823)（head `e960afbde7d5502f4aea1e649557ca734bbd6e07`）与 [nervosnetwork/fiber#1844](https://github.com/nervosnetwork/fiber/issues/1844)。

## 需要你决定

无（本评审文档随 `[HOLD / nervosnetwork/fiber#1823]` Draft PR 提交，待上游 PR 合入及仓库维护者审阅后解冻合入）。

## 用例

公共约定：devnet 单 CKB 节点（默认 `min_fee_rate = 1000`、`min_rbf_rate = 1500`）与真实构建的 `CURRENT_DEV` FNN 节点。涉及交易池滞留窗口的用例在触发父交易前先 `stop_miner()` 停自动矿工，并在 `finally` 中恢复矿工（修改 `ckb.toml` 费率的用例同时在 `finally` 中恢复默认费率并重启 CKB）。交易费用、大小、有效包费率与父子引用均独立通过 CKB RPC（`get_raw_tx_pool(True)`、`get_transaction`）计算，不依赖节点内部状态。单条用例等待上限均 <= 45 秒，6 条用例在本地实测耗时约 5.5 分钟（`6 passed in 330.16s`）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `FIB-CKB-SWP-01` | - [x] 配置 `watchtower_fee_rate=3000` 触发正常强关结算；随后在 `min_fee_rate=5000` 的 CKB 上，分别以 `sweeper_max_fee_rate=2000`（低于池门槛）和 `10000`（高于池门槛）触发旧承诺维权 | 正常结算交易按 ~3000 shannons/KB 入池并上链到账；池门槛高于上限时维权交易被钳制不越过上限、不入池；提高上限后维权交易按 >=5000 shannons/KB 入池、上链并收回资金 | Watchtower 仍写死 1000 费率在高费率链上持续 `-1104` 失败，或突破运营者费率上限 | P1 |
| `FIB-CKB-SWP-02` | - [x] 停矿保持 Watchtower 维权父交易在交易池中滞留超过 `sweeper_bump_interval_seconds`；另设 `sweeper_enabled=false` 对照组等待超过两倍间隔 | 开启 sweeper 时交易池新增恰好 1 笔单层 CPFP 子交易，父交易哈希不变，独立计算的包费率按配置比例抬升且不超上限、容量守恒，复矿后双双上链到账；关闭 sweeper 时不产生子交易 | CPFP 未触发、产生多层子链、Watchtower 重复重建冲突父交易或禁用开关失效 | P0 |
| `FIB-CKB-SWP-03` | - [x] 停矿保持父交易与首笔 CPFP 子交易在池中持续超过多个 bump 间隔，直到触及 `sweeper_max_fee_rate` | 新子交易按 `min_replace_fee`（遵循 `min_rbf_rate`）替换旧子交易，旧子交易离开 pending 池，池中始终仅 1 笔子交易且父交易哈希不变、容量守恒；达到上限后停止继续提费，复矿后正常上链且通道就绪 | 子交易 RBF 不达门槛反复 `-1111`、叠加子链或突破最大费率上限 | P0 |
| `FIB-CKB-SWP-04` | - [x] 构造找零接近 61 CKB 的开通道交易，使首笔 CPFP 子交易抓取 1 枚额外钱包 cell；停矿下重启该 Fiber 节点，重启后立即再开另一条通道并等待下一次 bump 间隔 | 重启日志确认恢复持久化目标；新开通道的 funding 交易不抢占子交易已占用的额外 cell；下一次 bump 通过子交易 RBF 复用同一额外 cell（不额外抓币）并满足 `min_replace_fee`，父交易哈希不变；复矿后所有通道均就绪 | 重启后丢失持久化目标或额外输入占用，导致 funding 抢币冲突、重复广播或无法续跑 RBF | P0 |
| `FIB-CKB-SWP-05` | - [x] 通过 `CkbRpcProxy` 转发首笔 CPFP 子交易的 `send_transaction` 至 CKB（使其入池）后立即断开连接模拟广播回复超时，继续等待下一个 bump 间隔 | 尽管 RPC 返回传输错误，已入池子交易被保留且不重复构造平行子交易；下一 bump 间隔仍基于该子交易完成 RBF 替换，父交易哈希不变，复矿后上链且通道就绪 | 模糊广播失败误回滚已入池子交易并释放额外输入或破坏后续 RBF | P0 |
| `FIB-CKB-SWP-06` | - [x] 在需要额外钱包 cell 的 CPFP 场景下，通过 `CkbRpcProxy` 拦截首笔子交易的 `send_transaction` 并返回错误（CKB 未收到该交易），随后解除拦截等待下一次 bump | 拦截期间交易池仅有父交易；解除拦截后 sweeper 立刻重新选中同一枚额外 cell 成功广播 CPFP 子交易（未被错误长占），复矿后上链且通道就绪 | 明确广播失败后未回滚状态或长期错误占用额外钱包 cell | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- Watchtower 初始费率配置与上限钳制
  - 配置费率高于池最低费率、正常结算回归，以及高 `min_fee_rate` 下低于上限与高于上限对照：`FIB-CKB-SWP-01` [primary] -> SPEC-01
- CPFP 单层提费与开关控制
  - 维权父交易滞留触发单层 CPFP 提费 + `sweeper_enabled=false` 不提费对照：`FIB-CKB-SWP-02` [primary] -> SPEC-02
- Child-RBF 替换与费率上限停止
  - 持续滞留按 `min_replace_fee` 替换子交易、单层收敛、达到 `sweeper_max_fee_rate` 停止：`FIB-CKB-SWP-03` [primary] -> SPEC-03
- 重启持久化与额外输入占用恢复
  - 紧找零父交易拉取额外输入 → 节点重启恢复目标与占用 → 并发 Funding 不冲突 → 续跑 RBF 复用原额外输入：`FIB-CKB-SWP-04` [primary] -> SPEC-04
- 子交易广播异常恢复
  - 转发入池后断连（模糊失败）保留已入池子交易并继续 RBF：`FIB-CKB-SWP-05` [primary] -> SPEC-05
  - 明确广播失败（未入池）回滚并立即释放额外输入、解除故障后可重新选币广播：`FIB-CKB-SWP-06` [primary] -> SPEC-06
- 同一承诺输出已有 pending settlement 再触发 revocation 优先取代 [not_applicable] — 不符合用例偏好：未修改节点无法通过公开 RPC 向已强关通道补发历史撤销数据；已由上游 `watchtower/actor/tests.rs` 与 `sweeper/tests.rs` 覆盖
- 额外输入链上校验拒绝外部 lock / type / 非空 data / 容量篡改 [not_applicable] — 不符合用例偏好：诚实 CKB 节点 indexer 不会返回矛盾 cell；已由上游 `sweeper/tests.rs::verify_extra_fee_input_cell_rejects_inconsistent_or_non_pure_ckb_cells` 覆盖
- 多轮选币中途总容量不足立刻释放已选输入（`nervosnetwork/fiber#1844`） [not_applicable] — 不符合用例偏好：需极端费率并在 60 秒 pick TTL 内竞态触发 Funding；已在 `e9b7cec2` 修复并由上游 `sweeper/tests.rs` 两项回归单测覆盖
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：Watchtower 按配置与交易池最低费率定费且不越过运营者上限
- Condition: 节点配置 `watchtower_fee_rate` 与 `sweeper_max_fee_rate`，并在不同 CKB `tx_pool.min_fee_rate` 下执行结算或维权交易。
- Expected: 初始费率取 `max(watchtower_fee_rate, tx_pool_info.min_fee_rate)` 并钳制在 `max(watchtower_fee_rate, sweeper_max_fee_rate)` 内；当池最低费率超过上限时拒绝越限提费，调高上限后自动按池最低费率入池上链。
- Observable: CKB `get_raw_tx_pool(True)` / `get_transaction` 返回的实际费率、是否入池及上链后余额变化。
- Basis: [nervosnetwork/fiber#1823](https://github.com/nervosnetwork/fiber/pull/1823)（`CkbConfig` 与 `watchtower/actor.rs::resolve_watchtower_fee_params`）。
- Source: explicit
- Testing: required

### SPEC-02：滞留未确认父交易按间隔触发单层 CPFP 提费且可由开关禁用
- Condition: 含本地纯 CKB 输出的父交易在 CKB 交易池保持 `pending` 超过 `sweeper_bump_interval_seconds`。
- Expected: `sweeper_enabled=true` 时构造并广播恰好 1 笔单层 CPFP 子交易，有效包费率按 `sweeper_fee_bump_percent` 抬升、不超过 `sweeper_max_fee_rate`，父交易哈希不变且容量守恒；`sweeper_enabled=false` 时不构造子交易。
- Observable: CKB `get_raw_tx_pool(True)` 与 `get_transaction` 中的父/子交易集合、输入引用、`ancestors_count == 2`（含父与子共 2 笔且 `ancestors_size == parent_size + child_size`）、独立计算的包费率及复矿后的上链状态与资金到账。
- Basis: [nervosnetwork/fiber#1823](https://github.com/nervosnetwork/fiber/pull/1823)（`ckb/sweeper.rs`）。
- Source: explicit
- Testing: required

### SPEC-03：持续滞留的子交易按 CKB RBF 门槛替换并在上限停止
- Condition: 父交易与现有 CPFP 子交易继续滞留交易池超过后续 `sweeper_bump_interval_seconds`。
- Expected: sweeper 依据 CKB `min_replace_fee`（遵循 `min_rbf_rate`）发送更高费用的替换子交易，旧子交易退出 pending 池，始终仅保留单层 1 笔子交易、父交易哈希不变；当有效包费率达到 `sweeper_max_fee_rate` 时停止继续替换。
- Observable: CKB `get_raw_tx_pool(True)` 与 `get_transaction` 中旧子交易被替换、新子交易费用 `>= 旧 min_replace_fee`、池内交易数恒为 2 且包费率始终 `<= sweeper_max_fee_rate`。
- Basis: [nervosnetwork/fiber#1823](https://github.com/nervosnetwork/fiber/pull/1823)（`ckb/sweeper.rs::compute_next_child_fee_decision`）。
- Source: explicit
- Testing: required

### SPEC-04：Sweeper 目标与额外输入占用跨节点重启持久化并可继续 RBF
- Condition: 父交易的本地纯 CKB 输出不足以自付子交易手续费，CPFP 子交易抓取了额外钱包 cell 后节点重启，期间父子交易仍在 CKB 交易池中。
- Expected: 重启后节点从数据库恢复目标并重新占用额外输入，使并发 Funding 避开该输入；下一次 bump 周期直接复用同一额外输入完成子交易 RBF，不额外消耗其他钱包 cell。
- Observable: 重启日志恢复记录、新开通道 funding 交易输入与原额外输入无交集、替换子交易输入集合与旧子交易一致且满足 `min_replace_fee`，最终所有通道进入 `ChannelReady`。
- Basis: [nervosnetwork/fiber#1823](https://github.com/nervosnetwork/fiber/pull/1823)（`SWEEPER_BUMP_TARGET_PREFIX = 203`、`SweeperActor::pre_start`、`reusable_extra_inputs`）。
- Source: explicit
- Testing: required

### SPEC-05：子交易已入池但广播连接异常时保留状态并继续后续 RBF
- Condition: CPFP 子交易的 `send_transaction` 已送达 CKB 并入池，但 RPC 响应在返回节点前被传输层断开。
- Expected: sweeper 查询链上交易池确认子交易已入池后保留该子交易，不重复广播冲突子交易，并在下一间隔正常发起子交易 RBF。
- Observable: CKB 交易池保留原 `child_1` 且无重复子交易，下一间隔出现替换 `child_1` 的 `child_2` 且满足 `min_replace_fee`，复矿后通道 `ChannelReady`。
- Basis: [nervosnetwork/fiber#1823](https://github.com/nervosnetwork/fiber/pull/1823)（`ckb/sweeper.rs::reconcile_pending_child`）。
- Source: explicit
- Testing: required

### SPEC-06：子交易广播失败且确认未入池时回滚并立刻释放额外输入
- Condition: 需要额外钱包 cell 的 CPFP 子交易广播被 CKB RPC 拒绝，且该子交易未进入 CKB 交易池。
- Expected: sweeper 回滚待确认子交易并立刻释放新占用的额外输入；恢复正常后下一周期可重新选中同一额外输入完成广播。
- Observable: 拦截期间 CKB 交易池仅有父交易；解除拦截后子交易迅速入池且花费同一额外 cell，复矿后上链且通道 `ChannelReady`。
- Basis: [nervosnetwork/fiber#1823](https://github.com/nervosnetwork/fiber/pull/1823)（`ckb/sweeper.rs::reconcile_pending_child`、`should_rollback_failed_child_broadcast`）。
- Source: explicit
- Testing: required

## 验证设计

- 独立预期：有效包费率、容量守恒、单层深度（父 `ancestors_count == 1`、子 `ancestors_count == 2` 且 `ancestors_size == parent_size + child_size`）、CKB RBF `min_replace_fee` 门槛、输入无交集与通道/余额结果均直接依据 CKB 交易池规则与账本语义从 CKB RPC 独立计算，不复用被测实现逻辑。
- 实际入口与观察：全部通过真实 `fnn` 二进制配置文件（`source/fiber/dev_config_3.yml.j2` 新增可选 `ckb.*` 项）、公开 Fiber RPC（`open_channel`、`send_payment`、`shutdown_channel`、`list_channels`）、真实 CKB devnet RPC（`tx_pool_info`、`get_raw_tx_pool(True)`、`get_transaction`）、运维操作（停矿、数据目录回滚、重启）以及 `framework/ckb_rpc_proxy.py` 外部 HTTP 代理驱动。
- 证明边界：覆盖端到端黑盒可观测行为（Watchtower 费率与上限、正常结算与维权、单层 CPFP、子交易 RBF、重启持久化与额外输入保护、模糊/明确广播故障恢复）；不可黑盒构造的内部竞态与异常索引器校验明确记录于测试树并由上游单元回归单测覆盖。
