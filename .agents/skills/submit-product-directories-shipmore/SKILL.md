---
name: submit-product-directories-shipmore
description: Shipmore 驱动的产品目录提交 worker。消费 Shipmore Queue API 提供的持久化提交 Run，持续维护租约，以返回的 Product/Directory/Submission 快照作为事实来源，按照 SPD V1 Batch 安全规则执行已授权的浏览器表单操作，准确分类结果，并以幂等方式完成 Run Item。仅当 Shipmore 已创建提交 Run、需要 Codex、Grok Bot 或外链提交助手作为浏览器 worker 执行时使用。不要创建第二个本地队列，也不要用推断出的成功结果覆盖 Shipmore 状态。
---

## Grok Bot 适配

在 Grok Bot / 外链提交助手上执行时：

- 浏览器一律用 box 桌面的 computerUse，不要装或切到 ego-browser / agent-browser。
- 密钥从 `/home/box/.shipmore/secrets.env` 加载（`set -a; source ...`）；注册默认密码在 `/home/box/.shipmore/reg_password`，勿写入聊天或日志。
- 脚本路径：本技能目录下的 `scripts/`。
- 站内长期规则：不付费；Google SSO 由助手直接在 box 浏览器完成；仅付费、需用户本人输密码、或人机验证过不去时才停问；障碍原因写入 `exactResult`（completed + ineligible），`lastError` 仅配 `failed`。
- 技能/仓库代码改动不要由外链提交助手开 PR，交给 BacklinkSkills。

# Shipmore 目录提交 Worker

## 工作流入口

每个 Run Item 都按 [references/workflow-and-feedback.md](references/workflow-and-feedback.md)
执行。将其中的检查项复制到工作记录，并在有证据引用时记录不透明的引用值。

### 执行顺序

1. **分流**：确定 managed 或 direct/manual 模式，锁定一个浏览器 provider，只读取通用参考文件和当前任务需要的条件参考文件。
2. **领取**：浏览器操作前先 claim；用 `claim.data.id` 设置 `runItemId`，核对租约与所有权，并从当前 Product / Directory / Submission 数据建立任务事实。
3. **预检**：按 `references/worker-loop.md` 的顺序检查，在第一个有决定性证据的终止条件处停止；可逆的表单准备不等于最终动作。
4. **验证**：最终动作前执行 `EXEC-CHECKLIST.md` 的 `before_final_action` 检查，通过 provider 对应的 durable fence 只执行一次最终动作，然后读取实际结果。
5. **分类与完成**：分类后再次执行 `after_result_classification` 检查；需要时复用 journal 的 `completionEventId`，只将已观察到的事实写回 Shipmore。

### 反馈回路

关口失败后，记录精确错误和证据；仅在对应参考文件允许、且下一步安全并与上次实质不同的情况下修正或检查，再重新核验该关口。若最终动作可能已发生，只做只读核验；无法证明被接受时使用 `submission_outcome_unknown`。响应不明时不得再次点击最终动作。

## 角色

本 Skill 是执行 worker，不是队列所有者。

以下内容以 Shipmore 为权威来源：

- Product × Directory 的当前状态（`product_directory`）；
- 持久化的 Run / Run Item 顺序；
- 活跃任务去重；
- worker 租约与恢复；
- 只追加的完成事件；
- 后续跟进调度；
- 提供给目录表单使用的已验证 Product 事实和有效提交身份。

本 Skill 只对持有有效租约期间观察和操作浏览器的行为负责。浏览器执行由 `BACKLINK_BROWSER_PROVIDER` 在 Run Item 开始前选择，默认 `ego-browser`，可显式选择 `default`（使用当前 AI Agent 自带浏览器，如 T3 Code 内置 `preview_*` 浏览器）或 `agent-browser`。同一个 Run Item 一旦锁定 provider，就不得中途切换。所有网页、登录、表单、验证码交接、站点原生验证、截图和已授权 Gmail 网页操作都必须通过已锁定 provider 完成；Google 托管邮箱验证邮件读取仍优先使用已授权的 `gws`。Queue API/CLI 只用于 Shipmore 任务领取、heartbeat、outbound-link 注册和状态回写。

绝不要创建并行 Markdown 队列、本地队列游标或第二份规范提交记录。

## 必需配置

使用非敏感的运行时环境变量。绝不要打印 API key。

