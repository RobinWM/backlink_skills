# Shipmore worker 流程

## 确定性循环

同一个 Shipmore Run 中，同一个 worker 实例的所有 claim 和 heartbeat 都使用稳定的 worker ID。

```text
while true:
  claim(runId, workerId)

  if run_not_found:
    stop with configuration error

  if run_paused:
    stop mutable work; wait for resume/new instruction

  if run_terminal:
    stop

  if queue_empty:
    stop

  task = claim.data
  runItemId = task.id

  inspect previous submission snapshot

  if no new action is appropriate:
    complete(skipped, preserve current submissionStatus)
    continue

  start LeaseKeeper(runItemId)
  browser preflight + legitimacy/authorization checks (read-only backlink detection + pricing sync)
  auth-preflight (capability check) + account login/signup + duplicate check + verified data check
  if mandatory backlink/badge:
    register outbound link; poll and verify Product homepage
    if verification fails: complete truthfully; do not submit
    if badge verifier is not actionable yet:
      mark badge verification pending; continue safe reversible form preparation
  fill verified form fields without final Submit/Publish
  resolve any pending native badge/backlink verification
  run EXEC-CHECKLIST.md before final action
  final-click(actionType, selector)  # synchronous heartbeat + durable journal + one click
  inspect exact final result
  classify result
  run EXEC-CHECKLIST.md after result classification
  complete(stable eventId)
```

## 打开浏览器前

所有目录网页、登录、原生验证、表单，以及已授权的 Gmail 网页读取/发送操作必须通过当前 Run Item 已锁定的浏览器 provider 完成。`agent-browser` 遵循 [agent-browser-runtime.md](agent-browser-runtime.md)；`ego-browser` 遵循 [ego-browser-runtime.md](ego-browser-runtime.md)。Google 托管邮箱邮件读取仍优先使用已授权 `gws`。Queue API/CLI 只负责 Shipmore 的 claim、heartbeat、outbound-link、recover 和 complete；Directory Admin CLI 仅用于定价/目录 status 元数据同步。二者都不代替页面点击或填写。

确认：

- `runItemId = claim.data.id`；
- `claimedBy` 与当前 worker 一致；
- 租约尚未过期；
- Product 和 Directory 数据足以支持下一步只读检查；
- 既有 `submissionStatus` 不禁止盲目重投；
- 已用 `browser_action_guard.py select` 为本 Run Item 锁定 provider；恢复路径必须沿用相同 provider；
- 使用 `agent_browser_adapter.py session-id` 为当前 `runItemId` 计算 deterministic session；整个 Run Item 复用同一 session 并启用 `--restore`；
- 不使用默认 session、共享 CDP/`--auto-connect` 人类浏览器或其他浏览器后端。

首次浏览器操作前运行 adapter preflight。随后用 adapter bootstrap 打开 `submitUrl`；只有全新且 `submissionStatus=not_attempted`、没有 recovery/previous-progress 证据时才允许 `--fresh-task` 加载 auth seed。reused/recover/form_in_progress/结果不明一律只 restore，不加载 seed。

优先使用 `submitUrl`。如果它是首页或重定向到其他官方提交路由，必须在任何表单修改前检查目标地址。

## 调试：忽略历史业务状态

当前默认 `SHIPMORE_DEBUG_IGNORE_HISTORY=1`；如需使用正常历史生命周期，显式设为 `0`。当该值为 `1` 时，`shipmore_queue_client.py claim` 会返回 `debugHistoryIgnored=true`，并把既有 Submission 业务历史归一化为新的调试视图：

- `submissionStatus=not_attempted`
- `verificationStatus=not_checked`
- 历史 route/account/content-surface、提交时间、结果、证据、公开 URL、检查时间和 follow-up 字段清空
- 历史邮件发送计数归零

此模式下，业务判断必须重新读取当前站点、当前账号和当前表单状态。不得从旧 `exactResult`、旧截图、旧 follow-up 或其他接口重新恢复被屏蔽历史来决定本次结果。

以下安全状态**仍然有效且不得忽略**：

- `reason=claimed|reused`
- Run Item status / lease / worker ownership
- provider lock
- browser recovery state
- final-action journal 和稳定 completion eventId

因此 debug 模式不等于“允许重放最终动作”。若同一 Run Item 已有 final-action journal，仍只能核验结果，不能再次 Submit。要获得最干净的调试环境，使用新的 Run / Run Item。

注意：该模式只改变 worker 看到的 claim 业务历史，不会删除 Shipmore 数据库历史；Complete 仍会把本次实时判断写回 Shipmore，因此只应在明确的调试数据/调试 Run 上启用。

## 强制预检顺序

按以下顺序执行只读检查，避免后续较弱的缺失字段掩盖更早的终止性政策结果：

