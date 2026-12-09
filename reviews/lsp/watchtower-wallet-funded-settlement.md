# 托管 Watchtower 强关后的钱包出资结算

## 导读

托管通道强关后，Watchtower 读链并提供待签交易。收到小额 CKB 或 UDT 的租户需要用自己的 CKB 补足收款 Cell 的容量及矿工费，才能把款领回钱包。PR #1783 将这项工作交给租户钱包，运营方无需在目标结算交易里出资。本批验收覆盖预先备资后领取小额 CKB 和 UDT，以及小额 CKB 收款人在强关时没有备用 Cell、收到待签请求后才充值的情况。三条用例都从 CKB 链上核对到账和出资归属。

依据为 [Discord 中的结算设计与 1 CKB 示例](https://discord.com/channels/870891180035031071/1509735264216551514/1575098248668905553)、[Fiber PR #1783](https://github.com/nervosnetwork/fiber/pull/1783) 和 [v0.11.0-rc2 SDK 的结算约定](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lsp-sdk/README.md#L253-L266)。测试仓库基线为 `v0.11.0` 的 `9aad8ccce`，被测 FNN 为该分支 CI 默认构建的 Fiber `v0.11.0-rc2`（`b6f722f5a`）。

余额足够时从收款额扣费、超时退款、重试和订阅，属于其他可单独验收的场景。

## 需要你决定

三条用例及链上验收标准已确认，首条自动化的代码和断言已通过评审。 [LSP-WATCHTOWER-05 测试代码](../../test_cases/fiber/devnet/watch_tower/test_hosted_watchtower_settlement.py)

## 用例

付款节点经 Public T 向托管租户付款。付款节点与 Public T 之间有对应资产的普通通道，租户与 Public T 之间有对应资产的私有 V2 外部签名通道。每条用例独立创建发票和通道，结算用的纯 CKB Cell 与开通道资金分开。CKB 用例的出资输入为 100 CKB，与 1 CKB 领取额合并到一个租户收款输出。预先备资场景在强关前保留该 Cell，后充值场景在收到待签请求后才通过独立钱包正常转账取得该 Cell。UDT 用例预留 300 CKB，以容纳 Simple UDT 收款、CKB 找零和手续费。UDT 用例使用同一 Simple UDT 类型脚本，先通过一笔方向相反且已完成的 UDT 付款给 Public T 准备出账余额，再建立目标付款的观察基线。 [上游多资产流动性准备](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/tests/bruno/e2e/lsp-multi-asset/README.md#L13-L22)

每条用例都先授权该发票的哈希、资产、准确金额和有效期，再用付款哈希创建 hold invoice。发票进入 `Received` 后，通过公开通道查询核对同一哈希的已承诺入账 TLC。此时停止 devnet 后台挖矿，由 Public T 调用 `shutdown_channel(force=true)`。等 CKB 交易池出现花费该通道 funding outpoint 的承诺交易，在它仍未上链时通过钱包 SDK 授权释放原像，仅向租户自己的 Watchtower 调用公开 `create_preimage`。随后出块确认该承诺交易，读取确认区块的 epoch，用 CKB RPC `generate_block` 推进到入账 TLC 可领取的窗口（承诺 Cell 确认后经过三分之一承诺延迟）。等待待签请求，待租户有可用的补资输入后提交完整交易，观察它进入交易池，再出块确认该领取交易。使用可从公开配置设定的 3 秒 Watchtower 扫描周期、1 epoch 承诺延迟和足够的 TLC 到期余量。该延迟沿用上游托管领取用例，并容许 RC2 路由接受的 4 小时通道转发时限。目标领取确认前将链高控制在完整承诺延迟以内，隔开 Public T 自己的到期余额结算。表中耗时为初估，均不计编译。通过公开读接口轮询付款和链上状态。通用轮询默认等待 120 秒，超时会报告正在等待的步骤。 [上游钱包原像授权和出块顺序](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/tests/bruno/e2e/lsp-remote-signer-watchtower-preimage/README.md#L3-L11)

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-WATCHTOWER-05` | - [x] 租户收到尚未到期的 1 CKB 持单 TLC，Public T 强关；租户注册原像，使用独立的纯 CKB Cell 补足交易并提交（约 4–6 分钟） | Watchtower 发出该 TLC 的 `ExternalFundingRequired` 并广播获签交易；链上确认租户净收 1 CKB 减矿工费，仅租户 Cell 补资，运营方备用 Cell 仍可花费 | 小额 TLC 因收款 Cell 容量不足无法领取，或结算动用运营方资金 | P0 |
| `LSP-WATCHTOWER-06` | - [x] 租户收到尚未到期的 10 个最小单位 Simple UDT 持单 TLC，Public T 强关；租户注册原像，用独立的纯 CKB Cell 补足交易并提交（约 6–9 分钟） | Watchtower 发出该 TLC 的 `ExternalFundingRequired` 并广播获签交易；链上确认租户足额收到同类型 UDT 且 CKB 净付仅为矿工费，后继承诺 Cell 保留原 CKB 容量，运营方备用 Cell 仍可花费 | UDT 收款 Cell 缺容量导致无法领取，资产类型或数量错付，或结算动用运营方资金 | P0 |
| `LSP-WATCHTOWER-07` | - [x] 租户收到尚未到期的 1 CKB 持单 TLC，Public T 强关时租户无可用纯 CKB Cell；租户注册原像，收到目标 TLC 的待签请求后才向自己钱包充值 100 CKB（约 5–8 分钟） | 租户在原请求过期前确认充值并用新 Cell 补资，提交同一请求并获 `Applied`；链上确认租户净收 1 CKB 减矿工费，运营方备用 Cell 仍可花费 | 首次查询时缺少资金，充值后仍无法处理原待签请求或实际到账 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 托管外部签名通道强关后，钱包出资领取已承诺的入账 TLC
  - 标准收款 Cell 容量大于 CKB 领取额，钱包补齐容量后小额到账：LSP-WATCHTOWER-05 [primary] -> SPEC-01, SPEC-02
  - 新 UDT 收款 Cell 需要额外 CKB，钱包补齐后按原类型足额到账：LSP-WATCHTOWER-06 [primary] -> SPEC-01, SPEC-03
  - 强关时没有备用 Cell，待签请求出现后充值并用原请求领取小额 CKB：LSP-WATCHTOWER-07 [primary] -> SPEC-01, SPEC-02, SPEC-04
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：租户为目标结算交易出资并取得链上确认
- Condition: 托管通道需要外部结算签名并存在已满足链上领取条件的入账 TLC，租户在提交前取得独立的可花费 CKB Cell。
- Expected: Watchtower 提供尚未加入租户备用 Cell 的交易模板，客户端把自己的出资输入和收款脚本补入模板并签名，Watchtower 验收并广播，附加资金输入归该租户。
- Observable: `ExternalFundingRequired` 中绑定目标 TLC 的模板和有效期、`submit_watchtower_signature` 的 `Applied` 回执、CKB 上新确认的目标交易，以及新鲜查询确认仍为 live 的运营方备用 Cell。
- Basis: [PR #1783](https://github.com/nervosnetwork/fiber/pull/1783) · [钱包组装和提交顺序](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lsp-sdk/README.md#L257-L266)
- Source: explicit
- Testing: required

### SPEC-02：小额 CKB TLC 的真实到账
- Condition: 入账 TLC 的领取额小于租户标准 secp256k1 收款 Cell 的最低容量，租户能用自有 CKB 输入补足缺口和矿工费。
- Expected: 租户钱包在目标交易中的 CKB 净增量等于领取额减实际矿工费；补足输出容量的资金仍由租户控制。
- Observable: 目标原像领取交易的承诺来源、租户附加输入，以及合并领取额与找零的单一租户收款输出的锁脚本和容量。
- Basis: [Discord 中的 1 CKB 示例](https://discord.com/channels/870891180035031071/1509735264216551514/1575098248668905553) · [上游小额 CKB 进程内测试](https://github.com/nervosnetwork/fiber/blob/d74f5bbb3a8950288ab51ecdd6880ce1e4323179/crates/fiber-lib/src/watchtower/external_signing_tests.rs#L1940-L1955)
- Source: explicit
- Testing: required

### SPEC-03：UDT TLC 新建收款 Cell 时的资产与容量守恒
- Condition: 原像领取会产生新的 UDT 收款输出，旧承诺 Cell 的容量仍需留在后继承诺 Cell，租户以普通 CKB 输入补足差额和矿工费。
- Expected: 租户收到发票指定的 UDT 类型与数量，后继承诺 Cell 保留原 CKB 容量并扣除已领取的 UDT；目标交易中租户 CKB 净扣减等于实际矿工费。
- Observable: 确认交易中承诺输入、后继承诺和租户收款输出的 capacity、完整 type script 和 UDT 数据，以及租户纯 CKB 输入与找零。
- Basis: [UDT 模板与容量设计](https://github.com/nervosnetwork/fiber/commit/0ac0564e) · [SDK 的 UDT 出资约定](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lsp-sdk/README.md#L255-L260)
- Source: explicit
- Testing: required

### SPEC-04：待签请求发出后补资，仍可在原请求有效期内提交
- Condition: 租户在强关时没有可用的纯 CKB Cell。Watchtower 已就目标 TLC 发出模板，承诺输入仍为 live，收到请求后才由独立钱包转入补资 Cell。
- Expected: 钱包可在原请求的 `expires_at_ms` 前使用已确认的充值 Cell 补资，并用原 `request_id` 成功提交；Watchtower 随后广播该领取交易并完成链上结算。
- Observable: 充值前的链上可用 Cell 查询、原始 `ExternalFundingRequired` 的 `request_id` 与 `expires_at_ms`、新充值 Cell 的确认和可花费状态、同一请求的 `Applied` 与消费该充值 Cell 的已确认领取交易。
- Basis: 用户明确要求验证收到待签请求后才充值并在过期前补资；[SDK 的未签名和已签名窗口](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lsp-sdk/README.md#L238-L248) · [RPC 按原请求校验有效期和补资交易](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lib/src/rpc/watchtower.rs#L603-L624)
- Source: explicit
- Testing: required

## 验证设计

- **实际入口**：用正常构建的 FNN、真实 CKB devnet、租户令牌和应用侧钱包。公开 RPC 覆盖注册租户、外部资金开通道、持单付款、Public T 强关、租户向 Watchtower 注册原像、查待签模板和提交签名。公开 `create_preimage` 只用于准备链上领取，实际结算经 SDK 的公开 `handle_external_funding_watchtower_status`、`confirm_external_funding_onchain` 与 FNN 提交接口。 [租户 Watchtower RPC](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lib/src/rpc/tenant.rs#L126-L150) · [原像注册实现](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lib/src/rpc/watchtower.rs#L472-L497)
- **钱包前置能力**：在既有 `test_cases/fiber/devnet/watch_tower/` pytest 入口中复用 `FiberTest` 的节点和 devnet 生命周期。通过公开配置启动 Public T 的 LSP 服务和 RPC 模块，配置测试用 Biscuit 公私钥，用运营方与租户各自的授权访问对应 RPC。应用侧 SDK 钱包从注册和开户开始保存签名状态、入账授权和通道恢复记录，使用配置的 devnet 实际部署脚本和链上 RPC 验证交易。钱包用自己的 secp256k1 密钥签备用 CKB 输入，再调用 SDK 完成通道结算签名。上游示例代理只会从收款输出扣费；只在执行这三条 Hosted 用例时构建钱包客户端，复用现有准备流程所用的 Fiber 源码。 [上游托管原像流程](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/tests/bruno/e2e/lsp-remote-signer-watchtower-preimage/README.md#L3-L11) · [示例代理的出资边界](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/tests/fiber-lsp-sdk-agent/src/agent.rs#L775-L811)
- **待签请求**：按通道 ID 获取该 TLC 的 `ExternalFundingRequired`，核对模板只含目标承诺或其后继 Cell 的一个输入，领取见证绑定固定哈希和原像，`required_expiry_since` 为空，提交早于 `expires_at_ms`。用目标收款脚本、资产类型和输出数据计算最低容量，并与实际承诺输入扣除后继容量后可用于收款的 CKB 比较，确保在计入矿工费前就存在正的容量缺口。
- **后充值场景**：沿用预先备资的 CKB 用例中的付款路线，由 Public T 发起强关。开通道确认后，把租户剩余的可用纯 CKB（含开通道找零）通过普通转账转至独立的测试资金账户并确认。新建测试钱包的全部出资锁在用例中枚举，在强关前和读到目标待签请求时，用追平链尖的 CKB 索引器对这些锁全部查询，确认没有可花费的纯 CKB Cell。观察者先记录原请求 ID 与过期时间，再让独立的充值钱包广播普通 CKB 转账，向租户收款锁转入 100 CKB，并主动出块确认。确认前保持目标承诺输入为 live。钱包通过新的链上查询选择充值 Cell，观察者用 CKB RPC 独立确认充值 outpoint 已上链且为 live，再与已确认领取交易比对。充值确认和原请求收到 `Applied` 均须早于第一次记录的 `expires_at_ms`，以收到 `Applied` 后的独立有界等待观察结算上链。未签名请求期限约束提交时间，结算确认使用签名被接收后的广播窗口。此用例从公开状态入手，自动提示和自动续办属于钱包应用的行为。
- **独立判据**：保存租户实际出资 outpoint、Public T 实际手续费钱包锁下的一枚独立备用 outpoint，以及双方完整锁脚本，确认两枚对应 Cell 在提交前均为 live。目标交易的全部附加输入应等于选定的租户出资输入，确认后再查询运营方备用 Cell 仍为 live。按历史输出查出的所有真实输入容量减去所有输出容量计算矿工费，要求费用大于零且不高于事先授权的 10,000 Shannon。以租户输出总量减去其实际出资输入总量，独立核对 CKB 净增、UDT 完整类型和数量及 CKB 净支出；后充值场景以充值后、结算前的 100 CKB 输入为基线。其他 Public T 结算交易单独识别。
- **实际到账**：沿已确认的通道 funding、承诺 Cell 和其后继 Cell 查目标领取交易。比对链上交易的 raw hash 与钱包提交的交易，并核对 `witness[1..]` 原样保留、`witness[0]` 加入提交的结算签名且证明领取的是目标 TLC。`Applied`、通道 `Closed` 或任意承诺 Cell 被花费仅作为过程信息。 [签名和广播行为](https://github.com/nervosnetwork/fiber/blob/b6f722f5a5459f56bc253547a713de69e4443b02/crates/fiber-lsp-sdk/README.md#L261-L266)
