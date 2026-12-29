# 目录账号身份验证

所有目录网页登录、OAuth、邮箱验证码输入、magic link 打开和目录会话操作必须通过当前 Run Item 已锁定的浏览器 provider 完成：`agent-browser` 遵循 [agent-browser-runtime.md](agent-browser-runtime.md)，`ego-browser` 遵循 [ego-browser-runtime.md](ego-browser-runtime.md)。Google 托管邮箱的验证邮件读取优先使用已授权 `gws`；只有 `gws` 不可用时，才允许在当前 provider 的同一浏览器上下文中打开 Gmail 读取匹配邮件。

成功 claim 后先锁定 provider，并在整个认证与原始提交过程中持续复用同一 provider 上下文；不得中途切换 provider、切到共享的人类 Chrome，也不得直接读取、导出或复制浏览器 Cookie/存储。`BACKLINK_AGENT_BROWSER_AUTH_STATE` 只适用于 agent-browser 的全新 Run Item；ego-browser 使用其自身已授权会话能力，不读取该 seed。

## Auth seed 边界

`BACKLINK_AGENT_BROWSER_AUTH_STATE` 只用于把用户已经授权的 Chrome 登录态引入全新的 Run Item session。该文件视为秘密：

- worker 只把路径传给 `agent-browser state load`；
- 不读取 JSON，不提取 Cookie/localStorage，不打印文件路径到 Shipmore evidence；
- 不把 seed 当作“已经登录”的证明，加载后仍必须通过页面身份和受保护功能重新确认；
- seed 不可用或登录态过期时，继续本文件的正常 OAuth、邮箱验证或密码流程；
- auth seed 的创建/刷新是运行时管理员操作，不由目录任务自动从用户 Chrome 抓取。

## 账号身份来源

使用 Shipmore claim 载荷中的 `productContactEmail` 作为目录账号邮箱。它是 Shipmore 解析出的有效提交身份：

1. Product 存在 `productSubmissionOverride.contactEmail` 时使用它；
2. 否则使用 Product 所有者的 `userSubmissionProfile.contactEmail`。

不得从产品文案、站点域名、创始人资料或浏览器账号推导、猜测或替换邮箱。不要把它写入证据、exact result、截图或日志。当前目录已登录会话可以复用，不要求会话账号邮箱与 `productContactEmail` 一致；`productContactEmail` 仍只用于目录表单、邮箱验证码或 magic link。

## 登录状态判断

登录状态必须在当前已锁定 provider 的当前页面中重新确认。至少检查一项可见身份和一项受保护功能：

- 账号菜单中的可见用户标识、邮箱别名或头像菜单；
- 页面提供 `Dashboard`、`Logout`、账号设置等已登录入口；
- 受保护的目录提交页可以直接打开并显示表单，而不是重定向到登录/注册页；
- 目录账号页面显示当前已登录账号信息。

claim 载荷中的历史 `exactResult`、其他 provider/浏览器中的登录状态、公开页面或地址栏 URL 不能单独证明当前 provider 会话已登录。无法确认身份时，不得输入密码、复制会话材料或继续可变提交。

## 授权范围

当前授权允许 worker 复用当前 provider 中已明确登录的目录会话完成合法产品收录；没有可复用会话时，才使用下述认证方式。`productContactEmail` 只用于表单和邮箱验证，不作为复用已登录会话的匹配条件。认证顺序如下：

1. 已授权浏览器会话中的 Google OAuth；
2. 已授权浏览器会话中的 GitHub OAuth；
3. 站点原生邮箱验证码或 magic link；Google 托管邮箱优先使用已授权 `gws`，不可用时才使用匹配的 Gmail 浏览器会话；
4. 普通邮箱/密码登录。

认证成功后可以继续原始提交。只有站点明确报告该邮箱没有账号时，才允许创建一个普通免费账号。

授权不包括付费、付费试用、手机验证、身份/KYC、passkey/安全密钥、绑定其他 Google/GitHub 身份、可选 newsletter/推广、无关公开发帖、多账号创建或绕过 CAPTCHA、Turnstile、访问控制。

## 运行时凭据