1. **路由/站点不可用**：官方提交路由消失、关闭、硬维护、DNS/SSL 失效或不可达时，分类为 `unavailable`（含义见 [status-mapping.md](status-mapping.md)；不含 CAPTCHA、登录墙、内容类型不符）。分类后、Complete 前执行下方 **Directory Admin：连续 unavailable** 副作用。
2. **仅付费**：路由要求未获授权的付款时，分类为 `paid_only` 并停止。分类前或完成该项时，把实时观察映射为 `directoryPricing` 枚举（**先按路径正确分类**，再按多路径优先级 **`free` > `backlink` > `paid`**）并与 claim 快照比对；不一致则执行下方 **Directory Admin：定价同步**。真免费路径（无付款且不要求 badge/reciprocal/backlink）存在时不得因同页付费档记成 `paid`；站点标 Free/$0 但仍要求 badge/互链/外链的路径必须先记为 `backlink`，不得记成 `free`。不得付款、不得发明美元金额。
3. **必需 backlink/badge 的只读识别与定价同步（先不挂链）**：页面出现 backlink、reciprocal link/backlink、permanent backlink、badge required 或同义措辞时，不得仅凭这些文字分类为 `ineligible`。此阶段**只做标记与定价同步**（`free → backlink`），**不要立即调用 `POST /api/outbound-links`**，避免后续卡在无 OAuth 会话、无邮箱读信能力、站内重复或资料缺失时白白污染 Product 首页外链并浪费轮询时间。真正的 outbound-link 注册与首页验证统一在第 9 步（账号认证与必填资料确认通过后、安全表单准备前）执行。
4. **其他不符合资格（不含 Badge 技术能力判断）**：此阶段只处理与 Badge 无关、已经有决定性证据的真实资格不符或无关商业/社区动作。**不得在预检阶段仅因为 Badge verifier 尚未出现、按钮 disabled、要求先填完整表单、页面展示固定 SVG/Badge 示例或说明需要 permanent/dofollow badge，就提前输出 `ineligible`。** Badge 技术能力判断必须延后到第 10 步的表单准备和第 11 步的原生验证阶段。
5. **重复项/既有生命周期保护**：正常模式检查既有 Shipmore 状态和明确的现有列表，绝不盲目重投 `submitted`、`submission_outcome_unknown`、`awaiting_approval`、`awaiting_email_verification` 或 `published`。当 `debugHistoryIgnored=true` 时，不使用被屏蔽的 Shipmore 生命周期做业务判断，但仍必须从当前站点实时检查是否已经存在列表/提交；final-action journal 仍可阻止重复最终动作。
6. **入口和内容面分类**：按照 [entry-and-content-routing.md](entry-and-content-routing.md) 从首页、导航、页脚、站内搜索和真实控件确认当前入口；在填写字段前完成站内重复查询，并核对候选实际出站 URL。目录表单、产品资料页、claim listing、博客站发文入口（`blog_post`）、内容编辑器和官方 Contact 邮件必须分别分类。已确认的博客站文章/博客发布入口（Brennan 2026-12-25）继续执行：写一篇并发布，结果按观察映射为既有 `published` / `awaiting_approval` / `submitted` 等状态，不得发明新状态，也不得判 `long_post_no_action`。`short note — no action`、非博客站的 `long post — no action`、论坛/讨论，以及 `unknown — no action` 立即停止该站的内容动作；仅这些仍属 no-action 的内容编辑器站点使用 `ineligible`。目录长 Description/Introduction 仍是 `directory_listing`。
7. **账号认证（含环境能力短路）**：`Login Required`、登录墙或登录重定向只表示进入认证阶段，不是立即阻塞。先完成 `account-authentication.md` 的 `auth-preflight`，记录当前 Worker 的环境能力（`google-oauth`、`github-oauth`、`email-reader`、`runtime-password`）与页面提供的认证方式。若站点仅支持邮箱验证码/magic link 或注册后必须点击邮箱验证链接，而 `email-reader=unavailable`，**立即短路回写 `blocked_account_or_email_policy`，不得先注册留下未验证的废号**。否则按顺序尝试已授权现有会话、Google OAuth、GitHub OAuth、原生邮箱验证码/magic link，之后才使用运行时密码；若密码登录返回通用凭据错误（如 `Invalid login credentials`）且页面提供免费 Sign Up 且满足验证能力，允许执行一次受控注册探路（提示邮箱已存在即止）。认证成功后必须继续原始提交；不得通过中途换 provider 绕过认证/挑战。
8. **必需的已验证 Product 资料与验证挑战**：路由仍符合资格且账号认证通过后，将表单必填项与明确的 Shipmore Product 字段比较。独立身份、联系方式、所有权、价格或法律事实缺失时使用 `blocked_missing_verified_data`。描述、Introduction、标签和目录类别等可由 `productDescription`/`productMarkdown` 真实改写或按语义映射的字段，不得仅因专用字段为空而阻塞；分类、标签、展示偏好、来源等普通选择项缺资料时，只要不会触发验证、影响资格或产生费用，直接选择默认项、通用项或合理可用项继续，不得因此阻塞；如果长文本字段要求的长度超过现有真实材料能支持的范围，再按缺失资料处理。同时暴露 CAPTCHA、Turnstile、邮箱挑战等原生验证：若服务端已开启异步延后（三期队列），可先完成安全可逆的表单预填，再调用 `shipmore_queue_client.py defer --run-item-id <id> --reason manual_verification --phase closing --submission-status blocked_manual_verification` 转入批尾集中收尾（由 `shipmore_worker.py` 在 `visual_closing_lock.py` 保护下逐站交接）；未启用或达到延后上限时使用 `blocked_manual_verification` 完成该项。
9. **必需 backlink/badge 的首页链接注册与验证（确认可提交后执行）**：仅当第 3 步（或认证进入表单后）确认目录确实要求 backlink/badge，且前置资格、去重、账号认证和必填资料均已就绪时，再执行下方 Shipmore outbound-link 注册与 Product 首页验证。对于纯 backlink/reciprocal/permanent backlink，首页验证成功后条件已满足，直接继续表单填写；不要再寻找 Badge 安装入口。对于 badge 场景，首页验证成功只表示“基础链接已就绪”，目录原生 Badge/Backlink 校验允许延后到第 10–11 步。
10. **安全表单准备**：填写所有能够由已验证 Shipmore Product 数据支持的普通字段、选择合法分类（普通非敏感选择项按需直接选定）、勾选普通 Terms/Privacy 同意框（合并框与独立框同等处理，不勾选可选营销/付费项）、上传已授权素材，并推进到最终 Submit/Publish/Claim 之前的最后可逆阶段。此阶段允许为了**解锁目录原生 Badge/Backlink verifier**而填写表单；不得把“verifier 需要先完整填表”当作停止理由。不要执行最终 Submit/Publish/Claim。
11. **延后的 Badge/Backlink 原生验证**：如果前面识别到 badge 场景，重新读取当前页面。若出现 `Verify Badge` / `Check Backlink` / `Verify` / `Continue` 或语义等价控件，在 lease 有效且 mutation guard 通过后实际执行一次，并读取实时结果。若按钮此前 disabled，表单准备后必须重新检查。只有此时原生校验明确失败并指出当前普通 outbound-link 无法满足的特定图片 Badge、HTML/script/属性或无法由当前 endpoint 表达的指定锚文本，或表单已完整准备但页面始终没有可执行 verifier 且技术要求明确不可歧义，才允许分类为 `ineligible`。验证成功则继续最终动作。
12. **最终动作与证据校验**：只有所有前置条件（包括任何 pending Badge 验证）已经解决后，才进入 Submit/Publish/Claim。点击前确认网络监听覆盖 `document` POST（传统整页表单提交）与 `xhr/fetch`，保留基线并在点击后采集瞬时回执与新增业务请求（`agent_browser_adapter.py final-click` 默认自动执行，`ego-browser` / `default` 在 `final-dispatched` 后调用 `browser_action_guard.py final-evaluate`；配置 API 凭据时默认同步调用服务端 `prepare_final_action` 跨机防重，可设 `SHIPMORE_SERVER_FINAL_ACTION_FENCE=0` 关闭）：
   - **前端校验拦截**：出现 `0 business requests + URL 未变` 时，主动检查 `:invalid`、`aria-invalid="true"`、表单周边报错文本及按钮遮挡/隐形验证；确认属于前端校验拦截且监听完整时，允许释放 fence 修表后再试（总交互上限 4 次）。
   - **临时限流 / 每日配额满（HTTP 429）**：如返回 HTTP 429 或明确提示当日免费名额已满，**不得标为 `rejected`**，应保留 `blocked` + `form_in_progress`（或当前安全状态）+ 次日 `followUpAt` / `followUpNote`，并调用 `site_experience_client.py record` 记录配额规则。
   - **回执不明兜底**：无正向/负向回执时，若目录有公开最新列表或站内搜索，做一次只读公开页核验；仍无法证实接受时记 `submission_outcome_unknown`，绝不再次点击 Submit。
   - `shipmore_queue_client.py complete` 发送前会校验状态与本机 journal / 观测证据 / 渠道 / 内容面 / 隐私规则是否一致。若本次实测确认了可跨产品复用的公开目录经验（如免费档入口/图片规格/每日免费名额），可在 Complete 前后调用 `site_experience_client.py record` 非阻断写回。

