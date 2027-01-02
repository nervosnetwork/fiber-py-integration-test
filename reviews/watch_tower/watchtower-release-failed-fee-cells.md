# 瞭望塔交易构建或广播失败后立即释放手续费单元格用例

## 导读

- **这个改动要做什么**：修复瞭望塔在构建撤销惩罚或强关结算交易失败（例如钱包剩余纯本币不足以支付代币通道结算所需容量）、或向 CKB 节点广播交易失败后，之前挑出来的钱包手续费单元格没有立即释放的问题。修复后，失败通道占用的手续费单元格会立刻归还，不会再拖累同节点上的其他通道维权或正常开通道，同时仍严格保护已经成功发出交易正在花费的单元格不被重复选用。
- **行为变化**：改动前（`nervosnetwork/fiber` 合入 `#1963` 之前的版本）→ 节点在单轮巡检中依次处理多个受监控通道，若某个代币通道强关结算因余额不足构建失败，其刚挑走的纯本币单元格会继续被进程级锁与本轮选币器占用长达 60 秒（若该通道排序靠前，每次到期后还会被再次抢占导致长期饿死），导致同一节点上只需要更少手续费的本币通道撤销惩罚无法发出，且同一钱包在 60 秒内也无法发起新的开通道出资；此外，当某条通道广播交易失败时，旧逻辑只清除了进程级锁，未重置本轮选币器，导致本轮后续通道仍选不到该单元格而饿死。改动后（`nervosnetwork/fiber#1963` 及之后版本）→ 无论构建失败（含余额不足、签名或发前不变量失败、以及多余尾部未用单元格）还是广播失败（非 `-1107` 已在池错误），瞭望塔都会立即从进程级锁与本轮选币器中释放未使用的手续费单元格，并重新锁定其他已发出交易与在途开通道真正占用的单元格；后续通道与新开通道立即恢复正常，且绝不双花已发交易的输入。本改动仅调整节点内存中的瞭望塔选币生命周期，不改变 P2P 协议、RPC 接口、链上交易格式或数据库结构，新旧节点混跑与原地升级均平滑兼容。
- **最怕出什么问题**：构建失败的手续费单元格未释放，导致高优先级的撤销惩罚交易被低余额代币通道饿死、甚至错失惩罚窗口造成资金损失；广播失败后本轮选币器未释放，导致同轮后续通道无法及时发出维权交易；或者释放与重置选币器时误解锁了同节点已广播交易或并发开通道正在使用的单元格，引发双花冲突。
- **能测到什么**：在本地独立 CKB devnet（`v0.210.0`）上使用未修改的 `fnn` 节点、公开 RPC、标准链上钱包操作与 `CkbRpcProxy`，可黑盒端到端覆盖：
  1. 节点钱包仅有 `150 CKB` 纯本币时，已到期的代币通道强关结算因容量不足失败，紧随其后的本币通道旧承诺攻击撤销惩罚无需等待 60 秒立即成功广播并追回全部通道资金，且追回本币后原代币通道随后也自动完成结算取回代币；
  2. 节点钱包仅有 `180 CKB` 纯本币时，代币通道强关结算构建失败后立即释放进程级锁，同一节点随即向第三方发起 `110 CKB` 开通道可在 60 秒窗口内立即成功并双端就绪；
  3. 独立瞭望塔仅持有两枚 `150 CKB` 手续费单元格并同时监控三条已被旧承诺攻击的本币通道，在停矿保持交易池窗口且代理仅注入第 2 次 `send_transaction` 失败的条件下，单轮巡检内第 1 条成功广播、第 2 条广播失败后立即释放第 2 枚手续费单元格给同轮第 3 条使用，池内同时出现两笔输入完全无交集的撤销交易（证明已发交易输入保持锁定且未双花），恢复出块并经次轮巡检后第 2 条亦完成追回。
