# `list_channels` 过滤已生效移除 TLC 用例

## 导读

- **这个改动要做什么**：让 `list_channels` 返回的正在处理列表（`pending_tlcs`）只保留尚未在本地处理完毕的在途款项——取消或失败且已处理完的款项会立刻退出该列表，还没处理完的继续显示，不再把仅留在通道内部等待后续承诺更新清理的历史失败条目继续当成“在途”展示给调用方。
- **行为变化**：
  - 改动前（实测对照范围：`v0.10.1`、`v0.11.0-rc3`）：持单（hold invoice）被取消或普通付款失败完成握手后，失败条目仍会留在通道状态中等待后续承诺更新时清理；只要通道保持空闲，调用 `list_channels` 就会一直把这些已移除条目列在 `pending_tlcs` 中（重启节点后依然可见），直到发生后续承诺更新才会消失。
  - 改动后（合入 [nervosnetwork/fiber#1893](https://github.com/nervosnetwork/fiber/pull/1893) `38c2f579` 的 `develop` 及后续包含该提交的版本）：只要取消或失败的移除已在本地生效，即使通道保持空闲、节点重启或从 `v0.10.1` 存量目录原地升级，`list_channels` 的 `pending_tlcs` 都会立即不再列出这些已移除条目；而仍在挂起、或已发起取消但尚未得到对端确认生效的款项仍会保留在列表中，待对端重连确认后再清空。对强关后通过 `include_closed` 查询已关闭通道的场景，链上结果本地生效后该条目同样会退出列表；若仍处于等待链上结算阶段且尚未本地应用，仍允许显示对端已移除状态。本次改动只影响 RPC 查询视图，不改变协议消息、承诺交易、余额口径与存储格式。
- **最怕出什么问题**：
  - 空闲通道批量或单笔取消持单、或普通付款失败后，`list_channels` 仍残留已移除条目，导致依赖 `pending_tlcs` 判空或计数的应用卡死或误判；
  - 同通道并存多笔持单时，取消部分持单误把仍在挂起的持单一起藏掉，或空闲重启后已移除条目重新回弹；
  - 过滤条件过宽，把对端离线期间刚取消、尚未获得对端确认生效的条目提前从 `pending_tlcs` 抹掉；
  - 多跳转发通道取消持单或转发普通付款失败后，中继节点入站或出站任意一侧在空闲状态下仍残留已移除条目；
  - 从 `v0.10.1` 存量目录原地升级后，磁盘中原先遗留的已确认移除条目未在升级后第一时间被过滤，或把仍挂起的合法持单误滤掉。
- **能测到什么**：在本地真实 CKB `v0.210.0` Devnet 与未修改 `release` 构型节点上，通过公开 RPC（`open_channel`、`new_invoice`、`send_payment`、`send_payment_with_router`、`cancel_invoice`、`list_channels`、`get_invoice`、`get_payment`、`list_peers`、`node_info`）与运维操作（节点停启重连、`v0.10.1` 原地迁移升级），覆盖直连空闲通道批量部分/全部取消与跨重启持久化、对端离线取消待确认保留及重连清空、多跳转发部分/全部取消与普通未知哈希失败四视角清空，以及 `v0.10.1` 存量残留与合法持单并存的原地升级过滤。
- **测不到的**：
  - 对端已确认移除但本地因内部查询失败而尚未应用移除效果的中间态（需注入内部组件故障，黑盒无法稳定构造；上游单元测试已覆盖“已获对端确认但尚未本地应用移除的条目仍留在列表中”这一过滤条件）。
  - 强关链上结算尾段中，链上结果刚完成对账落盘与尚未落盘之间的毫秒级竞态窗口（依赖精确控制内部时序，不符合黑盒回归偏好；强关 `include_closed` 的两种合法展示形态由现有强关回归与上游端到端用例承接）。

依据：[nervosnetwork/fiber#1893](https://github.com/nervosnetwork/fiber/pull/1893)（合并提交 `38c2f579a296f2924befe9365a37ebcbee67148c`，合入于 `v0.11.0-rc3` 之后的 `develop`）· [nervosnetwork/fiber#1880](https://github.com/nervosnetwork/fiber/issues/1880) · [nervosnetwork/acceptance-internal#1861](https://github.com/nervosnetwork/acceptance-internal/issues/1861) · [rpc/channel.rs](https://github.com/nervosnetwork/fiber/blob/38c2f579a296f2924befe9365a37ebcbee67148c/crates/fiber-lib/src/rpc/channel.rs#L707-L726) · [channel.rs](https://github.com/nervosnetwork/fiber/blob/38c2f579a296f2924befe9365a37ebcbee67148c/crates/fiber-lib/src/fiber/channel.rs#L8879-L8889) · [fiber-json-types/channel.rs](https://github.com/nervosnetwork/fiber/blob/38c2f579a296f2924befe9365a37ebcbee67148c/crates/fiber-json-types/src/channel.rs#L530-L532) · 上游单测 `pending_tlcs_include_confirmed_removals_until_applied` 与 `test_cancel_hold_invoice_fails_pending_tlcs` · 上游 Bruno E2E `31-verify-payer-final-channel-state.bru` · 既有测试兼容适配 PR [nervosnetwork/fiber-py-integration-test#191](https://github.com/nervosnetwork/fiber-py-integration-test/pull/191)（`OPEN`）· `LIST-TLC-01`～`04` 共 4/4 用例均已完成自动化映射并在真实节点实跑验证。

## 需要你决定

无（已于 G1 经用户确认：1. `LIST-TLC-02` 按源码观察的离线取消重启保留与重连自动回传 `InvoiceCancelled` 预期收口；2. 与 [fiber-py-integration-test#191](https://github.com/nervosnetwork/fiber-py-integration-test/pull/191) 保持分工，本批 Draft PR 仅新增 `LIST-TLC-01`～`04`，不重复改动 `#191` 适配的 7 个既有测试文件）。

## 用例

公共约定：在本地 CKB `v0.210.0` Devnet 上运行未修改的 `release` 构型节点——目标版本为包含 `fiber#1893`（`38c2f579`）的 `CURRENT_DEV`（本次本地验证使用基于 `origin/develop` `07ad446` 编译的 `release` 构建，同时保留 `v0.11.0-rc3` `6867d81` 作负向对照），升级对照使用 `V0101_DEV`。默认公开 CKB 通道（`1000 CKB / 0`，金额单位 Shannon，`1 CKB = 100_000_000 Shannon`）；持单（hold invoice）通过仅传 `payment_hash` 创建，并在涉及停启/迁移的场景显式设置足量 `expiry`（如 `3600s`）、`final_expiry_delta`（如 `43_200_000 ms`）与付款 `timeout`（如 `600s`），确保停启窗口远早于到期时间。所有通道核对均按原 `channel_id` 精确匹配通道记录，显式要求响应包含 `pending_tlcs` 字段且为列表，并逐条比对 `payment_hash`、方向（`Outbound`/`Inbound`）、`amount`、状态与列表条数（不用集合去重掩盖重复条目）；列表清空与 `offered_tlc_balance` / `received_tlc_balance` 归零分两套独立断言，各端/各视角使用有界轮询（默认上限 120s）独立收敛；停启重连时，重启监听方（如 `LIST-TLC-01`、`LIST-TLC-04`）由原建连发起方先显式断连再停机；模拟出站发起方离线（`LIST-TLC-02`）则直接停止原出站发起方并确认原进程退出与对端 `list_peers` 移除该节点；停机后等待无 `SO_REUSEADDR` 端口可绑定（上限 120s），重连时均由原发起方重拨并经 `wait_channel_peer_connect` 确认建连，避免 Linux `TIME_WAIT` 干扰。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LIST-TLC-01` | - [x] 直连公开通道 A→B（`1000 CKB / 0`，记录原 `channel_id` 与双端初值余额），B 创建 3 笔不同金额的 hold invoice（`H1` 1 CKB、`H2` 2 CKB、`H3` 3 CKB），A 先发齐全部 3 笔并等 B 侧 3 张发票均 `Received`：① 在双端按原 `channel_id` 核对挂单期列表与在途金额；② B 连续调用 `cancel_invoice(H1)` 与 `cancel_invoice(H2)`（中间不等待第一笔结束、保留 `H3`，全程不发新付款），等 `H1`/`H2` 终态后在双端检查；③ B 再取消 `H3`（通道保持彻底空闲、不发新付款），等 `H3` 终态后在双端检查；④ 通道仍空闲时先由 A 断连再停止并重启 B，由 A 重连 B 恢复通道（不发新付款）后复查双端；⑤ 最后在同通道发起 1 笔 `1 CKB` 普通付款并结清（约 40–75s）。 | ① 挂单期 A/B 双端原通道 `pending_tlcs` 均恰有 3 条记录，逐条匹配 `H1`/`H2`/`H3` 的 `payment_hash`、方向（A `Outbound` / B `Inbound`）、金额（1/2/3 CKB）与 `Committed` 状态，且 A `offered_tlc_balance` 与 B `received_tlc_balance` 均为 `6 CKB`；② 连续取消 `H1`/`H2` 后，A 侧 `H1`/`H2` 付款均 `Failed`（`failed_error == "InvoiceCancelled"`、无原像），B 侧两张发票均 `Cancelled`，有界轮询下 A/B 双端原通道 `pending_tlcs` 均收敛为恰有 1 条记录且精确匹配 `H3` 原 `id`（方向/金额 `3 CKB`/`Committed`，`H1`/`H2` 均已消失、无 `RemoveAckConfirmed` 残留），在途余额精确 `3 CKB`；③ 取消 `H3` 后，A 侧 `H3` 付款 `Failed`（`InvoiceCancelled`、无原像）、B 侧发票 `Cancelled`，在任何新付款之前有界轮询下 A/B 双端原通道 `pending_tlcs == []`、在途余额均 `0`、双端 `local_balance`/`remote_balance` 精确恢复初值；④ 空闲重启 B 并重连后，A/B 双端原通道仍 `ChannelReady` 且 `pending_tlcs == []`、全部余额与在途字段不变；⑤ 后续 `1 CKB` 普通付款 `Success`、发票 `Paid`、双端余额精确变化 `±1 CKB` 且 `pending_tlcs == []`、在途均 `0`。 | 空闲通道批量取消持单后 `pending_tlcs` 仍残留已移除条目、部分取消误藏未取消持单，或空闲重启从磁盘重载状态后已移除条目重新暴露。 | P0 |
| `LIST-TLC-02` | - [x] 直连公开通道 A→B（`1000 CKB / 0`，记录原 `channel_id` 与双端初值余额），B 创建 1 笔显式足量有效期的 `2 CKB` hold invoice `H_off` 并由 A 付款至 B 侧 `Received`、双端原通道 `pending_tlcs` 均恰见该 1 条 `Committed` 记录（记录原 `tlc["id"]`）：① 停止付款方 A 并确认进程退出且 B 的 `list_peers` 不含 A；② 在 A 持续离线期间由 B 调用 `cancel_invoice(H_off)` 后查询 B 原通道，再保持 A 离线停止并重启 B 后复查 B 原通道；③ 重启 A 并由 A 重连 B（全程不发新付款），等待离线取消握手完成并检查双端空闲视图（约 45–80s）。 | ① A 停机后 B 的 `list_peers` 移除 A；② A 离线期间 `cancel_invoice(H_off)` 成功后，B 侧发票进入 `Cancelled`；重启 B 前与重启 B 后（A 始终离线），B 侧原 `channel_id` 的 `pending_tlcs` 均恰有 1 条记录且为原 `tlc["id"]`、`payment_hash == H_off`、`Inbound` 方向、`amount == 2 CKB`（不指定特定中间状态名，但非 `RemoveAckConfirmed`），且 `received_tlc_balance == 2 CKB`；③ A 重启重连 B 后无需新付款，A 侧 `get_payment(H_off)` 收敛为 `Failed` 且 `failed_error == "InvoiceCancelled"`（无原像，排除超时失败），双端原通道恢复 `ChannelReady`，有界轮询下 A/B 双端 `pending_tlcs == []`、在途余额均 `0` 且双端余额精确恢复初值。 | 过滤条件过宽导致尚未获对端确认生效的移除条目提前从 `pending_tlcs` 消失，或对端重连完成取消握手后空闲通道未自动清空 `pending_tlcs`。 | P0 |
| `LIST-TLC-03` | - [x] 搭建三节点双跳公开通道 A→B→C（`A-B` 与 `B-C` 各 `1000 CKB / 0`，同步路由图，记录原 `channel_ab`/`channel_bc`、B 侧费率 `tlc_fee_proportional_millionths` 与四视角初值余额）：① C 创建 2 笔 `1 CKB` hold invoice（`M1`、`M2`），A 经 `build_router` + `send_payment_with_router` 显式走 A→B→C 发齐两笔，确认 C 两张发票 `Received` 且 A 出站、B 入站、B 出站、C 入站 4 份原通道记录均恰有 2 条 `Committed` TLC；② C 先仅取消 `M1`（保留 `M2`，不发新付款），等 `M1` 终态后核对全部 4 视角；③ C 再取消 `M2`（不发新付款），等 `M2` 终态后核对全部 4 视角；④ A 再经同路由发 1 笔 `keysend=False`、C 侧不存在发票的随机 `payment_hash` 普通付款（`1 CKB`），验证普通非持单失败后不发新付款下的 4 视角；⑤ 最后发 1 笔 `1 CKB` 正常多跳付款并结清（约 50–85s）。 | ① 挂单期 4 视角原通道 `pending_tlcs` 均恰有 2 条记录，逐条匹配 `M1`/`M2` 的哈希、方向与金额（`A-B` 含路由费、`B-C` 为 `1 CKB`）；② 仅取消 `M1` 后，A 侧 `M1` `Failed`（`InvoiceCancelled`、无原像）、C 侧 `M1` `Cancelled`，有界轮询下 4 视角原通道 `pending_tlcs` 均收敛为恰有 1 条记录且精确匹配 `M2` 原 `id`；③ 再取消 `M2` 后，A 侧 `M2` `Failed`（`InvoiceCancelled`、无原像）、C 侧 `M2` `Cancelled`，空闲状态下有界轮询 4 视角原通道 `pending_tlcs == []`、在途余额均 `0`、三端余额精确回初值；④ 未知哈希普通付款在 A 侧 `Failed`（`failed_error == "IncorrectOrUnknownPaymentDetails"`、无原像），`B-C` 双端 `latest_commitment_transaction_hash` 相对步骤 ③ 均发生变化（证明 TLC 确已到达 C 并被拒收移除），且空闲状态下 4 视角原通道 `pending_tlcs == []`、在途余额均 `0`、三端余额不变；⑤ 后续 `1 CKB` 正常多跳付款 `Success`、C 发票 `Paid`，`A-B` 余额变动精确等于 `1 CKB + 按 B 费率独立计算的路由费`、`B-C` 余额变动精确等于 `1 CKB`，4 视角 `pending_tlcs == []` 且两跳保持 `ChannelReady`。 | 多跳转发取消持单或普通非持单付款失败后，中继入站/出站或端到端空闲通道仍残留已移除条目，或部分取消误影响同通道其余转发持单。 | P1 |
| `LIST-TLC-04` | - [x] 基于不预启多余当前节点的迁移基类启动两台 `V0101_DEV` 节点（`old_a`→`old_b` 公开 V2 通道 `1000 CKB / 0`，核对双方 `node_info.features` 含 `CHANNEL_V2`，记录原 `channel_id`、`channel_outpoint` 与双端初值余额）；`old_b` 创建 3 笔显式足量有效期的 `1 CKB` hold invoice（`C1`、`C2` 拟取消，`H_keep` 保留作正对照）并由 `old_a` 发齐至均 `Received` 且双端 `Committed`：① `old_b` 连续取消 `C1`/`C2`（保留 `H_keep`，不发新付款），等 `old_a` 侧 `C1`/`C2` 均 `Failed` 后在 `old_b` 查原通道，再断开并停掉 `old_a` 与 `old_b`、用原 `V0101_DEV` 离线重启 `old_b`（未重连前）复查确认残留确已落盘可读回；② 停止 `old_b`，经 `migrate_stopped_store` 原地升级至含 `#1893` 的 `CURRENT_DEV` 启动，**在 `old_a` 仍停机未重连前**立即查 `new_b` 原通道；③ 启动 `old_a`（`V0101_DEV`）重连 `new_b`（`CURRENT_DEV`），恢复 `ChannelReady` 后由 `new_b` 取消 `H_keep`（不发新付款）复查 `new_b` 原通道，最后由 `old_a` 向 `new_b` 发起 1 笔 `1 CKB` 普通付款（约 55–95s）。 | ① 升级前 `old_b`（`V0101_DEV`）在通道空闲时及 `V0101_DEV` 离线重启读回后，原 `channel_id` 的 `pending_tlcs` 均同时包含正对照 `H_keep`（原 `tlc["id"]`、`Inbound: Committed`、`1 CKB`）与至少 1 条来自 `{C1, C2}` 且哈希/方向精确匹配的 `{"Inbound": "RemoveAckConfirmed"}` 残留（复现 `#1880`），而 `received_tlc_balance == 1 CKB`；② `old_b` 原地升级至 `CURRENT_DEV` 启动后、**`list_peers` 为空且无任何新承诺更新前**，原 `channel_id` 与 `channel_outpoint` 保持不变，`pending_tlcs` 立即不再包含 `C1`/`C2`（所有 `RemoveAckConfirmed` 残留均被过滤）且**恰保留 1 条 `H_keep`**（原 `tlc["id"]`、`Inbound: Committed`、`1 CKB`、`received_tlc_balance == 1 CKB`）；③ `old_a` 重连 `new_b` 恢复 `ChannelReady` 与双端在线后，取消 `H_keep` 使 `old_a` 侧 `H_keep` `Failed` 且 `new_b` 空闲原通道 `pending_tlcs == []`、余额回到初值；随后 `old_a`→`new_b` 混跑 `1 CKB` 普通付款 `Success`、发票 `Paid`、双端余额精确变化 `±1 CKB` 且 `new_b` `pending_tlcs == []`。 | 从 `v0.10.1` 原地升级到新版本后，磁盘中遗留的已确认移除 TLC 未被第一时间过滤、过滤误伤仍在途的合法持单，或新旧混跑破坏通道恢复与正常付款。 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- `list_channels().pending_tlcs` 过滤本地已生效的移除 TLC（持单取消、普通失败与旧库升级）
  - 直连空闲通道批量持单连续部分取消（保留未取消项）、全部取消清空、空闲重启不回弹与后续结清：`LIST-TLC-01` [primary] -> `SPEC-01`
  - 多跳转发空闲通道部分/全部取消持单、普通未知哈希拒收失败（`IncorrectOrUnknownPaymentDetails`）四视角清空与按费率守恒的后续转发：`LIST-TLC-03` [primary] -> `SPEC-01`
  - `v0.10.1` 存量残留 `RemoveAckConfirmed` 与合法 `Committed` 持单并存目录原地升级至新版本（未重连前即过滤残留并保留合法持单，重连后混跑正常）：`LIST-TLC-04` [primary] -> `SPEC-01`
- `list_channels().pending_tlcs` 保留尚未在本地完成移除生效的 TLC
  - 对端离线期间取消持单仍保留于 `pending_tlcs`（含本端重启），对端重连确认后空闲双端清空：`LIST-TLC-02` [primary] -> `SPEC-02`
  - 对端已确认但本地绑定付款结果瞬时失败而尚未应用移除效果：[not_applicable] — 不符合用例偏好：需注入内部 actor 故障，黑盒无法稳定构造；上游 Rust 单元测试 `pending_tlcs_include_confirmed_removals_until_applied` 已覆盖“已确认但未本地应用时仍保留”的过滤条件
- 强关通道 `list_channels(include_closed=true)` 的 `pending_tlcs` 查询契约
  - 强关后链上结算本地应用前/后两种合法展示（未应用且处于 `WAITING_ONCHAIN_SETTLEMENT` 时允许 `Outbound: RemoteRemoved`，应用后允许省略）：[not_applicable] — 强关链上落盘精确竞态窗口不符合黑盒偏好；两种合法结果已由上游 Bruno E2E `31-verify-payer-final-channel-state.bru` 与开放中 PR `fiber-py-integration-test#191` 适配后的 `watch_tower_wit_tlc` 既有回归覆盖（见 `SPEC-03`）
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：已本地生效的失败/取消移除 TLC 不再出现在 `list_channels().pending_tlcs`
- Condition: 通道内发生持单取消或普通付款失败（包括直连批量/部分取消、多跳转发取消与未知哈希拒收失败，以及 `v0.10.1` 存量目录中已落盘的失败移除记录原地升级），移除结果已在本地生效，通道随后保持空闲（不触发后续承诺更新）或节点重启。
- Expected:
  - 已本地生效移除的 TLC 立即不再出现在相关各方原 `channel_id` 的 `list_channels().pending_tlcs` 中，不再以 `RemoveAckConfirmed` 形态残留；
  - 同通道内尚未取消或仍在途的其他 `Committed` TLC 保持精确条数、ID、方向与金额可见；
  - 空闲重启或从 `v0.10.1` 原地升级启动（未重连前）后，已移除 TLC 不会重新出现在 `pending_tlcs` 中；
  - 通道余额与 `offered_tlc_balance` / `received_tlc_balance` 准确恢复，且同通道后续新支付不受影响。
- Observable: 各参与方 `list_channels({})` 按原 `channel_id` 返回的 `pending_tlcs`（存在性、条数、每条 `id`/`payment_hash`/`amount`/`status`）、`offered_tlc_balance`、`received_tlc_balance`、`local_balance`、`remote_balance`、`latest_commitment_transaction_hash`、`state.state_name`，配合 `get_invoice`、`get_payment`、`list_peers` 与 `node_info`。
- Basis: [nervosnetwork/fiber#1893](https://github.com/nervosnetwork/fiber/pull/1893) · [nervosnetwork/fiber#1880](https://github.com/nervosnetwork/fiber/issues/1880) · [rpc/channel.rs](https://github.com/nervosnetwork/fiber/blob/38c2f579a296f2924befe9365a37ebcbee67148c/crates/fiber-lib/src/rpc/channel.rs#L707-L726) · [channel.rs](https://github.com/nervosnetwork/fiber/blob/38c2f579a296f2924befe9365a37ebcbee67148c/crates/fiber-lib/src/fiber/channel.rs#L8879-L8889) · [fiber-json-types/channel.rs](https://github.com/nervosnetwork/fiber/blob/38c2f579a296f2924befe9365a37ebcbee67148c/crates/fiber-json-types/src/channel.rs#L530-L532)
- Source: explicit
- Testing: required

### SPEC-02：尚未在本地生效的移除 TLC 仍须保留在 `list_channels().pending_tlcs`
- Condition: 通道内存在已承诺的持单 TLC，对端离线期间收款方调用 `cancel_invoice`（尚未收到对端承诺确认、本地尚未应用移除），随后收款方重启，最后对端重新上线并重连完成移除握手且通道保持空闲。
- Expected:
  - 对端离线且移除尚未完成确认生效前（含收款方重启后），收款方原 `channel_id` 的 `list_channels().pending_tlcs` 仍包含原 `tlc["id"]` 与 `payment_hash` 的入站记录（非 `RemoveAckConfirmed`）且 `received_tlc_balance` 保持原金额；
  - 对端重启重连后，无需新付款，付款方该笔支付因 `InvoiceCancelled` 失败（无原像），双端原 `channel_id` 的 `pending_tlcs` 自动清空为 `[]` 且在途金额归零、余额恢复。
- Observable: 离线期与重启后收款方 `get_invoice`、`list_peers`、`list_channels({})` 的原通道 `pending_tlcs` 与 `received_tlc_balance`；重连后付款方 `get_payment`（`status`/`failed_error`/`payment_preimage`）与双端 `list_channels({})` 原通道 `pending_tlcs`、在途金额与双端余额。
- Basis: [nervosnetwork/fiber#1893](https://github.com/nervosnetwork/fiber/pull/1893) · [fiber-json-types/channel.rs](https://github.com/nervosnetwork/fiber/blob/38c2f579a296f2924befe9365a37ebcbee67148c/crates/fiber-json-types/src/channel.rs#L530-L532) · [channel.rs](https://github.com/nervosnetwork/fiber/blob/38c2f579a296f2924befe9365a37ebcbee67148c/crates/fiber-lib/src/fiber/channel.rs#L8879-L8889) · [network.rs](https://github.com/nervosnetwork/fiber/blob/38c2f579a296f2924befe9365a37ebcbee67148c/crates/fiber-lib/src/fiber/network.rs#L4696-L4706) · [network.rs](https://github.com/nervosnetwork/fiber/blob/38c2f579a296f2924befe9365a37ebcbee67148c/crates/fiber-lib/src/fiber/network.rs#L6002-L6008)（注：离线重连回传 `InvoiceCancelled` 路径已于 G1 经人工确认收口）
- Source: explicit
- Testing: required

### SPEC-03：强关通道通过 `list_channels(include_closed=true)` 查询时的 `pending_tlcs` 合法形态
- Condition: 含在途 TLC 的通道执行强关并在链上结算，调用方通过 `list_channels(include_closed=true)` 查询原 `channel_id`。
- Expected: 原强关通道记录存在且 `state.state_name == "Closed"`；一旦链上结算结果在本地应用完成，该 TLC 不再出现在 `pending_tlcs` 中；若该 TLC 仍出现在 `pending_tlcs` 中，则原通道必须仍带有 `WAITING_ONCHAIN_SETTLEMENT` 标志且该条目的付款方状态为 `Outbound: RemoteRemoved`。
- Observable: `list_channels(include_closed=true)` 返回的原通道 `state.state_name`、`state.state_flags` 与 `pending_tlcs`。
- Basis: [nervosnetwork/fiber#1893](https://github.com/nervosnetwork/fiber/pull/1893) · [31-verify-payer-final-channel-state.bru](https://github.com/nervosnetwork/fiber/blob/38c2f579a296f2924befe9365a37ebcbee67148c/tests/bruno/e2e/watchtower/force-close-mpp/31-verify-payer-final-channel-state.bru#L46-L62)
- Source: explicit
- Testing: not_tested — 强关链上落盘精确竞态窗口不符合黑盒偏好；已由上游 Bruno E2E 与开放中 PR `fiber-py-integration-test#191` 适配后的 `watch_tower_wit_tlc` 既有强关回归覆盖，不新增重复用例

## 验证设计

- 独立预期：每条用例按显式创建的已知 `payment_hash`、金额、路由费率与原通道初始余额构建独立预期，按原 `channel_id` 精确匹配通道，要求 `pending_tlcs` 字段存在并逐条核对条数、ID、哈希、方向、金额及状态（不靠集合去重或仅靠在途余额归零替代列表清空断言）；多跳后续支付按中继 `tlc_fee_proportional_millionths` 独立计算上游 `本金 + 路由费` 与下游 `本金`。
- 实际入口与观察：全部经真实节点公开 JSON-RPC 与真实停启/`migrate_stopped_store` 驱动；已对 `LIST-TLC-01` 在不含 `#1893` 的 `v0.11.0-rc3`（`6867d81`）上于任何后续付款之前完成负向对照，确认失败精确命中 `pending_tlcs` 残留 `RemoveAckConfirmed` 的断言（`LIST-TLC-04` 也在升级前原地确认 `v0.10.1` 复现该残留并经 `v0.10.1` 离线重启读回）；全部 4 条用例均已在含 `38c2f579` 的 `develop`（`07ad446`）`release` 构建上实跑通过。
- 证明边界：在真实 `ckb v0.210.0` Devnet + 未修改 `release` 构型 `fnn`（含 `#1893` 的 `develop` 构建、`v0.11.0-rc3` 负对照与 `v0.10.1` 升级基线）上验证外部可观察 RPC 视图与重启/迁移一致性；不依赖内部存储直读或测试钩子。
- 复用与落点：已排查目标目录 `test_cases/fiber/devnet/list_channels/`（`test_list_channels.py`、`test_only_pending.py`、`test_pending_channel_filter.py`）、`test_cases/fiber/devnet/cancel_invoice/test_cancel_invoice.py`（其 `test_batch_cancel` 使用带原像发票并逐笔发完即取消，不能直接复用为“多笔同时挂起的持单”）与 `test_cases/fiber/devnet/migration/`（`test_pending_hold_invoice_migration.py::TestPendingHoldInvoiceMigration(MigrationFiberTest)`）。采用最小化两处落点、不新建文件或测试类：
  1. `LIST-TLC-01`、`LIST-TLC-02`、`LIST-TLC-03` 并入现有 `test_cases/fiber/devnet/list_channels/test_list_channels.py::TestListChannels(FiberTest)`（已接入 `Makefile:68` 与 `fiber.yml` 的 `fiber_test_get_invoice_graph_channels_graph_nodes_list_channels_new_invoice`）；`FiberTest` 每方法隔离数据但复用端口，重启用例显式按原发起方重连并在停启时等待端口可绑定或轮换重启端口以规避 Linux `TIME_WAIT`。
  2. `LIST-TLC-04` 并入现有 `test_cases/fiber/devnet/migration/test_pending_hold_invoice_migration.py::TestPendingHoldInvoiceMigration(MigrationFiberTest)`（已接入 `Makefile:75` 与 `fiber.yml` 的 `fiber_test_migration`），避免 `FiberTest` 默认多启两台 `CURRENT_DEV` 节点，并复用 `migrate_stopped_store` 与 `CHANNEL_V2`/足量有效期检查模式。
  3. 上述两处文件均不与开放中的 [fiber-py-integration-test#191](https://github.com/nervosnetwork/fiber-py-integration-test/pull/191) 冲突；受 `#1893` 影响的 7 个既有测试文件（`test_payment_hash.py`、`test_pr1672_forwarded_local_invoice.py`、`test_force_close_mpp.py` 等）由 `#191` 统一适配，本批 Draft PR 保留 CI 切换至含 `38c2f579` 构建及既有套件对齐的合入门槛。