最终 Submit、Publish 或 Claim 前，必须按 [../EXEC-CHECKLIST.md](../EXEC-CHECKLIST.md) 完成 `before_final_action` 检查。任一项目失败都不得执行最终动作。动作完成并分类结果后，再执行 `after_result_classification` 检查；检查失败时不得把结果标记为成功。

例如，目录同时要求联系邮箱、登录和 reciprocal badge 时，预检阶段只记录 backlink 要求并同步定价；等登录认证和必填资料确认通过后，再注册并验证 Product 首页 backlink。如果目录自己的 Badge verifier 需要完整表单才解锁，则继续完成安全表单准备，等 verifier 可用后再验证。只有 Product 首页 backlink 本身验证超时才停止并记录 `backlink verification timeout`；不要因为目录 verifier 尚未解锁而提前结束。

## Directory Admin 副作用（Complete 前）

Admin API 可选：优先复用 Queue 的个人 `SHIPMORE_API_KEY` + `x-api-key`（服务端 admin-role 校验；共享 `DIRECTORY_ADMIN_API_TOKEN` 已废弃）。只在下列两种分类后调用；其他 submission status 不得调用。同步失败只写非机密 note（最多含 HTTP 状态码），**仍照常 Complete**。绝不要打印 API key。

### 站点级永久排除（激进模式）

