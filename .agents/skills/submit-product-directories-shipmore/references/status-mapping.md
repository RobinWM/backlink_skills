# Shipmore 状态映射

本文件把浏览器观察到的结果映射为 Shipmore 的规范提交状态和本次 Run Item 的终止结果。

## 规范提交状态

```text
not_attempted
form_in_progress
draft_saved
submitted
submission_outcome_unknown
awaiting_approval
awaiting_email_verification
published
blocked_manual_verification
blocked_missing_verified_data
blocked_account_or_email_policy
unavailable
paid_only
ineligible
duplicate_no_action
terminated_by_user
rejected
```

## 验证状态

```text
not_checked
automatic_verification_passed
awaiting_manual_verification
manual_verification_completed
verification_unavailable_before_form
verification_expired_reset
no_verification_presented
deferred_by_user
```

## Run Item 状态

```text
completed
blocked
failed
skipped
```

Run Item 状态描述本次执行尝试的结果；Submission 状态描述 Product × Directory 的生命周期。两者不能混用。

## exactResult / lastError 写法（Brennan）

写入 Complete 的 `exactResult` 与 `lastError` 时，值必须是人类能理解的原因，不得只贴原始站点/浏览器报错。

格式：`具体原因【报错信息】`

| 情况 | 写法 | 示例 |
| --- | --- | --- |
| 有原始报错 | 人类可读原因 + 全角方括号内原文（过长截断） | `Contact Form 7 发信失败，提交未成功【There was an error trying to send your message. Please try again later. (wpcf7-form failed)】` |
| 无原始报错（如资格不符） | 只写人类原因 | `AI 会员代充站，不是产品目录` |

仍禁止把邮箱、密码、OTP、Cookie、session ID、token URL、本机路径或进程参数写入这些字段。

## 映射规则

| 浏览器/站点结果 | Run Item | Submission 状态 | 说明 |
| --- | --- | --- | --- |
| 表单接受但尚未发布 | `completed` | `submitted` | 必须有具体接受证据，不能只凭点击 |
| 站点显示排队/等待审核 | `completed` | `awaiting_approval` | 记录准确的排队/审核文案 |
| 站点要求提交后邮箱验证 | `blocked` | `awaiting_email_verification` | 设置对应验证状态和跟进 |
| 已验证公开列表 | `completed` | `published` | 必须提供 `publicListingUrl` |
| 已执行最终提交但无法确定结果 | `blocked` | `submission_outcome_unknown` | 不得盲目重投，安排检查/跟进 |
| CAPTCHA/Turnstile/人工挑战阻塞 | `blocked` | `blocked_manual_verification` | 通常验证状态为 `awaiting_manual_verification` |
| 缺少必需且真实的 Product 字段 | `blocked` | `blocked_missing_verified_data` | 不能虚构资料 |
| 账号/邮箱政策阻止授权执行 | `blocked` | `blocked_account_or_email_policy` | 保留准确政策/结果 |
| 路由或站点不可用（官方提交路由消失/关闭、硬维护、DNS/SSL 失效、站点不可达；**不含** CAPTCHA、登录墙、内容类型不符） | `completed` | `unavailable` | 尽可能保留结构化证据；Complete 前累计该 `directoryId` 连续 unavailable，第 3 次调用 Directory Admin 将目录 `status` 设为 `rejected`（见下方） |
| 只有未获授权的付费入口 | `completed` | `paid_only` | 不得付款；定价观察先正确分类（Free/$0+badge/互链/外链 → `backlink`，绝非 `free`），再按 `free` > `backlink` > `paid` 收敛；若与 claim `directoryPricing` 不一致则 PATCH Admin `pricing` 后再/同时 Complete |
| backlink / reciprocal / permanent backlink / badge 要求可由 Shipmore outbound-link 满足，且首页验证通过 | 继续当前任务 | 保留当前生命周期 | 不要提前 Complete；这些措辞本身绝不是 `ineligible`，继续原始目录提交 |
| 6 次首页检查仍找不到 backlink | `blocked` | `ineligible` | exact result/error 必须是人类可读原因，且包含 `backlink verification timeout` |
| outbound-link 已验证，且已完成安全表单准备到最终动作前；此时目录原生 Badge/Backlink 校验实际失败并明确指出普通链接不足，或表单准备完成后仍无可执行 verifier 且页面明确不可歧义地要求 Shipmore endpoint 无法完成的特定站点修改 | `completed` | `ineligible` | 例如特定 Badge 图片/HTML/script/属性或无法生成的指定锚文本；精确 listing URL 若与当前 Directory hostname 一致，应通过自定义 `linkedHref` 处理，不能据此判 `ineligible`；verifier disabled/未解锁、要求先填完整表单、reciprocal/permanent/badge/install badge 字样、示例代码或图片预览都不能单独作为依据 |
| Product 不符合目录资格 | `completed` | `ineligible` | 记录原因 |
| 站点永久不接收软件产品，且已确认站点级原因 | `completed` | 本次真实结果（通常 `ineligible`） | 先写 `site_experience`，再调用 `note-permanent-ineligible --evidence-confirmed` 将目录 Admin 状态设为 `rejected`；仅限 `local_business_only`、`press_release_only`、`non_product_directory`，不得用于 beta-only 或单个 Product 不合格 |
| 目录确认已有列表且无需操作 | `completed` 或 `skipped` | `duplicate_no_action` | 只有实际确认重复时使用 |
| 用户明确停止该任务 | `skipped` | `terminated_by_user` | 没有新 Run/action 不得继续 |
| 目录明确拒绝提交（内容/资格被拒，非临时限流） | `completed` | `rejected` | 保留准确拒绝原因；**不得**用于 HTTP 429 或当日免费名额已满 |
| 临时限流 / 当日免费配额已满（HTTP 429、daily quota reached） | `blocked` | `form_in_progress`（或保留当前安全状态） | **不得**标为 `rejected`；设置次日 `followUpAt` 与 `followUpNote`，并写入 `site_experience` 记录限额规则 |
| 有意义表单操作前发生浏览器/后端故障 | `failed` | 保留当前真实状态，通常为 `not_attempted` | 必须提供 `lastError` |
| 已填写字段但最终动作前发生故障 | `failed` | `form_in_progress` 或真实保存后的 `draft_saved` | 不得标记为 submitted |