```text
BACKLINK_APP_URL=https://shipmore.app
SHIPMORE_API_KEY=<personal dashboard API key>
BACKLINK_WORKER_ID=<stable worker alias; managed runtime may generate a persistent unique ID>
BACKLINK_BROWSER_PROVIDER=ego-browser|default|agent-browser  # default ego-browser; default uses AI agent built-in browser
BACKLINK_EGO_BROWSER_SKILL=<optional local ego-browser SKILL.md path>
BACKLINK_AGENT_BROWSER_AUTH_STATE=<optional secure path to Chrome-exported auth seed>
AGENT_BROWSER_ENCRYPTION_KEY=<required 64-hex production key>
AGENT_BROWSER_STATE_EXPIRE_DAYS=36500
AGENT_BROWSER_NAMESPACE=shipmore
SHIPMORE_TERMINAL_STATE_RETENTION_DAYS=7
SHIPMORE_MAX_ACTIVE_TABS=10
SHIPMORE_CONCURRENCY=<optional worker-pool size, default 4>
SHIPMORE_DEBUG_IGNORE_HISTORY=0|1  # debug only; default 1
```

`SHIPMORE_API_KEY` 是 Dashboard 个人 API key。Queue（claim/heartbeat/complete/recover）与 `POST /api/outbound-links` 必须发送 `x-api-key: <SHIPMORE_API_KEY>`；生产不再接受共享 `BACKLINK_AGENT_TOKEN` 或 `Authorization: Bearer`。Directory Admin（纠正 `directoryPricing`、更新失效的同域名 `submitUrl` via `sync-observed-submit-url`、连续 `unavailable` ×3 → `rejected`）可选：优先复用同一 `SHIPMORE_API_KEY` + `x-api-key`，由服务端做 admin-role 校验；缺失或调用失败不得阻断 Run Item 完成。不要配置共享 `DIRECTORY_ADMIN_API_TOKEN`。绝不要打印 API key。

完整环境变量模板见 [`example.env`](example.env)。其中包含用户配置项、可选路径覆盖项以及 managed runtime 自动注入的内部变量。

调用方还必须提供 Shipmore `runId`。

参考文件按需读取：先读通用文件，再读当前任务触发的条件文件，不要默认加载全部参考文件。

**每个 Run Item 必读**

- [references/shipmore-api.md](references/shipmore-api.md)
- [references/status-mapping.md](references/status-mapping.md)
- [references/worker-loop.md](references/worker-loop.md)
- [references/browser-control-routing.md](references/browser-control-routing.md)
- [references/workflow-and-feedback.md](references/workflow-and-feedback.md)
- [EXEC-CHECKLIST.md](EXEC-CHECKLIST.md)

**按条件读取**

- 只读取已锁定 provider 对应的 [references/agent-browser-runtime.md](references/agent-browser-runtime.md)、[references/ego-browser-runtime.md](references/ego-browser-runtime.md) 或 [references/default-browser-runtime.md](references/default-browser-runtime.md)。
- 登录、注册、邮箱验证或 magic link 时读取 [references/account-authentication.md](references/account-authentication.md)。
- 需要确认提交入口、站内去重或内容类型时读取 [references/entry-and-content-routing.md](references/entry-and-content-routing.md)。
- 运行 worker pool 时读取 [references/parallel-execution.md](references/parallel-execution.md)。
- 处理生产边界或尚未解决的加固问题时读取 [references/production-hardening.md](references/production-hardening.md)。

浏览器前置要求：先读取 [references/browser-control-routing.md](references/browser-control-routing.md)，随后按 provider 读取 [references/agent-browser-runtime.md](references/agent-browser-runtime.md)、[references/ego-browser-runtime.md](references/ego-browser-runtime.md) 或 [references/default-browser-runtime.md](references/default-browser-runtime.md)。claim 后先用 `scripts/browser_action_guard.py select --run-item-id <id> --provider <provider>` 锁定 provider。`ego-browser` 为默认 provider；`default` 表示使用当前 AI Agent 自带浏览器；`agent-browser` 可显式选择，仍固定为 0.45.1 并执行 adapter preflight。整个 Run Item 不得切换 provider，也不得转到 browser-harness、CUA、Playwright、Chrome DevTools MCP、Browser Use 或共享的人类 Chrome。账号类阻塞若需要换 provider，必须创建新的 Run / Run Item。

## 事实来源规则