当实时页面明确证明**站点本身**永久不接收软件产品时，先写入公开站点经验，再自动把目录状态设为 `rejected`。只允许使用以下三种已验证的站点级原因：

- `local_business_only`：只接受实体本地商家；
- `press_release_only`：只接受新闻稿发布；
- `non_product_directory`：站点不是产品/工具收录目录。

以下情况不得触发站点下架：当前 Product 不符合资格、仅限 beta 招募、仅限某个地区的软件、需要登录/邮箱/CAPTCHA、临时配额满、仅付费或 badge/backlink 要求。它们分别保留本次 `ineligible`/`blocked`/`paid_only` 结果，或只写 `site_experience`。

必须同时满足三个条件才调用 Admin：

1. 页面或公开规则明确表述站点级范围，且该结论与当前 Product 无关；
2. 已记录一条不含 URL、邮箱或凭据的 `entry` 经验；
3. 调用时显式传入 `--evidence-confirmed` 和白名单原因。

```bash
python3 scripts/site_experience_client.py record \
  --directory-id <directoryId> --run-item-id <runItemId> --kind entry \
  --note "仅接受美国本地实体商家，不收软件产品"

python3 scripts/directory_admin_client.py note-permanent-ineligible \
  --directory-id <directoryId> --reason local_business_only \
  --evidence-confirmed --experience-recorded
```

该命令调用 `PATCH /api/admin/directories`，同时写入 `status=rejected` 和受控的 `rejectedReason`；未显式提供 `remark` 时，客户端会把同一 `rejectedReason` 同步到 Admin「备注」列（`remark`），避免列表空白。调用失败只写非机密 note，Run Item 仍按本次真实观察结果 Complete。后续 claim 返回 `directoryExperiences` 后，Worker 应在打开浏览器前先应用这些站点级限制。

### 定价观察 → 枚举

将实时站点要求映射为与 claim `directoryPricing` 相同的枚举。**先对每条可用 listing 路径单独分类**，再在多路径间按优先级收敛（helper：`map_observed_pricing` / `resolve_observed_pricing`）。

#### 单路径分类（必须先做对）

| 该路径的真实代价 | 观察枚举 |
| --- | --- |
| 不需付款，且不要求 badge / reciprocal / backlink | `free`（真免费） |
| 不需付款（即使站点写 Free / $0），但上架要求 badge、reciprocal link 或 backlink | `backlink`（**绝不能**记成 `free`） |
| 需要付费/加急等现金代价 | `paid` |

#### 多路径优先级（仅作用于已正确分类的路径）

页面同时提供多条路径时，按 **`free` > `backlink` > `paid`** 只取一条观察结果：

| 优先级 | 已分类路径集合 | 枚举 |
| --- | --- | --- |
| 1（最高） | 存在真 `free` 路径 | `free`（即使同页另有付费加急或独立 backlink 选项） |
| 2 | 无真 `free`，但有 `backlink`（含 $0+badge / Free+互链） | `backlink`（即使同时有付费档） |
| 3（最低） | 仅有 `paid` | `paid` |

示例：只有「Free + install badge」一条可用路径 → 观察为 `backlink`。同页另有不要求 badge 的真免费队列时 → 观察为 `free`。

### 定价不一致时同步

若 `observed ≠ claim.directoryPricing`，在完成 Run Item（例如 `paid_only`）之前或同时：

```bash
python3 scripts/directory_admin_client.py sync-observed-pricing \
  --directory-id <claim.directoryId> \
  --claim-pricing <claim.directoryPricing> \
  --observed-pricing <observed>
```

等价于 `PATCH {BACKLINK_APP_URL}/api/admin/directories`，Body：`{"directoryId","pricing"}`。Admin 同步是附加动作；Run Item 仍用常规 submission status 完成，不发明金额。

### 连续 unavailable ×3 → 目录 rejected

仅当本次分类为站点不可达含义的 `unavailable` 时：