`blocked_missing_verified_data` 只适用于页面明确要求且无法从已验证来源取得的独立事实，例如身份、联系方式、所有权、价格或法律信息。目录表单中的描述、Introduction、FAQ、Use Cases、标签和类别可以从 `productDescription`/`productMarkdown` 真实改写或按语义映射；专用字段为空本身不是阻塞理由。

## 内容编辑器：博客站可发文 vs no-action

Brennan 2026-12-25：博客站以后直接发文。已确认的博客站文章/博客发布入口（`blog_post`）是可执行入口：撰写一篇并 Publish/Submit 一次后，按观察到的真实结果映射为既有 submission status（如 `published`、`awaiting_approval`、`submitted`、`submission_outcome_unknown`），不得发明新状态，也不得再走下方 no-action / `ineligible` 捷径。`contentSurface` 记为 `blog_post`。区分规则见 [entry-and-content-routing.md](entry-and-content-routing.md)。

以下入口仍只记录观察结果，不得填写、预填、保存草稿、提交、发布或自动交给人工继续写作：

```text
short note — no action
long post — no action
unknown — no action
```

适用范围：

- 短贴 / 短 note（`short_note` → `short_note_no_action`）；
- 非博客站长文 / Guest Post 投稿台（`long_post` → `long_post_no_action`）；
- 论坛、社区讨论、版块发帖（保持 no-action，不得当作 `blog_post`）；
- 无法确认的内容编辑器（`unknown_content_editor` → `unknown_no_action`）。

目录收录表单中的长 `Description` / `Introduction` 仍是 `directory_listing`，不适用本节。

仅上述仍属 no-action 的内容编辑器站点使用：

```text
Run Item status  = completed
submissionStatus = ineligible
exactResult      = 内容编辑器入口，属于 no-action，不填写不提交
```

页面显示 `Post`、`Publish` 或 `Submit` 不会把短贴、论坛、非博客长文或未知编辑器变成可执行入口。不要将 no-action 内容编辑器误分类为 `unavailable` 或 `submission_failed`。
## 站内去重证据

执行表单、Claim 或任何最终动作前，必须在现有 `evidenceReference` 中保存站内去重证据。最低内容包括：

```text
规范 URL查询
裸域名查询
品牌/产品名查询
标题变体查询
候选数量
候选实际出站 URL核验结果
检查时间
```

命中规范 URL 或规范域名时，使用 `duplicate_no_action`，停止该站，不得继续登录、填写或提交。只有当前批次明确授权时，才允许使用未完成检查的直接尝试结果；这种结果最多允许一次最终提交尝试，并且必须在 evidence 中记录缺口和授权引用。

## 预检优先级

多个条件同时存在时，按以下顺序使用第一个决定性条件：

```text
unavailable
→ paid_only
→ 必需 backlink/badge 只读识别与定价同步（先不挂链）
→ 其他非 Badge 不符合资格
→ 重复项或既有生命周期保护
→ 入口和内容面分类
→ blocked_account_or_email_policy（含环境能力预检短路）
→ blocked_missing_verified_data
→ blocked_manual_verification
→ 必需 backlink 首页注册与验证（确认可提交后再挂链）
→ 安全表单准备
→ 延后的 Badge/Backlink 原生验证
→ 最终动作
```

## 必需 backlink 结果

首先区分“页面措辞”和“实际技术要求”。`reciprocal`、`permanent`、`link back`、`badge required` 等文字不改变标准流程，也不能单独产生 `ineligible`。只要目录实际接受 Product 首页存在指向目录的普通链接，Shipmore outbound-link 就是授权实现方式。