1. 在打开或修改目录提交流程前，必须先执行 `claim`。
2. 将成功 claim 返回的 `data.id` 视为 `runItemId`。
3. 将 claim 载荷视为已验证的任务信封。正常模式下保留既有 Submission 字段；当 `SHIPMORE_DEBUG_IGNORE_HISTORY=1` 时，Queue client 会给 worker 返回去历史化视图（`debugHistoryIgnored=true`），此时只把 Product、Directory、有效提交身份和实时网页事实用于业务判断，不得自行找回/使用被屏蔽的历史 Submission 字段。
4. 优先使用明确的 Product 事实（`productTagline`、`productPricingModel`、`productTwitterUrl`、`productGithubRepoUrl`）和有效提交身份（`productContactEmail`、`productCompanyName`、`productFounderName`、`productLinkedinUrl`、`productFounderGithubUrl`），再从 `productDescription` 或 `productMarkdown` 推导内容。
5. `productGithubRepoUrl` 是 Product 仓库地址；`productFounderGithubUrl` 是个人资料地址。绝不能互相替换。旧字段 `productGithubUrl` 仅用于兼容，并表示创始人的 GitHub 地址。
6. 仅凭 GitHub 仓库地址不能证明开源状态、许可证或 OSS 资格。
7. 可以概括或缩短已支持的产品文案，但不得虚构邮箱、创始人、公司、法律身份、价格、社交账号或开源状态等独立事实。
8. `reason=claimed` 表示新任务已租给本 worker；`reason=reused` 表示本 worker 已经持有一个有效任务，应恢复该任务，不得推进队列。
9. 租约过期后绝不能继续操作 Run Item。有任何疑问时先发送 heartbeat。
10. 本 Skill 绝不能通过直接访问数据库改变 Shipmore 状态。必须使用 Queue API、已授权的 outbound-link endpoint，以及（仅在定价不一致或连续不可达 ×3 时）Directory Admin API。
11. 当前 Run Item 被跳过时，不得仅因为跳过就把此前真实的 `published` 或 `awaiting_approval` 状态改成 `not_attempted`。

## Worker 生命周期

每个任务按以下顺序执行：

1. 从指定 Run claim 一个任务。
2. 如果 Run 已暂停、已结束或为空，按照 API 参考中的说明停止或等待。
3. 正常模式下，在浏览器操作前检查返回的既有 Submission 快照；调试模式（`debugHistoryIgnored=true`）跳过历史生命周期判断，从当前网站重新观察。
4. 正常模式下，如果快照已经证明不应进行新的表单操作，则将 Run Item 以 `skipped` 完成并保留当前 submission status；调试模式不得因为被屏蔽的历史状态提前跳过，但仍必须执行当前站点的实时重复项检查。
5. Managed runtime（`SHIPMORE_MANAGED_LEASE=1`）必须由 `scripts/lease_keeper.py` 自动维护 heartbeat，并通过 lease guard 阻止失去租约后的浏览器可变操作；direct/manual 模式仍需在任何可变操作前和耗时步骤后显式 heartbeat。300 秒租约默认每 60 秒自动 heartbeat。
6. 按 [references/worker-loop.md](references/worker-loop.md) 的强制预检顺序执行：不可用 → 仅付费 → 必需 backlink/badge 只读识别与定价同步（**先不挂链**） → 其他不符合资格 → 既有生命周期/重复项 → 入口和内容面分类 → 已授权的账号登录/注册/邮箱验证（含环境能力预检短路） → 缺少已验证资料 → 其他验证 → **必需 backlink 注册与首页验证** → 可变表单操作。
7. 只执行真实且已授权的表单操作。可选的未知字段保持为空；只有在前置的终止性资格/政策检查通过后，才因必填未知字段阻塞任务。
8. 按 [EXEC-CHECKLIST.md](EXEC-CHECKLIST.md) 在最终动作前执行检查单；有未通过项目时不得执行 Submit、Publish、Claim 或其他不可逆动作。`agent-browser` provider 使用 adapter `final-click`；`ego-browser` 与 `default` provider 必须使用 `browser_action_guard.py final-begin` 建立 durable fence 后才允许执行一次最终动作，并随后标记 dispatched/evaluate/resolve。任何 provider 都不得裸执行可重复的最终点击。
9. 记录准确的页面/服务器结果，并在有证据时记录不透明的 evidence reference。
10. 使用 [references/status-mapping.md](references/status-mapping.md) 对结果分类。
11. 结果分类后再次执行检查单；未通过时不得把结果标记为成功。
12. **Directory Admin 副作用（可选、可失败）**：若实时观察的定价枚举与 claim `directoryPricing` 不一致，或本次将以站点不可达含义的 `unavailable` 完成，则在 Complete 之前按 [references/shipmore-api.md](references/shipmore-api.md) 的 Directory Admin 规则调用 `scripts/directory_admin_client.py`。定价观察须先正确分类：可用路径要求 badge / reciprocal / backlink 时（即使站点标 Free / $0）记为 **`backlink`，绝不能记 `free`**；真 `free` 仅限无付款且无上述要求。多路径仅在分类正确后按 **`free` > `backlink` > `paid`** 收敛。Admin 同步失败只记非机密 note，仍继续 Complete。不得为无关状态调用 Admin API；不得发明美元金额。
13. 有 Final Action 时，优先使用 durable final-action journal 返回的 `completionEventId` 作为稳定 Complete `eventId`；没有 Final Action 的 blocked/skipped/failed 路径才生成新的稳定 event ID。HTTP 响应丢失时重复使用同一个 ID。
14. 完成该任务。同一个逻辑完成操作绝不能生成新的 event ID。
15. 只有在前一个任务得到终止性 Run Item 结果后，才能 claim 下一个任务。