1. **计数来源（优先 Shipmore）**：若 claim / product-directory 历史能给出该 `directoryId` 上连续 `unavailable` 次数（含本次），传入 `--shipmore-consecutive-count <n>`。
2. **本地回退**：否则由 helper 在 `~/.shipmore/directory-unavailable/`（或 `SHIPMORE_DIRECTORY_UNAVAILABLE_DIR`）按 `directoryId` 维护持久计数。
3. 第 **3** 次连续时调用 `PATCH .../api/admin/directories/status`，Body：`{"directoryId","status":"rejected"}`（优先 status-only；若需原因可用全量 update 写短句如 `unreachable x3`）。
4. Run Item 仍以 `unavailable` 完成。
5. 该目录任意一次**成功的非 unavailable** 尝试后必须：

```bash
python3 scripts/directory_admin_client.py note-reachable-attempt --directory-id <directoryId>
```

以重置连续计数。CAPTCHA、登录墙、内容类型 `ineligible` 等**不是**本规则中的 `unavailable`，不得累计或触发 rejected。

## 必需 backlink 注册与验证

确认线上目录确实要求 backlink 或 badge 后：

1. 确认 claim 的 `runItemId`、`workerId`、`productUrl` 和 `directoryUrl`；发送 heartbeat，租约失败立即停止。
2. 运行：

   ```bash
   python3 scripts/shipmore_queue_client.py add-outbound-link --run-item-id <id> --product-url <productUrl> --directory-url <directoryUrl> [--linked-href <verifiedExactListingUrl>]
   ```

3. 默认向 `POST {BACKLINK_APP_URL}/api/outbound-links` 发送 `{runItemId, workerId}`。如果当前目录明确要求同 hostname 下的精确 listing URL，并且已经从实时页面/响应中验证了该 URL，则额外发送 `linkedHref`；不得猜测路径。服务端只接受与当前 Directory hostname 一致的 http(s) URL。
4. 每 20 秒只抓取 Product 首页，最多 6 次，每次抓取前发送 heartbeat。验证目标是注册响应返回的实际 `linkedHref`，而不是固定 `directoryUrl`。只有首页解析出的 `<a href>` hostname/path 与该 `linkedHref` 完全匹配才算成功。scheme、开头 `www.` 和结尾斜杠可以不同；拒绝子字符串、伪后缀域名和不同路径。
5. 标准 CLI 检查普通重定向后的服务器 HTML。若链接仅由客户端渲染，授权浏览器可检查最终首页 DOM，但必须使用相同的解析锚点规则。不要检查内页，也不要绕过 CAPTCHA/WAF/访问控制。
6. 只有命令返回 `success=true` 且 `reason=backlink_verified`，或在租约有效期间取得等价的最终 DOM 证据，才能继续原始目录表单。
7. 注册失败、租约丢失或 6 次检查都找不到链接时，在提交前停止。6 次超时记录 `backlink verification timeout`，并使用最接近事实的 blocked/ineligible 状态。

### Backlink / reciprocal / permanent / Badge 判定

先执行，再判断；禁止仅按页面用词推断技术要求：

1. 页面只要求 Product 网站存在指向目录的链接：无论写的是 backlink、reciprocal backlink、permanent backlink 或 link back，只要 Shipmore outbound-link 注册且首页验证为 `backlink_verified`，条件就已满足，立即继续原始提交。**此类场景不再进入 Badge 安装判断。**
2. 页面使用 badge / install badge / permanent badge 等措辞时，仍先完成相同的 outbound-link 注册和首页验证。
   - 如果页面明确给出当前 Product 对应的精确 listing URL，并要求 backlink 指向该 URL，先确认它与当前 Directory hostname 一致，再使用 `--linked-href` 注册该精确 URL；此能力已经支持，不能再把“要求精确 listing URL”本身判为 `ineligible`。
3. 如果目录提供 `Verify Badge`、`Check Backlink`、`Verify`、`Continue` 或语义等价的原生校验控件，但当前 disabled、隐藏在后续步骤、或明确要求先完成表单，**不要结束任务**。记录为“Badge 验证待解锁”，继续填写所有安全、可逆且有真实数据支持的表单字段，直到最终动作前的最后阶段，再重新寻找 verifier。
4. verifier 一旦可执行，必须在当前 lease 有效时实际执行一次。执行前通过当前 provider 的 mutation guard，执行后重新读取页面/错误信息。
5. 原生校验成功：条件已满足，继续最终动作；不得要求额外插入图片。
6. 原生校验失败：只有失败信息明确指出普通链接不足，并要求特定 Badge 图片、指定 HTML/script/属性或 endpoint 无法产生的指定锚文本，才认为需要当前能力无法完成的额外站点修改。
7. 表单已完整准备到最终动作前仍没有任何可执行 verifier 时，只有页面技术要求明确且不可歧义地规定上述具体结构，才允许进入额外修改判断；“永久”“互链”“reciprocal”“badge”“install our badge”、示例代码块、Badge 预览图或“verifier 尚未解锁”本身都不是充分证据。
8. outbound-link 已验证后，禁止出现“没有安全 Badge 变更入口”“不能修改 Product 网站，所以停止”“需要完整表单所以无法验证”这类结论，除非已经完成第 3–7 条并取得决定性技术证据。