邮箱来自 claim 载荷，不从本地秘密文件读取。可选密码是运行时秘密，不能写入仓库，可从以下位置读取：

```text
/root/.config/backlink-skills/directory-account.env
```

可选变量：

```text
DIRECTORY_ACCOUNT_PASSWORD
```

只有第四种认证方式确实需要密码时才读取，且不得打印。不要运行 `env`、`set`、`printenv`、`set -x` 或任何会回显密码的命令。不得把有效邮箱或密码放入命令参数、备注、截图、Shipmore 载荷或证据。不要提交运行时文件。

## 登录与注册决策树

`Login Required`、登录墙或提交入口重定向到登录页不是阻塞结果。必须先打开登录页，读取实际提供的认证选项，并按下列顺序尝试安全、已授权的路径；只有所有适用路径都失败后才能阻塞。

### auth-preflight 记录

在回写 `blocked_account_or_email_policy` 前，必须保存不含秘密的认证预检摘要：

```text
auth-preflight: PASS
existing-session: reused|unavailable|failed
google-oauth: attempted|unavailable|failed|succeeded|not-offered
github-oauth: attempted|unavailable|failed|succeeded|not-offered
email-reader: gws|gmail-web|unavailable
email-code-or-magic-link: attempted|unavailable|failed|succeeded|not-offered
runtime-password: attempted|unavailable|failed|succeeded|not-configured
block-reason: <具体政策或页面结果>
```

`attempted` 只表示执行了正常、已授权的一次尝试；不得把点击登录按钮、打开登录页或看到 OAuth 控件单独记为成功。若当前 provider 没有可见的已登录 Google/GitHub 会话，OAuth 路径应记录为 `unavailable`，不得输入或猜测第三方凭据。

**无邮箱读信能力短路规则**：如果 `email-reader=unavailable`（既无可用 `gws`，也无匹配的已登录 Gmail 网页会话），且目录**仅支持邮箱验证码 / magic link**，或明确要求**注册后必须点击邮箱验证链接才能提交**，则直接短路回写 `blocked_account_or_email_policy`：
- **不得**先注册账号留下未验证的半成品账号；
- **不得**提前调用 `POST /api/outbound-links` 挂链。

只有所有适用路径都记录为 `unavailable` 或 `failed` 后，才允许使用 `blocked_account_or_email_policy`。

1. 有明确授权的现有目录会话时优先复用。
2. 站点提供 Google 登录时，复用当前 provider 中已登录的 Google 会话；不要输入 Google 凭据、授予额外权限或创建/绑定新身份。若 Google OAuth 弹窗或重定向出现临时白屏或超时，可在原浏览器和原会话下刷新受影响登录页最多 3 次，逐次判断；恢复即继续，明确拒绝或出现安全验证则停止刷新。成功后发送 heartbeat 并继续提交。
3. 否则，站点提供 GitHub 登录时，复用当前 provider 中已登录的 GitHub 会话；不要输入凭据、授予额外权限或创建/绑定新身份。成功后发送 heartbeat 并继续。
4. 否则，站点提供邮箱验证码或 magic link 时，输入有效邮箱并只触发一次验证消息，然后使用下方 Gmail 流程。
5. 否则，站点支持邮箱/密码且存在 `DIRECTORY_ACCOUNT_PASSWORD` 时，用有效邮箱和运行时密码尝试一次普通登录。
6. 只有站点明确表示该邮箱没有账号，**或**密码登录返回通用防枚举凭据错误（如 `Invalid login credentials` / `Incorrect email or password`）且页面提供普通免费 Sign Up 入口时，若当前环境满足该站注册后的验证能力（无需邮箱验证，或 `email-reader` 可用），允许用有效邮箱和运行时密码执行**一次受控免费注册尝试**；姓名、公司等字段只能使用已验证的 Shipmore Product 字段，未知可选字段留空。新注册或首次激活填写已配置的运行时密码时，按普通注册/登录处理，不得仅因字段名为 `New password` 就误判为“重置已有密码”并停止；若指定密码不符合站点复杂度要求，不擅自编造改写，按缺失/策略阻塞处理。
7. 只接受创建普通免费账号和目录提交必需的协议；普通 Terms/Privacy 同意框（无论独立框还是合并框）可直接勾选，不因“许可/责任”常规字样停问；不要勾选 newsletter、推广、合作方、试用或无关同意项。
8. 不得无上限重试认证、邮件、密码或注册流程。若第 6 条的受控注册尝试提示邮箱已存在，立即停止（绝不创建第二个账号）并回写 `blocked_account_or_email_policy`；除非站点明确报告前一次已过期或未完成，否则不要重复触发验证邮件。
9. 注册提示邮箱已存在时，不得创建第二个账号；返回一次受支持的登录方式，仍失败则如实记录阻塞原因。
10. 每个提供商最多一次尝试、邮箱验证邮件最多发送一次、密码登录一次、注册一次、注册后认证一次；站点自身的正常重定向不算重复动作。