注册 API 成功不等于首页验证成功。验证目标必须使用注册响应实际返回的 `linkedHref`：默认等于 `directoryUrl`；如果目录明确要求并已验证同 hostname 下的精确 listing URL，则使用自定义 `linkedHref`。只有 Product 首页 HTML 或最终 DOM 中的 `<a href>` 解析后 hostname/path 与实际 `linkedHref` 完全匹配，才进入下一步。对于普通 backlink/reciprocal/permanent backlink，首页验证成功后必须直接继续原始提交。对于 badge 场景，首页验证成功后如果原生 Verify Badge / Check Backlink / Verify / Continue 还不可执行，不得 Complete；继续完成安全表单准备，直到最终动作前再次检查 verifier。目录校验成功后必须继续原始提交。只有表单准备完成后实际校验失败并得到明确技术错误，或始终无 verifier 且页面技术要求明确不可歧义，才能进入额外站点修改 / `ineligible` 判断。

轮询期间每次检查前都发送 heartbeat。若收到 409 或证明租约已过期/归属他人，立即停止，不得继续提交或 Complete。

6 次超时的标准结果：

```text
Run Item status     = blocked
submissionStatus    = ineligible
exactResult         = backlink verification timeout：首页 6 次检查仍未找到指向目录的链接
```

这只表示本次执行被阻塞，不代表注册 API 失败或目录拒绝 Product。如果注册或运行时在验证前失败，应保留最强的既有生命周期状态，并根据事实使用 `blocked` 或 `failed`。

## Directory Admin 与状态映射的边界

- **定价同步**：将实时 listing 路径映射为 `free` / `backlink` / `paid`。**单路径**：不需付款且不要求 badge/reciprocal/backlink → `free`；站点标 Free/$0 但仍要求 badge/互链/外链 → **`backlink`，绝不能记 `free`**。**多路径**（仅在分类正确后）优先级 **`free` > `backlink` > `paid`**（有真免费路径即 `free`；否则有 backlink/badge 代价路径即 `backlink`；仅付费才为 `paid`）。与 claim `directoryPricing` 不一致时调用 Admin `pricing` PATCH；**不改变** Run Item 的 submission status 选择，也不发明金额。真免费优先规则与“不得付款”一致：不得因同页存在付费档就把有真免费路径的目录记成 `paid`。
- **unavailable ×3 → 目录 `rejected`**：仅针对上表站点不可达含义的 `unavailable`。计数优先使用 Shipmore 上该目录的连续 unavailable 历史；否则使用本机 `directory-unavailable` 计数。第 3 次连续时 Admin `status=rejected`。任意非 `unavailable` 的成功尝试重置计数。目录 Admin `rejected` ≠ Submission `rejected`（后者表示目录明确拒绝本次产品提交）。
- **站点级永久排除 → 目录 `rejected`**：激进模式仅接受已验证的站点级原因 `local_business_only`、`press_release_only`、`non_product_directory`。必须先写公开 `site_experience`，再使用 `note-permanent-ineligible --evidence-confirmed`，由 Admin 同时写入 `status` 和受控 `rejectedReason`（未显式传 `remark` 时同步到 Admin 备注列）。当前 Product 不符合、beta-only、登录墙、CAPTCHA、临时配额、付费或 backlink 要求都不能触发该路径。
- Admin 调用失败：只在 `exactResult`/`followUpNote` 写人类可读、非机密失败说明（可含 HTTP 状态码，有原始响应时用 `具体原因【…】`），仍按上表 Complete。不得对无关状态调用 Admin API。

## 跳过时保留既有生命周期

当前 Run Item 没有新动作时，`status=skipped` 不代表 `submissionStatus=not_attempted`。例如，既有 `published` 或 `awaiting_approval` 状态都必须原样保留。

## submitted 不等于 published

只有验证公开列表 URL 后才能使用 `published`。表单接受、审核队列、邮箱回执、后台记录或待审核状态都不代表发布。

## 最终动作结果不明

最终动作可能已到达站点、worker 无法证明成功或失败、重试可能造成重复申请时，使用 `submission_outcome_unknown`。设置 Run Item 为 `blocked`，保留准确结果/错误，记录后端、邮箱和公开页检查，并安排跟进。不要把结果不明改成 `failed` 来美化队列。

## 手动验证

通常映射为：

```text
Run Item status     = blocked
submissionStatus    = blocked_manual_verification
verificationStatus  = awaiting_manual_verification
```

用户完成正常挑战后，后续授权执行可以继续；提交前必须重新检查挑战有效期。

## 缺少 Product 资料

使用：

```text
Run Item status     = blocked
submissionStatus    = blocked_missing_verified_data
```

只有在资格、政策、backlink、既有状态和账号检查完成后才能使用。可选未知字段留空，不要因此阻塞。

## 运行时故障

浏览器崩溃、不支持的控制后端、临时网络故障或工具异常不等于目录拒绝。Run Item 使用 `failed`，Submission 保留最接近事实的状态，并始终发送人类可读的 `lastError`（有原始工具/浏览器报错时用 `具体原因【报错信息】`）。已知 `published`、`awaiting_approval` 等强状态不能因本次 worker 失败被覆盖为 `not_attempted`。