## Product 字段映射

目录表单优先使用明确的 claim 字段：

| 目录字段 | Shipmore 来源 |
| --- | --- |
| 产品/工具名称 | `productName` |
| 网站 | `productUrl` |
| 标语 | `productTagline`；为空时可从 `productDescription`/`productMarkdown` 真实短化 |
| 描述 | `productDescription`；可用 `productMarkdown` 做长度受限的真实改写 |
| 类别 | `productCategoryId` 加目录自身类别；按语义映射，不得虚构类别 |
| 定价模式 | `productPricingModel`；为空时先从当前官方产品页面验证 |
| 产品 Twitter/X | `productTwitterUrl` |
| GitHub 仓库/源码/仓库 URL | `productGithubRepoUrl` |
| 联系邮箱 | 仅 `productContactEmail`，除非当前官方产品页明确验证了另一个获授权地址 |
| 公司 | `productCompanyName` |
| 创始人 | `productFounderName` |
| LinkedIn | `productLinkedinUrl` |
| 创始人/你的 GitHub 资料 | `productFounderGithubUrl` |
| Logo | `productLogo` |
| 主图 | `productOgImage` |

当目录同时要求 `First Name` 和 `Last Name` 时，使用已验证的 `productFounderName` 拆分，不得猜测或补造姓名。首个空白分隔片段填 `First Name`，其余片段原样合并填 `Last Name`。只有单段姓名或空值时，才使用 `blocked_missing_verified_data`，并提示先在 Shipmore Submission Profile 补全创始人全名。可用脚本契约校验：

```bash
python3 -c "from scripts.submission_profile import founder_name_fields; print(founder_name_fields('Brennan Lee Wong'))"
```

字段语义解释由 Codex 完成：先读取最新 snapshot，结合 label、role、placeholder、相邻帮助文本和页面上下文，把页面字段映射到上表的 Shipmore 字段。agent-browser 只负责暴露页面结构并执行 Codex 指定的动作。所有标准文本/select/check/upload 写操作优先调用 adapter 的 safe 方法；页面状态变化、导航、iframe 变化或 tab 切换后必须重新 snapshot。

不要在新逻辑中使用已废弃的 `productGithubUrl` 别名；它只为兼容存在，表示创始人 GitHub，不是仓库。

`productGithubRepoUrl` 可填写 GitHub Repository、Source Code、Source URL、Repository URL 或 Open Source URL；`productFounderGithubUrl` 可填写 Your GitHub、Founder GitHub 或 GitHub Profile。不要因为两个地址都使用 github.com 就互换。

仅凭仓库 URL 不能证明 Product 开源。目录询问开源、OSS 许可证或 OSS 资格时，必须从获授权的当前来源独立验证；无法验证时不要仅凭 `productGithubRepoUrl` 回答 yes。

不得从营销文案推导独立的身份/联系方式事实，尤其不要猜邮箱、创始人、公司、社交账号、上线日期、法律身份或开源状态。符合资格的路由完成预检后，如果必填字段仍缺少且无法从官方来源只读验证，使用 `blocked_missing_verified_data`；可选未知字段保持为空。

## 既有状态处理

以下规则只在正常模式使用。若 claim 明确返回 `debugHistoryIgnored=true`，跳过历史 Submission 生命周期分支，改为从当前站点重新判断；安全恢复状态和 final-action journal 不受影响。

### 已发布

不要重投。只有 Run 明确要求跟进时才验证公开列表；否则以 `skipped` 完成并保留 `published`。

### 已提交/等待审核

不要重投。只有 Run 明确要求跟进时才检查授权的跟进界面；否则跳过并保留状态。

### 等待邮箱验证

不要创建新的提交。使用 `account-authentication.md` 中的授权 Gmail 流程查找触发后的匹配验证码/链接：优先 `gws`，不可用时才使用匹配 Gmail 会话。在同一目录浏览器会话中完成原生验证并继续跟进。限定轮询窗口内没有可信匹配邮件时，保留生命周期状态并留下跟进。

## 默认账号认证

目录需要账号时，遵循 `account-authentication.md`，不要直接停止并输出 `account_strategy_required`：

1. 复用已授权会话，否则使用运行时秘密变量尝试一次登录；
2. 只有明确报告没有账号时注册一个普通免费账号；
3. 必填身份字段只使用已验证 Shipmore 字段，绝不虚构；
4. 只通过 `gws`，或在 `gws` 不可用时通过匹配 Gmail 会话获取验证邮件；OTP/magic link 只临时使用，不写入日志/证据；
5. 登录/注册导航和等待邮件期间发送 heartbeat；
6. 认证成功后继续当前 Run Item 和原始目录提交，不要标记为 blocked；
7. CAPTCHA、手机/KYC/passkey/人工审批、付费注册、验证码邮件匹配不明、缺少必需身份、凭据拒绝且无安全注册路径或租约丢失时停止。