## Gmail 验证（优先 `gws`，否则 Gmail 网页）

Google 托管邮箱只能使用已经授权的 Gmail 账号。`gws` 可用时优先使用它；不可用时才可使用 `https://mail.google.com` 上现有且明确匹配 `productContactEmail` 的 Gmail 会话。Gmail 网页回退必须使用当前目录已锁定 provider 的同一浏览器上下文：保留目录页面，另开 Gmail 页面；切换后必须重新读取实时页面状态。只读取匹配验证邮件，不发送、回复、删除、归档、修改邮箱设置或使用其他账号。

1. 先确认授权邮箱与 `productContactEmail` 一致；无法确认时，不要触发验证码。触发前记录 UTC 时间；租约存在时先 heartbeat。
2. 只触发一次站点原生邮箱验证。除非站点明确报告验证码已过期或未发送，否则不要重复请求。
3. 使用 `gws` 时，只搜索该站品牌/域名和常见验证词的近期邮件，例如：

   ```bash
   gws gmail users messages list --params '{"userId":"me","q":"newer_than:1d (verification OR verify OR code OR OTP)","maxResults":20}'
   ```

4. 只读取候选邮件：

   ```bash
   gws gmail +read --id <message-id> --headers --format json
   ```

5. Gmail 网页回退时，只搜索匹配邮箱中该站近期候选邮件，不要读取无关邮件。
6. 选择触发时间之后、发件人/主题/正文都明确匹配当前目录的最新邮件，不得使用其他服务的验证码或链接。
7. 只提取所需的一次性验证码或验证 URL；不得打印、持久化、写入证据或日志，也不得复制其他邮箱内容。
8. 在同一个已授权目录浏览器会话中输入验证码或打开验证 URL，再重新读取页面确认成功。
9. 每 10 秒轮询一次，最多 2 分钟，并按需 heartbeat。若服务端已开启异步延后（三期队列）且首轮检查未收到匹配邮件，优先调用 `shipmore_queue_client.py defer --run-item-id <id> --reason awaiting_email --delay-seconds 60 --submission-status awaiting_email_verification` 立即释放并发槽位，待到点后由原宿主机续跑；未启用或达到延后上限仍未收到匹配邮件时，保留 `awaiting_email_verification` 或最接近事实的阻塞/跟进状态，不要重新注册。
10. OTP 和 magic link 都是临时秘密，绝不能保存到 Shipmore、仓库文件、截图、持久备注或命令历史。

## 停止和分类

出现以下情况时停止自动认证并如实分类：

- 需要 CAPTCHA、Turnstile、手机验证、KYC、安全密钥/passkey 或人工审批；
- 唯一注册方式需要付费或付费试用；
- Google/GitHub 会话不存在，或要求超出普通登录的凭据/绑定；
- 已验证 Product 字段缺少注册所需身份资料；
- 无法有把握地把邮箱消息匹配到当前目录；
- 凭据被拒绝且没有明确安全的注册路径；
- 站点禁止或技术上阻止可用自动化界面；
- 租约丢失或过期。

超出上述授权范围的认证步骤使用 `blocked_account_or_email_policy`。不要因为普通邮箱/密码登录或免费注册是必需步骤就直接输出 `account_strategy_required`，应先执行本授权流程。