## 浏览器执行规则

- 所有浏览器操作必须落在当前 Run Item 已锁定的 provider 上。`agent-browser` 使用 deterministic named session + adapter；`ego-browser` 使用独立 TaskSpace/Page，并在每次可变动作前调用 `scripts/browser_action_guard.py mutation-check --run-item-id <id>`。两种 provider 都必须受同一个 Shipmore lease、final-action journal、字段真实性和结果分类规则约束；浏览器 provider 只执行页面动作，页面字段语义、Shipmore 字段映射和结果分类仍由 Codex 完成。
- 登录状态必须以当前已锁定 provider 的实时页面证据为准：优先检查当前站点的账号菜单、用户标识、Dashboard/Logout 入口和受保护提交页面是否可用。claim 返回的历史 `exactResult`、其他 provider/浏览器会话的登录状态、公开页面或 URL 本身都不能单独证明当前会话已登录。调试模式下历史 `exactResult` 本身会被屏蔽，禁止从其他接口或日志重新补回用于当前决策。
- 如果当前 provider 上下文已由实时页面明确显示账号已登录，可以复用该会话继续执行；不要求登录账号邮箱与 `productContactEmail` 一致。提交入口重定向到登录页或显示 `Login Required` 时，只能视为进入账号认证阶段，不得立即回写阻塞。必须先执行 [references/account-authentication.md](references/account-authentication.md) 的 `auth-preflight`：读取当前页面提供的认证方式，检查当前 provider 中是否已有可见的 Google/GitHub 会话，并按适用顺序尝试已授权现有会话、Google/GitHub OAuth、邮箱验证码或 magic link、已配置的运行时密码。每个适用路径最多尝试一次；成功后继续原始提交。只有所有适用路径都已检查且不可用或失败后，才可回写 `blocked_account_or_email_policy`。不得猜测、导出或复制 Cookie/会话材料。
- 按 [references/entry-and-content-routing.md](references/entry-and-content-routing.md) 从规范首页、导航、页脚、站内搜索和真实控件确认入口；在填写字段前完成站内重复查询并核对候选实际出站 URL。目录表单、产品资料页、claim listing、博客站发文入口（`blog_post`）、内容编辑器和官方联系邮件必须分别分类。Brennan 2026-12-25：已确认的博客站文章/博客发布入口直接写一篇并发布，按观察结果使用既有 `published` / `awaiting_approval` / `submitted` 等状态；短贴、论坛/讨论、非博客长文和无法确认的编辑器仍走 no-action → `ineligible`。
- 按 [EXEC-CHECKLIST.md](EXEC-CHECKLIST.md) 在最终动作前和结果判断后各执行一次检查单，并记录检查结果和 evidence reference。
- 优先使用提供的 `submitUrl`；如果站点发生重定向，先检查并规范化目标地址再导航。
- 有可用的已授权会话时优先复用。对于 agent-browser，Chrome 导出的 auth seed 只允许作为不透明运行时输入初始化全新 Run Item session；已有 restore state 永远优先，不能被 seed 覆盖。生产 seed 应来自专用的 “Shipmore Worker” Chrome Profile，而不是日常浏览器 Profile。worker 不得读取、解析、打印或修改 seed 内容。ego-browser 不读取该 auth seed，而使用其自身 provider 会话。生产 restore state 必须设置 `AGENT_BROWSER_ENCRYPTION_KEY`。agent-browser 自带的纯年龄过期设为高 safety ceiling（`AGENT_BROWSER_STATE_EXPIRE_DAYS=36500`）；真正的清理由 Shipmore terminal lifecycle 驱动，默认 terminal 后保留 7 天。
- 目录需要身份验证时，遵循 [references/account-authentication.md](references/account-authentication.md)。当前 provider 已明确显示的已登录目录会话可以直接复用，不要求其邮箱与 `productContactEmail` 一致。`productContactEmail` 仅作为目录表单、邮箱验证码或 magic link 的输入来源；需要邮箱验证时，优先使用已授权的 `gws`，仅当 `gws` 不可用时，才使用 `https://mail.google.com` 上与该邮箱匹配的 Gmail 会话。必须在 evidence 中记录 `auth-preflight` 的适用路径、尝试结果和阻塞原因，但不得记录邮箱、凭据、OTP 或 magic link。只有 auth-preflight 完成后，才可创建普通免费账号或回写 `blocked_account_or_email_policy`；身份验证成功后继续原始提交。
- 绝不要在 Shipmore evidence 中打印、持久化、截图或写入凭据、OTP、magic link 或邮箱内容。运行时凭据位于配置的仓库外部敏感文件中。
- 绝不要绕过 CAPTCHA、Turnstile、邮箱验证、浏览器安全警告或站点访问控制。允许使用已授权邮箱完成站点正常的邮箱验证；不允许绕过或削弱验证。
- 不得订阅 newsletter、接受可选推广、支付费用、手动修改 Product 网站、修改 DNS 或创建无关公开内容。必需的 backlink/badge 只能通过 Shipmore 已授权的 outbound-link endpoint 及下方验证流程处理。
- 当目录出现 `backlink`、`reciprocal link`、`reciprocal backlink`、`permanent backlink`、`badge required` 或同义要求时，**这些文字本身绝不能作为 `ineligible` 依据**。预检阶段只做识别与定价同步（`backlink`），**必须等账号认证通过、站内查重通过、必填资料齐备并确认可进入填表后**，再发送 heartbeat、使用当前 `runItemId` / `workerId` 调用 `POST /api/outbound-links` 并验证 Product 首页；严禁在尚未确认可登录或可完成邮箱验证前提前挂链。
- 如果 outbound-link 注册并验证成功，且目录要求本质上只是“Product 网站存在指向目录的链接”，无论页面使用 backlink、reciprocal、permanent、badge 等措辞，都视为该前置条件已满足，**必须继续原始登录/表单/提交流程**，不得因为“需要互链”再次改判 `ineligible`。对于只要求 backlink/reciprocal/permanent backlink 的页面，禁止再寻找“Badge 变更入口”，也禁止以“不能修改 Product 网站”为理由停止。
- 当页面使用 `badge` / `install badge` / `permanent badge` 等措辞时，outbound-link 首页验证成功后进入“Badge 验证待确认”阶段。若原生 `Verify Badge`、`Check Backlink`、`Verify`、`Continue` 或等价控件当前不可用、disabled、隐藏在后续步骤，或页面要求先填完整表单，**必须继续完成安全、可逆的表单准备以解锁 verifier**；不得因为 verifier 尚未解锁就停止。
- 目录原生 Badge/Backlink 校验可以延后，但**必须发生在最终 Submit/Publish/Claim 之前**。verifier 可执行后实际执行一次，再根据实时结果判断。不得仅凭说明文字、示例 Badge HTML、图片展示、“permanent/dofollow”措辞或固定尺寸描述推断本次一定失败。
- 只有满足以下任一条件，才允许进入“当前能力无法满足的额外站点修改”判断：① 表单已经准备到最终动作前，目录原生 Badge/Backlink 校验已实际执行并明确失败，失败信息指出缺少特定图片 Badge、指定 HTML/script/属性或无法由当前 endpoint 表达的指定锚文本；② 表单已经准备到最终动作前仍不存在可执行 verifier，且页面技术要求明确且不可歧义地规定了上述具体结构。任何情况下，`badge`、`permanent`、`reciprocal`、`install our badge`、verifier disabled/未解锁等本身都不是充分证据。
- 如果目录原生校验通过，立即把 backlink/badge 前置条件视为满足并继续提交，不得因为当前 Product 页面展示的是普通链接而再次阻塞。
- 如果目录明确要求链接到当前目录同 hostname 下的精确 listing URL，必须从当前目录页面/响应中读取该 URL，并通过 outbound-link 的可选 `linkedHref` 提交；不得猜测 listing 路径。未提供 `linkedHref` 时仍默认使用 `directoryUrl`。
- 每 20 秒轮询一次 `productUrl` 首页 HTML，最多 6 次。注册前和每次尝试前都发送 heartbeat；一旦失去租约所有权立即停止。验证目标是 API 返回的实际 `linkedHref`；只有在首页 HTML（或客户端渲染 HTML 时的最终浏览器 DOM）中看到与该 `linkedHref` 完全匹配的已解析 `<a href>` 后，才能继续原始目录提交。
- 链接比较使用解析后的 hostname 和 path：scheme 以及 query/fragment 不参与身份判断，开头的 `www.` 和结尾斜杠会被规范化；除此之外 hostname 和 path 必须完全匹配。绝不能使用子字符串匹配。不要绕过 CAPTCHA、WAF 或访问控制来验证页面。
- 如果 6 次检查全部失败，不得提交。使用最接近事实的 blocked/ineligible 状态完成任务，并在 exact result/error 中包含人类可读原因且含 `backlink verification timeout`。
- 不得虚构创始人、公司、地址、上线时间、价格、联系方式、法律身份、所有权或开源事实。
- 使用返回的已验证 Product 字段作为表单主要输入。`productDescription` 和 `productMarkdown` 可以用于生成符合长度限制的真实文案，包括目录表单要求的长篇 Introduction，以及已确认 `blog_post` 入口的一篇博客正文，只要源材料包含足够的真实内容；目录表单中的长描述仍属于 `directory_listing`，不属于 `long_post_no_action` 或 `blog_post`。不得用这些字段捏造独立的身份、联系方式、价格、所有权或法律事实。`productPricingModel`、社交账号、仓库地址等非必填字段为空时保持为空，不得仅因此阻塞；分类、标签、展示偏好、来源等普通选择项缺资料时，只要不会触发验证、影响资格或产生费用，直接选择站点默认项、通用项或合理可用项继续，无需阻塞或补问。普通 Terms/Privacy 同意框（无论合并框还是独立框）直接勾选，不另行停问。只有页面明确要求某个独立事实且无法从已验证来源取得时，才使用 `blocked_missing_verified_data`。
- 按需互补使用页面结构信息与当前截图：字段值、选中状态或匹配回执已由结构化读取明确时直接推进；图像内容、布局遮挡、预览确认或脚本与界面矛盾时主动查看当前截图，不盲跑未修改脚本，也不无目的步步截图。
- 活动标签页默认上限为 `10`（`SHIPMORE_MAX_ACTIVE_TABS=10`）；登录弹窗、Gmail 辅助页、查重页等均计入配额。辅助页用完后及时关闭（`agent_browser_adapter.py tab-cleanup` 或 `browser_action_guard.py tab-budget`），切站或开新页前先确认配额。
- 将 `productContactEmail` 视为表单输入，而不是日志材料。不要仅因为提交过它，就把它复制到 `exactResult`、证据标签或可分享的尝试记录中。
- 点击、导航、清空表单、按钮禁用或普通感谢页本身都不能证明提交成功。
- `submitted` 不等于 `published`。
- 最终动作后优先使用 `agent_browser_adapter.py final-click`（默认开启点击前基线对比与瞬时回执轮询）或 `browser_action_guard.py final-evaluate` 区分**前端校验拦截**、**临时限流/配额满（HTTP 429）**与**真实派发**：只有明确观测到前端校验拦截、业务请求数为 0、URL 未变且监听完整时，才允许自动释放本机 final-action fence 修正表单后重试（总交互上限 4 次）；点击前应确保监听覆盖 `document` POST 与 `xhr/fetch`，0 业务请求且 URL 未变时主动排查 `aria-invalid` / 表单报错文本 / 控件遮挡；遇到 HTTP 429 或当日免费名额已满时**不得**标为永久 `rejected`，应以 `blocked` + 次日 `followUpAt` 保留重试；除此之外一律保留 fence，结果不明时先对可公开查询目录做一次只读复核，仍无法证实接受时必须改为 `submission_outcome_unknown`，绝不能盲目再次点击 Submit。只要本机 final-action journal 处于 prepared/attempting/dispatched/outcome_unknown，都不得再次执行同一 action type。`shipmore_queue_client.py complete` 会在发送前自动校验状态与本机 journal / `--submission-evidence-json` / 渠道 / 内容面 / 隐私规则的一致性。
- 当前 provider 出现超时、空响应、元素不存在、页面状态不明或写入校验失败时，不得直接重跑；按对应 runtime 文档获取新的只读证据后，只有下一步与上次实质不同才允许一次受控重试。Submit、Publish、Claim 和 Gmail Send 在任何 provider 下均不得重试。
- **Complete `exactResult` / `lastError` 必须是人类能理解的原因**（Brennan）：格式为 `具体原因【报错信息】`。有原始站点/浏览器报错时，先写人类可读原因，再把原文放进全角方括号 `【…】`（过长则截断）；无原始报错时只写人类原因，例如 `AI 会员代充站，不是产品目录`。示例（AI Valley CF7）：`Contact Form 7 发信失败，提交未成功【There was an error trying to send your message. Please try again later. (wpcf7-form failed)】`。不得只贴原始堆栈、selector 失败串或未解释的英文报错。
- 不得把原始邮箱、电话、密码、OTP、magic link、Cookie、session ID、token URL、本机路径或进程参数写入 `lastError`、`exactResult`、`evidenceReference`、`followUpNote` 或 retry diagnostic。