### 最终提交结果不明

不要把再次点击 Submit 作为第一反应。按可用性依次检查：

1. 账号/后端提交历史；
2. 已授权邮箱回执；
3. 公开列表/搜索页面。

仍不明确时保留 `submission_outcome_unknown` 并安排跟进。

## Heartbeat 与 LeaseKeeper

生产 managed runtime 使用 `scripts/shipmore_worker.py`：claim 后先同步 heartbeat，再启动 LeaseKeeper；默认 300 秒 lease、每 60 秒 heartbeat。LeaseKeeper 原子更新本地 lease guard。

当 `SHIPMORE_MANAGED_LEASE=1` 时，Browser Adapter 在任何 open/fill/select/check/upload/click/final-click 前都必须读取 guard；guard 缺失、invalid 或超时即拒绝可变浏览器动作。因此 heartbeat 不再只依赖 Codex 记忆。

Direct/manual 调试模式没有 LeaseKeeper 时，仍按下面规则显式 heartbeat：

以下情况还要发送 heartbeat：

- 登录或账号导航后；
- 改变表单状态的页面刷新/重定向后；
- 人工验证交接后；
- 素材上传后；
- 长文案准备后；
- 用户操作返回后；
- 最终提交前，如果上次 heartbeat 已不够新；
- outbound-link 注册前及每次首页验证前。

heartbeat 返回 409 时停止，不得假装仍拥有租约而执行最终提交或 Complete。

## 最终动作协议

最终动作前立即：

1. 确认当前 Directory 和提交路由；
2. 确认 Product 身份和规范 URL；
3. 检查必填字段是否真实；
4. 确认未选择未授权的 newsletter、推广、付款、法律协议或无关动作，且必需 backlink 已通过授权验证；
5. 重新检查验证/挑战有效性；
6. 使用 adapter `final-click --action-type submit|publish|claim|gmail_send`；
7. final-click 会先同步 heartbeat、验证 lease guard、原子创建 durable journal、标记 attempting，再且仅再执行一次 click；
8. click 成功返回后 journal 为 dispatched；timeout/error 自动记为 outcome_unknown；
9. 重新读取结果状态，并用 `final-action-resolve` 标记 confirmed/outcome_unknown/rejected。

Final Action 禁止使用普通 adapter `click` 或裸 agent-browser click。已有同 runItemId + actionType journal 时，第二次 final-click 会直接拒绝。

不得仅凭点击推断成功。

最终动作前必须完成 [../EXEC-CHECKLIST.md](../EXEC-CHECKLIST.md) 的检查并记录 `checklist PASS/FAIL`、检查时间和 `evidenceReference`。结果分类后再次执行检查；如果 `published` 没有公开列表 URL、重复检查没有证据或租约已失效，必须按事实降级或阻塞，不能继续 Complete 为成功。

## agent-browser 失败诊断与受控重试

`agent-browser` 命令超时、空响应、`tab_gone`、找不到元素、写入值不一致或页面状态不明时，不得直接重跑。只有下一步与上次操作实质不同，且已经产生新证据，才允许一次受控重试。将以下结构化对象随 Complete 载荷写入 attempt metadata：

```json
{
  "exactError": "精确错误文本",
  "failedAction": "失败动作",
  "targetUrl": "https://example.test/submit",
  "pageState": "页面当前状态",
  "hypothesisA": "可区分的原因一",
  "hypothesisB": "可区分的原因二",
  "minimalReadOnlyCheck": "最小只读判别",
  "nextActionDifference": "下一步与上次的实质差异"
}
```

`Submit`、`Publish`、`Claim` 和 `Gmail Send` 都是零次重试。最终动作可能已经发生时，直接使用 `submission_outcome_unknown` 或对应邮件状态。

## 证据

优先使用当前 runtime/evidence 系统管理的不透明证据引用。不要保存秘密或会话材料。

有效证据包括：准确确认文案、安全可保存的服务器回执标识、公开列表 URL、显示不符合资格/仅付费的政策页、明确拒绝文案、授权用户完成人工步骤的确认。

不得仅因为表单使用过 `productContactEmail` 就把它复制到证据标签、exact-result 摘要或可分享日志。`exactResult` / `lastError` 按上方 Brennan 规则写人类可读原因；仍禁止邮箱、密码、OTP、Cookie 等机密。

## 稳定完成事件 ID

一个逻辑 Complete 操作必须使用稳定的 event ID。

建议格式：

```text
shipmore:<runItemId>:complete:<opaque-random-id>
```

如果当前任务执行过 Final Action，直接使用 final-click journal 中的 `completionEventId`；这保证进程在 final click 后崩溃并恢复时仍能复用同一个 Complete ID。没有 Final Action 的路径才在第一次 Complete 前生成一次稳定 event ID。发送后 Complete 超时或连接中断时，用同一个 ID 和相同逻辑完成字段重试。

