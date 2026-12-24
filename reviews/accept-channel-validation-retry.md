# accept_channel 参数校验失败后保留待接受通道并支持重试

## 导读

- **这个改动要做什么**：接收方在手动调用 `accept_channel` 接受入站通道时，如果传入了不合法的参数，接口应直接返回参数校验错误，并保留该待接受通道请求，允许调用方修正参数后继续完成通道开通。
- **行为变化**：修复前，部分参数校验（如本地最大在途 TLC 数量超过上限 125、双边出资合计超过资产上限）发生在待接受记录已被移除之后，导致调用返回进程启动异常而非参数错误，同时永久销毁待接受请求，修正参数重试会报找不到临时通道 ID；修复后，所有入站接受参数均先完成校验再消费待接受记录，失败时保留原待接受请求，修正参数后可顺利重试开通。适用于包含 [nervosnetwork/fiber#1861](https://github.com/nervosnetwork/fiber/pull/1861) 的 FNN（已合入 `develop`）。
- **最怕出什么问题**：单次参数传错就毁掉对端发来的入站通道请求；失败后误伤同对端其他并发待接受请求；重试开通成功后在持久状态中残留旧临时 ID 的待接受记录或重启后状态异常。
- **能测到什么**：使用两个真实构建的 FNN 节点与 CKB dev 链，通过公开 `open_channel`、`list_channels(only_pending=true)`、`accept_channel`、`new_invoice`、`send_payment`、`get_invoice` RPC 及节点重启，在发起方和接收方双端独立验证 CKB 通道、xUDT 双边出资通道以及并发待接受与重启恢复行为。
- **测不到的**：
  - 接收方内部持久表中孤立待接受记录的直接键值检查：公开 `list_channels(only_pending=true)` 会跳过仅存持久表而不在待接受队列中的入站记录，无法在黑盒层直接读取内部存储键；纯内部实现，已核查上游 `nervosnetwork/fiber` 单元测试已覆盖。
  - 入站接受流程中子进程启动失败（非参数错误）后的回滚保留，以及与已有通道 ID 冲突时的早退分支：需注入内部进程故障或竞争状态，无法由正常公开接口稳定触发；纯内部防御路径，不作为黑盒用例。
  - 直接绕过网络层校验调用通道初始化时的费率上限校验：公开 `accept_channel` RPC 已在入口与网络层先后拦截超上限费率，黑盒无法绕过前置校验直达内部通道构造；纯内部防御一致性，不作为黑盒用例。

依据：[nervosnetwork/fiber#1861](https://github.com/nervosnetwork/fiber/pull/1861)（修复 [nervosnetwork/fiber#1855](https://github.com/nervosnetwork/fiber/issues/1855)），合入提交 `c859956fd207d9e2146d63c5ef1c959afce4acf6`（基线 `ee646fd588a24b95d504d45fbd40fb3311cdca42`）；`crates/fiber-lib/src/fiber/network.rs`、`crates/fiber-lib/src/fiber/channel.rs` 与 `crates/fiber-lib/src/rpc/channel.rs`。

## 需要你决定

- 无。预期行为来自 [nervosnetwork/fiber#1855](https://github.com/nervosnetwork/fiber/issues/1855) 与 [nervosnetwork/fiber#1861](https://github.com/nervosnetwork/fiber/pull/1861) 明确的入站接受参数校验与待接受请求保留契约。

## 用例

公共约定：`fiber1` 为发起方，`fiber2` 为接收方（通过 `fiber_auto_accept_channel_ckb_funding_amount: 0` 关闭 CKB 自动接受；xUDT 通道以低于默认 `auto_accept_amount` 的金额发起以保持手动接受）。两节点均使用仓库默认 `FiberConfigPath.CURRENT_DEV` 构建与 CKB dev 链。待接受列表等待上限 15 秒，通道就绪等待上限 120 秒，单笔付款等待上限 60 秒；`ACVR-01` 与 `ACVR-02` 共享同一 `SharedFiberTest` 节点对（每条创建独立通道，可单跑或换序），预计单条 30～60 秒；`ACVR-03` 含节点重启，在独立 `FiberTest` 类中运行，预计 1～2 分钟。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `ACVR-01` | - [x] `fiber2` 关闭自动接受；`fiber1` 发起 200 CKB 公开通道，确认双端 `only_pending=true` 均见同一临时 ID 后，`fiber2` 对该临时 ID 依次传入超上限 `max_tlc_number_in_flight=126`、使双边合计超过 `u64::MAX` 的 `funding_amount`、超 `u64::MAX` 的 `tlc_fee_proportional_millionths` 与 `funding_amount=0`，最后改用合法参数（200 CKB、`max_tlc_number_in_flight=100`、`tlc_fee_proportional_millionths=1000`）重试并完成一笔 10 CKB 发票付款 | 四次非法调用均明确拒绝且不返回 actor 启动 panic；每次失败后 `fiber1` 与 `fiber2` 的 `only_pending=true` 均保留该临时 ID；合法重试后双端均进入 `ChannelReady`、双端 `only_pending=true` 不再含该临时 ID、双方初始可用余额均为 100 CKB、`fiber2` 费率为 1000；10 CKB 付款 `Success`/`Paid` 且双端余额精确增减 10 CKB、无残留 TLC | `accept_channel` 参数校验失败误删待接受请求、返回内部启动异常或破坏对端待开通状态 | P0 |
| `ACVR-02` | - [x] 为 `fiber2` 准备同种 xUDT 资产；`fiber1` 以低于自动接受门槛的 100,000 单位发起 xUDT 公开通道，确认双端 `only_pending=true` 均见同一临时 ID 后，`fiber2` 依次传入使双边 UDT 合计溢出 `u128::MAX` 的 `funding_amount` 与 `max_tlc_number_in_flight=126`，最后以合法参数（50,000 UDT、`max_tlc_number_in_flight=100`）重试并完成一笔 10,000 UDT 发票付款 | 两次非法调用均明确返回参数错误且不返回 actor 启动 panic；每次失败后双端 `only_pending=true` 均保留该临时 ID；合法重试后双端均进入 `ChannelReady`、双端 `only_pending=true` 清空、双边 UDT 余额为 100,000 / 50,000；10,000 UDT 付款 `Success`/`Paid` 且双端 UDT 余额精确守恒 | xUDT 双边出资路径在总金额溢出或 TLC 上限超界时销毁待接受请求导致无法重试 | P0 |
| `ACVR-03` | - [x] `fiber2` 关闭自动接受；`fiber1` 并发发起两条 CKB 公开通道（200 CKB 与 300 CKB），确认双端均见两个临时 ID；`fiber2` 先对第一条依次用 `max_tlc_number_in_flight=126` 与总金额溢出调用 `accept_channel`，再用合法参数重试至双方就绪并验证旧临时 ID 不可重复接受，随后接受第二条至双方就绪，最后干净断开并重启 `fiber2` 重连后沿第一条通道完成 5 CKB 付款 | 第一条参数报错期间两条待接受请求在双端均完好保留；第一条重试就绪后第二条仍保持待接受，重复使用第一条旧临时 ID 被明确拒绝；第二条就绪后双端 `only_pending=true` 为空；重启 `fiber2` 并重连后双端两条通道均保持 `ChannelReady`、`only_pending=true` 仍为空（无旧临时 ID 复活），5 CKB 付款成功且双端余额精确守恒 | 单条接受校验失败串扰同对端并发待接受请求，或重试开通后在重启时暴露残留待接受记录/状态退化 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- `accept_channel` 参数校验失败后的待接受通道保留与重试
  - CKB 通道多类非法参数连续失败后保留、重试开通并完成付款：ACVR-01 [primary] -> SPEC-01, SPEC-02
  - xUDT 双边出资通道总量溢出与 TLC 上限失败后保留、重试开通并完成付款：ACVR-02 [primary] -> SPEC-01, SPEC-02
  - 同对端并发待接受隔离、旧临时 ID 消耗及重试开通后重启无残余：ACVR-03 [primary] -> SPEC-01, SPEC-02, SPEC-03
  - 内部持久表待接受记录键值直接核查：[not_applicable] — 不符合用例偏好：公开 `list_channels(only_pending=true)` 会过滤仅存持久表的入站 `WaitingForPeer` 记录，纯内部实现；已核查 `nervosnetwork/fiber` 上游 Rust 单测 `test_accept_channel_invalid_params_preserves_offer_and_allows_retry` 已直接断言持久表迁移且无旧键残留
  - `Actor::spawn_linked` 非参数启动异常回滚与同 ID 已有通道早退分支：[not_applicable] — 不符合用例偏好：需注入内部进程故障或竞争状态，无法经正常公开接口触发；纯内部防御路径
  - 绕过 RPC/网络层直达通道构造的费率上限校验：[not_applicable] — 不符合用例偏好：公开 RPC 与网络层已先拦截超上限费率，黑盒无法绕过前置校验；纯内部防御一致性
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：`accept_channel` 参数校验失败不得销毁待接受请求或破坏对端待开通状态
- Condition: 发起方与接收方处于正常连接状态，入站通道（CKB 或 xUDT）已进入待接受列表；接收方调用 `accept_channel` 时传入任一非法参数（如 `max_tlc_number_in_flight > 125`、双边 CKB 总出资超 `u64::MAX` 减去预留容量、双边 xUDT 总出资溢出 `u128::MAX`、`tlc_fee_proportional_millionths > u64::MAX` 或 `funding_amount` 低于最小预留）。
- Expected: `accept_channel` 返回参数错误（不触发子 actor 启动 panic），且该临时通道 ID（以及同对端其他待接受请求）在接收方与发起方双端均保持待接受状态。
- Observable: `accept_channel` RPC 错误响应，以及发起方与接收方双端 `list_channels(only_pending=true)` 的临时通道 ID 与 `NegotiatingFunding` 状态。
- Basis: [nervosnetwork/fiber#1855](https://github.com/nervosnetwork/fiber/issues/1855) 与 [nervosnetwork/fiber#1861](https://github.com/nervosnetwork/fiber/pull/1861)。
- Source: explicit
- Testing: required

### SPEC-02：修正非法参数后可对同一临时通道 ID 重试完成双端开通与付款
- Condition: 在满足 SPEC-01 的同一待接受通道上，接收方改用合法参数重新调用 `accept_channel`。
- Expected: 重试返回最终通道 ID，发起方与接收方双端在有界时间内进入 `ChannelReady`，双端 `only_pending=true` 不再包含该临时 ID，再次用旧临时 ID 调用 `accept_channel` 被拒绝，且该通道双端余额与费率符合配置并可正常完成真实付款。
- Observable: `accept_channel` 返回值、双端 `list_channels`（含 `only_pending=true` 与默认列表）、`get_payment`、`get_invoice` 及双端余额变化。
- Basis: [nervosnetwork/fiber#1855](https://github.com/nervosnetwork/fiber/issues/1855) 与 [nervosnetwork/fiber#1861](https://github.com/nervosnetwork/fiber/pull/1861)。
- Source: explicit
- Testing: required

### SPEC-03：并发待接受隔离与重试开通后的重启持久性
- Condition: 同一对端同时存在两条待接受通道，对第一条触发参数校验失败并修正重试开通，再接受第二条并重启接收方节点。
- Expected: 第一条的校验失败与重试不干扰第二条待接受请求；重启并重连后两条通道在双端仍保持 `ChannelReady`，双端 `only_pending=true` 均为空且不复活已消费的旧临时 ID，经重试建成的通道在重启后仍可正常付款。
- Observable: 重启前后双端 `list_channels`、`list_channels(only_pending=true)` 及重启后真实付款的终态与双端余额。
- Basis: [nervosnetwork/fiber#1861](https://github.com/nervosnetwork/fiber/pull/1861) 防止待接受记录生命周期破坏与重启后异常残留。
- Source: explicit
- Testing: required

## 验证设计

- **独立预期**：
  - `MAX_TLC_NUMBER_IN_FLIGHT = 125`、`u64::MAX = 2^64 - 1`、`u128::MAX = 2^128 - 1` 与 `DEFAULT_MIN_DEPOSIT_CKB = 100 CKB` 均为协议常量，独立构造边界越界输入（`126`、使 `local + remote > u64::MAX - total_reserved` 但单边 `< u64::MAX` 的 CKB 金额、使 `local + remote > u128::MAX` 的 UDT 金额、`2^64` 费率与 `0` 金额）。
  - 每次失败不仅断言抛错，还明确断言非 `Failed to spawn actor` / `Actor panicked`，并独立在发起方和接收方双端轮询/查询 `list_channels(only_pending=true)`，排除仅因网络断连、无效 ID 或提前丢弃造成的假通过。
  - 重试后必须等待双端均达到 `ChannelReady` 并实际完成一笔链下发票付款，分别核对双端余额增减、无残留 `pending_tlcs` 与发票状态 `Paid`。
- **实际入口与观察**：全部通过真实 FNN JSON-RPC（`open_channel`、`list_channels`、`accept_channel`、`new_invoice`、`send_payment`、`get_payment`、`get_invoice`）与正常进程启停驱动；反例在修复前基线 `ee646fd` 上直接复现 `Failed to spawn actor` 并销毁临时通道 ID，导致重试报 `No channel with temp id ... found`。
- **证明边界**：真实 FNN + CKB devnet 节点黑盒行为；`ACVR-01`–`ACVR-03` 证明队列保留、双端一致性、资金守恒与重启后无 pending 复活，不宣称直接读取 RocksDB/SQLite 内部 `ChannelOpenRecord` 键。
- **上游内部单测覆盖核查（AGENTS.md 集成无法覆盖项跟进）**：核查 `nervosnetwork/fiber` `c859956fd`（`crates/fiber-lib/src/fiber/tests/network.rs`）确认 `test_accept_channel_invalid_params_preserves_offer_and_allows_retry` 已覆盖 `max_tlc_number_in_flight > 125`、CKB 总出资溢出、`tlc_fee_proportional_millionths > u64::MAX`、`to_be_accepted_channels` 保留以及 `store.get_channel_open_record(&temp_id).is_none()` + `final_channel_id` 记录迁移断言。