- **测不到的**：
  - 选币器一次性返回多于交易实际所需数量的尾部多余单元格时，`keep_tx_inputs` 仅锁定实际输入并立即释放尾部多余单元格：真实 CKB 索引器按 `min_total_capacity` 凑足即止，外部无法稳定构造单次查询返回多余尾部单元格的边界；已核查上游 Rust 单元测试 `test_failed_ckb_settlement_and_unused_trailing_cells_are_released` 覆盖。
  - 签名失败、发前不变量校验失败、以及本币通道构建结算容量不足等单函数错误回退分支：正常诚实节点由确定性密钥签名且本币通道正常开通道后难以在黑盒下稳定构造仅差几百 Shannon 的构建失败；已核查上游 Rust 单元测试 `test_failed_ckb_settlement_and_unused_trailing_cells_are_released` 与 `WatchtowerFeeCellGuard` Drop 路径覆盖。
  - 外部签名（Hosted Watchtower）分支不得误触运营方 `held_cells`：外部签名路径在进入纯本币手续费选币前即返回模板，不触碰 `WatchtowerFeeCellGuard` 与 `release_watchtower_cells`；由既有 Hosted Watchtower 套件及上游 `external_signing_tests` 守护。

依据：[nervosnetwork/fiber#1963](https://github.com/nervosnetwork/fiber/pull/1963)（HEAD `4b038ba497d6a145623e391dff5ffb77494d113a`，对比基线 `develop` `1fb7a58`），变更文件 `crates/fiber-lib/src/watchtower/actor.rs` 与 `crates/fiber-lib/src/watchtower/actor/tests.rs`。**说明：本评审文档未执行独立 B 评审（independent B review），按验收流程完成实节点红绿对照验证后交接人工复核。**

## 需要你决定

- 无

## 用例

公共约定：
- **环境与角色**：本地独立 CKB devnet（`v0.210.0`），使用未修改的 `fnn` 节点（`FiberConfigPath.CURRENT_DEV`，无需额外环境变量）。`WT-FEE-REL-01`、`WT-FEE-REL-02` 使用内置瞭望塔（`fiber_watchtower_check_interval_seconds: 5`）并通过标准 `ckb-cli` 转空富余纯本币后再注入精确单枚单元格（`150 CKB` / `180 CKB`），确保代币结算（需约 `203 CKB`）必因 `Not enough capacity` 失败，而撤销（需约 `61 CKB`）或 `110 CKB` 开通道（需约 `171 CKB`）可成功。`WT-FEE-REL-03` 使用独立瞭望塔（`fiber_watchtower_check_interval_seconds: 20`）经本地 HTTP 代理连接 CKB RPC，代理仅在第 2 次 `send_transaction` 返回非 `-1107` 的 JSON-RPC 错误 `-32000` 模拟瞬态广播失败。
- **反假绿时间窗**：旧实现（不含 `nervosnetwork/fiber#1963`）在构建失败后锁定单元格长达 `WATCHTOWER_PICK_HOLD_MS = 60s`，在广播失败后锁定本轮 `cell_collector` 直到下一轮巡检。因此 `WT-FEE-REL-01`/`02` 的关键恢复断言窗口均严格小于 `60s`（`25s`），`WT-FEE-REL-03` 在确认首轮 `PeriodicCheck` 完成且仅执行 1 轮后立即断言，确保旧实现稳定失败、修复实现稳定通过。单条用例预计耗时约 1–3 分钟（`release` 构型 `fnn`）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `WT-FEE-REL-01` | - [x] `victim` 分别与 `fiber1` 建立双向 UDT 通道（`150/50 UDT`）、与 `fiber2` 建立本币通道（`1000/100 CKB`）；`fiber2` 备份数据目录后向 `victim` 支付 `200 CKB` 再回滚数据目录；停 `victim` 后 `fiber1` 强关 UDT 通道、出块、停 `fiber1` 并推进 epoch 使 UDT 承诺到期；转空 `victim` 富余纯本币并仅注入单枚 `150 CKB` 纯本币单元格后启动 `victim`，待日志确认其 UDT 结算因 `Not enough capacity` 失败后，立即由回滚的 `fiber2` 强关广播旧本币承诺并出块（预计 1–3 分钟） | 在 `25s`（严格小于 `60s` 持有窗口）内，`victim` 自动用该枚释放的 `150 CKB` 单元格广播撤销惩罚交易并确认上链，惩罚输出将整条 `1100 CKB` 通道余额及找零全部归入 `victim` 锁脚本，攻击方旧承诺被消费；随后 `victim` 凭借追回的本币无需重启即自动完成原 UDT 通道结算，链上准确收到 `50 UDT` | 失败的 UDT 结算把低余额钱包中唯一的纯本币手续费单元格锁死 60 秒（或反复抢占永久饿死），导致同一节点高优先级的撤销惩罚交易无法发出 | P0 |
| `WT-FEE-REL-02` | - [x] `victim` 与 `fiber1` 建立双向 UDT 通道（`150/50 UDT`）；停 `victim` 后 `fiber1` 强关 UDT 通道、出块、停 `fiber1` 并推进 epoch 使 UDT 承诺到期；转空 `victim` 富余纯本币并仅注入单枚 `180 CKB` 纯本币单元格后启动 `victim`，待日志确认其 UDT 结算因 `Not enough capacity` 失败后，立即由 `victim` 向 `fiber2` 发起 `110 CKB` 本币开通道并由 `fiber2` 调用 `accept_channel` 接受（预计 1–3 分钟） | 在 `35s`（严格小于 `60s` 持有窗口）内，`victim` 顺利使用该枚释放的 `180 CKB` 单元格广播并确认 funding 交易，`victim` 与 `fiber2` 双端 `list_channels` 均显示新通道进入 `ChannelReady` 且本/远端余额准确 | 瞭望塔构建失败后未释放 `held_cells` 中的进程级锁，导致同节点并发开通道在 60 秒内选不到可用单元格而失败或卡住 | P1 |
| `WT-FEE-REL-03` | - [x] 独立瞭望塔 `watchtower`（`watchtower_check_interval_seconds: 20`）仅持有两枚 `150 CKB` 纯本币单元格并经本地 CKB RPC 代理连接链，为 `fiber2` 监控其与 `fiber1` 间的三条本币通道；`fiber1` 备份数据目录、经 `build_router`/`send_payment_with_router` 分别在三条通道各支付 `100 CKB` 后停三节点并回滚 `fiber1`，再强关三条通道将三笔旧承诺全部确认上链后停 `fiber1`；停自动矿工保持交易池窗口，代理配置为放行第 1、3 次 `send_transaction` 仅对第 2 次注入非 `-1107` 错误 `-32000`，随后启动 `watchtower`（预计 1–3 分钟） | 首轮 `PeriodicCheck` 完成时（仅执行 1 轮），代理记录 3 次 `send_transaction`（第 1、3 次成功，第 2 次返回 `-32000`），CKB 交易池同时出现 2 笔撤销惩罚交易；两笔交易输入 outpoint 无任何交集，分别消费两条不同旧承诺与 `watchtower` 的两枚不同 `150 CKB` 手续费单元格（证明已发交易输入保持锁定且失败广播单元格在本轮即释放）；恢复出块后两笔交易全部确认且惩罚输出归 `fiber2` 锁脚本，下轮巡检后剩余第 3 条旧承诺亦完成撤销追回 | 广播失败仅释放 `held_cells` 而未重置本轮 `cell_collector`，导致同轮后续通道因选币器残留锁定而饿死；或重置选币器后漏重新锁定已发交易输入导致双花冲突 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 瞭望塔交易构建或广播失败后释放手续费单元格
  - 构建失败（`WatchtowerFeeCellGuard` Drop 释放 `held_cells` 与本轮 `cell_collector`）
    - 失败 UDT 结算后释放单元格供同节点本币撤销惩罚使用（并随后自动补完 UDT 结算）：WT-FEE-REL-01 [primary] -> SPEC-01
    - 失败 UDT 结算后释放进程级 `held_cells` 供同节点并发 `open_channel` 使用：WT-FEE-REL-02 [primary] -> SPEC-01
    - 选币器返回尾部多余单元格时 `keep_tx_inputs` 仅锁定实际输入并立即释放多余单元格：[not_applicable] — 不符合用例偏好：真实 CKB 索引器凑足即止，外部无法稳定构造返回多余尾部单元格；已核查上游 Rust 单元测试 `test_failed_ckb_settlement_and_unused_trailing_cells_are_released`
    - 本币结算容量不足、签名错误、发前不变量校验失败等内部错误分支：[not_applicable] — 正常诚实节点外部不易稳定构造；已核查上游 Rust 单元测试 `test_failed_ckb_settlement_and_unused_trailing_cells_are_released` 与 `WatchtowerFeeCellGuard` Drop 实现
  - 广播失败（`release_watchtower_cells` 释放 `held_cells` 并重置重锁本轮 `cell_collector`）
    - 同轮第 1 条成功入池、第 2 条非 `-1107` 广播失败、第 3 条同轮立即复用释放单元格且不双花第 1 条输入：WT-FEE-REL-03 [primary] -> SPEC-02
    - 本地结算 `-1107`（已在池中）保持锁定、外部签名通道不触碰运营方 `held_cells`：[not_applicable] — 已有行为保持不变，由既有托管瞭望塔测试与上游单元测试守护
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：瞭望塔构建交易失败后立即释放已选纯本币手续费单元格
- Condition: 瞭望塔在构建撤销或结算交易（含 UDT 多轮选币）过程中已从选币器挑选纯本币手续费单元格，随后因容量不足（`Not enough capacity`）或其他构建错误返回失败。
- Expected: 选中的手续费单元格立即同时从进程级 `held_cells` 与本轮 `cell_collector` 释放（不继续占用 60 秒 `WATCHTOWER_PICK_HOLD_MS`），同一节点后续通道维权与并发 `open_channel` 出资可立即使用这些单元格，同时其他已发交易或并发开通道真正持有的单元格继续保持锁定。
- Observable: 在 `< 60s` 窗口内，后续通道撤销惩罚交易成功广播并确认上链（追回资金到诚实方锁脚本），或同节点 `open_channel` 成功广播确认并使双端进入 `ChannelReady`。
- Basis: [nervosnetwork/fiber#1963](https://github.com/nervosnetwork/fiber/pull/1963) (`crates/fiber-lib/src/watchtower/actor.rs`: `WatchtowerFeeCellGuard`, `release_watchtower_cells`, `build_revocation_tx`, `build_settlement_tx`)。
- Source: explicit
- Testing: required

### SPEC-02：瞭望塔广播交易失败后同步释放本轮选币器锁定并保护已发交易输入
- Condition: 同一轮瞭望塔巡检依次处理多个受监控通道，前序通道已成功广播交易并进入交易池，中间通道构建成功后在 `send_transaction` 收到非 `-1107` 错误而失败，后续通道紧随其后在同一轮巡检中需要手续费单元格。
- Expected: 中间通道广播失败后同时清除 `held_cells` 中的对应条目、重置本轮 `cell_collector` 并重新锁定所有其余仍真正持有的单元格（含前序已发交易输入与 funding 输入），使后续通道在同一轮内立即复用释放出的单元格完成广播，且与前序已发交易输入无交集。
- Observable: 在下一轮巡检周期到来前，CKB 交易池同时包含两笔撤销惩罚交易，两笔交易输入 outpoint 无交集，恢复出块后全部确认上链并归属诚实方锁脚本。
- Basis: [nervosnetwork/fiber#1963](https://github.com/nervosnetwork/fiber/pull/1963) (`crates/fiber-lib/src/watchtower/actor.rs`: `check_watch_channel`, `try_settle_commitment_tx`, `release_watchtower_cells`)。
- Source: explicit
- Testing: required

## 验证设计

- **独立预期（Oracle）**：直接通过 CKB RPC（`get_raw_tx_pool`、`get_transaction`、`get_live_cell`、`get_cells`）及双端 Fiber RPC（`list_channels`、链上 CKB/UDT 余额）独立验证：撤销交易是否消费攻击方旧承诺并把全额通道容量支付至诚实方锁脚本、交易池两笔并发撤销交易的输入 outpoint 集合交集为空、`open_channel` 双端进入 `ChannelReady`、以及补充本币后原 UDT 通道链上准确结出 `50 UDT`。
- **实际入口与观察**：通过未修改 `fnn` 公开 RPC、节点数据目录备份回滚/启停、标准 `ckb-cli` 钱包单元格整理与真实 CKB `v0.210.0` 链/交易池驱动；`WT-FEE-REL-03` 仅在本地 HTTP 代理层对第 2 次 `send_transaction` 注入真实 JSON-RPC 错误码 `-32000`，不触碰被测节点私钥、私有状态或测试专用构建钩子。
- **证明边界**：真实节点黑盒端到端层（真实 CKB `v0.210.0` 节点 + 索引器 + 交易池 + 真实 `fnn` 瞭望塔与开通道选币器）；修复前基线（`develop` `1fb7a58`）在全部 3 条用例下稳定触发超时失败，修复提交（`nervosnetwork/fiber#1963` `4b038ba`）稳定通过。