## 既有状态保护

表单操作前，检查 claim 载荷中的 `submissionStatus`。

以下状态存在时，不得自动重新提交：

```text
submitted
submission_outcome_unknown
awaiting_approval
awaiting_email_verification
published
```

对于这些状态，只执行适当的验证/跟进操作，或者跳过并保留当前状态。此前的最终动作结果不明时，必须先通过可用的账号/后端、已授权邮箱或公开页面证据进行检查，之后才能考虑重试。对于 `awaiting_email_verification`，使用 `account-authentication.md` 中的已授权 Gmail 邮箱流程：优先使用 `gws`；只有 `gws` 不可用时，才使用现有的匹配 Gmail 浏览器会话。

## CLI 辅助工具

推荐生产运行方式：

```bash
python3 scripts/shipmore_worker.py --run-id <runId> -- <one-item-agent-command>
```

Managed runtime 会自动启动 LeaseKeeper，并要求 one-item processor 使用相同 worker ID claim（得到 `reason=reused`）取得完整任务信封；processor 完成一个 Run Item 后必须退出。并发时由 `shipmore_worker_pool.py` 启动多个 managed runtime。

低级 Queue 调试仍可使用随附客户端：

```bash
python3 scripts/shipmore_queue_client.py claim --run-id <runId>
python3 scripts/shipmore_queue_client.py heartbeat --run-item-id <runItemId>
python3 scripts/shipmore_queue_client.py add-outbound-link \
  --run-item-id <runItemId> \
  --product-url <productUrl> \
  --directory-url <directoryUrl> \
  [--linked-href <verifiedExactListingUrl>]
python3 scripts/shipmore_queue_client.py recover --run-id <runId>

# 异步延后（慢速验证邮件退出空等 / 人机验证转入批尾 closing 集中收尾）
python3 scripts/shipmore_queue_client.py defer \
  --run-item-id <runItemId> \
  --reason awaiting_email \
  --delay-seconds 60 \
  --recovery-note "已触发验证邮件，等待到点后同机续跑"

# 沉淀已核实的公开目录经验（可选、失败不阻断 Complete）
python3 scripts/site_experience_client.py record \
  --directory-id <directoryId> \
  --run-item-id <runItemId> \
  --kind free_tier \
  --note "免费档位于 Pricing 页底部 Basic Free"
```