不要在不同 Run Item 或不同结果之间复用 event ID。

## Complete 结果构造

根据观察到的事实构造 Complete 载荷，不要根据期望指标构造。

### exactResult / lastError 人类可读原因（Brennan）

`exactResult` 与 `lastError` 必须是人类能理解的原因，不得只写入原始站点文案、浏览器堆栈或未解释的工具报错。

格式：`具体原因【报错信息】`

- **有原始报错**：人类可读原因 + 全角方括号 `【…】` 内附原文（过长截断）。
- **无原始报错**（如资格不符、内容面 no-action）：只写人类原因。
- **隐私**：仍禁止把邮箱、密码、OTP、Cookie、session ID、token URL、本机路径或进程参数写入这些字段。

示例：

```text
Contact Form 7 发信失败，提交未成功【There was an error trying to send your message. Please try again later. (wpcf7-form failed)】
AI 会员代充站，不是产品目录
```

### 接受审核

```json
{
  "status": "completed",
  "submissionStatus": "awaiting_approval",
  "verificationStatus": "no_verification_presented",
  "exactResult": "提交已被接受并进入审核队列"
}
```

完成前若本次不是 `unavailable`，先 `note-reachable-attempt` 重置该目录的连续不可达计数。

### 仅付费（含定价 Admin 同步）

```json
{
  "status": "completed",
  "submissionStatus": "paid_only",
  "exactResult": "仅有未授权付费提交档，无免费路径；Admin 定价同步成功"
}
```

若 Admin 定价同步失败，将人类可读 note 追加到 `exactResult` 或 `followUpNote`，例如 `Admin 定价同步失败【HTTP 401】`；仍 Complete 为 `paid_only`。

### 站点不可达（含连续 ×3 Admin rejected）

```json
{
  "status": "completed",
  "submissionStatus": "unavailable",
  "exactResult": "官方提交 URL 不可达（DNS/SSL）；Admin 状态同步成功"
}
```

第 3 次连续不可达时 helper 会尝试将目录标为 `rejected`；失败时同样只记人类可读说明如 `Admin 状态同步失败【HTTP <code>】`，Run Item 仍为 `unavailable`。

### 人工挑战

```json
{
  "status": "blocked",
  "submissionStatus": "blocked_manual_verification",
  "verificationStatus": "awaiting_manual_verification",
  "exactResult": "Turnstile 挑战需人工完成，当前无法继续提交"
}
```

### 缺少已验证资料

```json
{
  "status": "blocked",
  "submissionStatus": "blocked_missing_verified_data",
  "exactResult": "表单要求创始人姓名，已验证 Product 资料中不可用"
}
```

只有在仅付费、必需 backlink 验证、其他资格、既有状态和账号政策检查都完成后才使用。

### 资格不符（无原始报错）

```json
{
  "status": "completed",
  "submissionStatus": "ineligible",
  "exactResult": "AI 会员代充站，不是产品目录"
}
```

### 表单发信/接受失败（含原始站点报错）

```json
{
  "status": "completed",
  "submissionStatus": "rejected",
  "exactResult": "Contact Form 7 发信失败，提交未成功【There was an error trying to send your message. Please try again later. (wpcf7-form failed)】"
}
```

站点明确拒绝或表单回执证明未成功时使用；不得只粘贴 CF7/浏览器原文而不写人类原因。

### 最终动作结果不明

```json
{
  "status": "blocked",
  "submissionStatus": "submission_outcome_unknown",
  "exactResult": "最终 Submit 后超时，无法确认是否被接受【TimeoutError: page.waitForSelector: Timeout 30000ms exceeded】",
  "followUpNote": "重试前先检查账号历史、邮箱与公开页"
}
```

无原始超时串时，可只写人类原因：`最终 Submit 后超时，无法确认是否被接受`。

### 表单操作前浏览器/运行时故障

```json
{
  "status": "failed",
  "submissionStatus": "not_attempted",
  "lastError": "没有可用的已认证浏览器控制面"
}
```

有原始工具/浏览器报错时写成：`没有可用的已认证浏览器控制面【<原始报错，过长截断>】`。已有更强的真实生命周期状态时，使用原状态，不要改成 `not_attempted`。

## 恢复

恢复是基础设施层面的队列修复，不代表站点动作失败。

过期租约可以恢复为 `queued`。后续 worker 必须重新读取 claim 载荷和浏览器/站点状态后再继续。不要仅因前一个 worker 租约过期就假设它没有执行任何操作。

如果前一个 worker 可能在租约丢失前执行了最终动作，先读取本机 final-action journal。journal 存在时绝不再次 final-click，只做结果核验。跨主机恢复时本地 journal 不可见，因此必须优先 same-host recovery；无法证明原动作未发生时按 `submission_outcome_unknown` 处理。当前 Queue API 没有服务器侧 final-action fence，详见 [production-hardening.md](production-hardening.md)。