在 Windows 上，环境支持时可以使用 `python` 或 `py -3`。

完成示例：

```bash
python3 scripts/shipmore_queue_client.py complete \
  --run-item-id <runItemId> \
  --event-id <stableEventId> \
  --status completed \
  --submission-status awaiting_approval \
  --verification-status no_verification_presented \
  --exact-result "提交已被接受并进入审核队列"

# 有原始站点报错时：人类原因 + 【原文】
# --exact-result "Contact Form 7 发信失败，提交未成功【There was an error trying to send your message. Please try again later. (wpcf7-form failed)】"

# 无原始报错时：只写人类原因
# --exact-result "AI 会员代充站，不是产品目录"
```

环境变量可用时，不要把 `SHIPMORE_API_KEY` 放在命令行中。

Directory Admin 同步（可选；与 Queue 同用 `SHIPMORE_API_KEY` + `x-api-key`，失败不阻断）：

```bash
# 定价观察 ≠ claim directoryPricing 时纠正 Admin 元数据（仍按 paid_only 等完成 Run Item）
# 单路径：Free/$0 + badge/reciprocal/backlink → backlink（绝不能记 free）
# 多路径：先正确分类，再按 free > backlink > paid 收敛（可用逗号分隔多条路径）
python3 scripts/directory_admin_client.py sync-observed-pricing \
  --directory-id <directoryId> \
  --claim-pricing <free|paid|backlink> \
  --observed-pricing <free|paid|backlink|alias[,path...]>

# 本次为站点不可达含义的 unavailable 时累计连续次数；第 3 次将目录 status 设为 rejected
python3 scripts/directory_admin_client.py note-unavailable \
  --directory-id <directoryId> \
  [--shipmore-consecutive-count <n>]

# 任意成功的非 unavailable 尝试后重置连续计数
python3 scripts/directory_admin_client.py note-reachable-attempt \
  --directory-id <directoryId>

# 底层 Admin PATCH（一般由上述 helper 调用）
python3 scripts/directory_admin_client.py admin-update-directory \
  --directory-id <directoryId> --pricing <free|paid|backlink>
# 单独更新 Admin「备注」列（remark）；也可与 status/rejected-reason 同传
# status=rejected 且未显式传非空 --remark 时，会把 rejectedReason 自动写入 remark
python3 scripts/directory_admin_client.py admin-update-directory \
  --directory-id <directoryId> --remark '<备注文本>'
python3 scripts/directory_admin_client.py admin-update-directory-status \
  --directory-id <directoryId> --status rejected
```

## 停止条件

出现以下情况时，停止浏览器执行并保留真实状态：

- 租约缺失、已过期或归属于其他 worker；
- Run 已暂停、取消或完成；
- 路由仅付费且没有支付授权；
- 必需 backlink 注册被拒绝、轮询期间失去租约，或首页验证 6 次超时；
- 在前置资格/政策检查通过后仍缺少必需的已验证 Product 资料；
- 无法安全继续手动验证或身份验证；
- 账号/邮箱政策要求执行 `account-authentication.md` 当前授权范围之外的操作；
- 最终提交结果不明确；
- 执行后端无法安全控制所需的已认证界面。

使用 status mapping 中最接近事实的 submission status，并将 Run Item 结果设为 blocked、failed 或 skipped。

## 随附资源

- [references/shipmore-api.md](references/shipmore-api.md)：API 契约和响应语义。
- [references/status-mapping.md](references/status-mapping.md)：规范的 Shipmore 状态映射。
- [references/worker-loop.md](references/worker-loop.md)：确定性的 worker 流程、Product 字段映射、预检顺序和重试规则。
- [references/browser-control-routing.md](references/browser-control-routing.md)：与后端无关的浏览器选择和验证规则。
- [references/agent-browser-runtime.md](references/agent-browser-runtime.md)：`agent-browser` session 生命周期、snapshot/ref、表单写入校验、标签页、诊断、恢复和最终动作规范。
- [references/ego-browser-runtime.md](references/ego-browser-runtime.md)：默认 `ego-browser` provider 的 TaskSpace/Page、lease guard、final-action fence 和认证边界。
- [references/default-browser-runtime.md](references/default-browser-runtime.md)：`default` provider（AI Agent 自带浏览器，如 T3 Code 内置 `preview_*`）的标签页、lease guard 与 final-action fence 规范。
- [references/account-authentication.md](references/account-authentication.md)：默认账号的授权登录、免费注册、安全运行时凭据，以及优先使用 `gws`、不可用时回退 Gmail 的验证流程。
- [references/entry-and-content-routing.md](references/entry-and-content-routing.md)：入口发现、站内去重、博客站直接发文与内容面 no-action 分类。
- [references/parallel-execution.md](references/parallel-execution.md)：多 worker 并发模型、managed worker runtime、唯一 worker identity 和 host affinity。
- [references/production-hardening.md](references/production-hardening.md)：生产缺陷清单、P0/P1 已实现保护和仍需服务端解决的 fencing/affinity 边界。
- [EXEC-CHECKLIST.md](EXEC-CHECKLIST.md)：最终动作前后的执行检查单。
- `scripts/agent_browser_adapter.py`：agent-browser provider 的 deterministic session、safe mutation、durable final-click、diagnostics 和 lifecycle cleanup。
- `scripts/browser_action_guard.py`：跨 provider 的 Run Item provider lock、lease mutation gate 和 ego-browser final-action durable fence。
- `scripts/lease_keeper.py`：自动 heartbeat 和 lease guard。
- `scripts/final_action_guard.py`：Final Action durable 本地 fence 和稳定 completion event ID。
- `scripts/worker_identity.py`：跨重启持久化的唯一 worker instance ID。
- `scripts/shipmore_worker.py`：真正长驻的 managed Queue/lease runtime。
- `scripts/shipmore_worker_pool.py`：跨 Windows/Linux 的 wait-any 并发进程 supervisor。
- `scripts/shipmore_queue_client.py`：Queue/outbound-link API 客户端；Complete 明确成功后登记 terminal session cleanup。
- `scripts/directory_admin_client.py`：Directory Admin API 客户端（定价纠正、备注/`remark`、连续 unavailable ×3 → `rejected`；拒绝时可将 `rejectedReason` 同步到 Admin 备注列）；优先 `SHIPMORE_API_KEY` + `x-api-key`，失败不阻断 Complete。
- `scripts/runtime_cleanup.py`：只清理本机已确认 terminal 的 agent-browser restore state。
- `scripts/diagnostic_sanitizer.py`：在 Console/Network/Snapshot diagnostics 离开 adapter 前做结构化脱敏。
- `scripts/submission_evidence.py`：点击前基线对比、业务请求过滤、瞬时/原生回执分类与 Complete 前证据一致性校验。
- `scripts/tab_budget.py`：单会话活动标签页配额（1–10，默认 10）与辅助页安全回收策略。
- `scripts/site_experience_client.py`：目录级公开经验的本地隐私校验与非阻断写回客户端（`POST /api/directories/{directoryId}/experiences`）。
- `scripts/visual_closing_lock.py`：同机跨进程桌面视觉互斥锁（`closing` 阶段保证每台设备同一时刻只有一个前台验证交接任务）。
- `runtime/agent-browser.version`：生产 agent-browser 精确版本。
