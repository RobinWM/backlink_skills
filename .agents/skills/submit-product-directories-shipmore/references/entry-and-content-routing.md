# 入口发现、站内去重与内容面分类

本规则用于浏览器 worker 在进入任何可变表单操作前，确认当前页面到底是什么入口。它只产生浏览器侧观察结果和现有 Shipmore evidence，不创建本地队列，也不替代 Shipmore 的生命周期状态。

## 入口发现顺序

每个 Directory 从规范首页或 claim 返回的官方 `submitUrl` 开始：

1. 读取首页、导航、页脚、登录后区域和站内搜索；
2. 只把真实链接或按钮发现的当前入口作为候选；
3. 如果 `submitUrl` 发生重定向，记录最终官方路由并重新检查入口类型；
4. 已保存的深链只能作为线索，不能直接证明它仍是有效提交路由；
5. 只有常规导航、搜索和真实控件都找不到可验证入口时，才使用视觉检查页面首、中、尾三段；
6. 视觉发现的候选仍必须通过真实链接、按钮、表单或最终路由核验。

不得因为页面出现 `Submit`、`Post`、`Add` 或类似文字就直接进入表单。必须先确认它对应的业务入口和目标对象。

## 入口类型

将观察到的入口归为以下一种：

```text
directory_listing
product_profile
claim_listing
blog_post
short_note
long_post
unknown_content_editor
official_contact_email
```

### 可执行入口

- `directory_listing`：目录收录表单，目标是公开展示产品规范 URL；
- `product_profile`：产品/工具资料页表单，目标是创建或更新产品资料；
- `claim_listing`：认领已有产品列表，必须另行确认认领动作授权；
- `blog_post`：已确认的**博客站**文章/博客发布入口（Brennan 2026-12-25：博客站以后直接发文）。worker 基于已验证 Product 事实撰写**一篇**文章并执行一次 Publish/Submit；保存草稿后先看同稿预览（无预览则重开草稿回读）确认排版、图片和真实规范外链无误后再发布；发布取得公开 URL 后，独立打开公开读者页核验文章正文与链接可见（若进入审核队列则按原生回执记 `awaiting_approval`）。结果按实际观察映射为 `published` / `awaiting_approval` / `submitted` / `submission_outcome_unknown` 等既有状态，不得发明新 submission status；
- `official_contact_email`：目标站官方 Contact、投稿、资源推荐或合作页面提供的一对一联系邮箱。

### 禁止自动执行的内容入口

以下入口只做分类和证据记录，不得填写、预填、保存草稿、提交、发布或自动交给人工继续写作：

```text
short note — no action
long post — no action
unknown — no action
```

- `short_note`：短贴、简短动态、短消息或微博客式编辑器；Complete 时使用 `short_note_no_action`；
- `long_post`：非博客站的长文、Guest Post 投稿台，或无法归入已确认博客站发文入口的长文编辑器；Complete 时使用 `long_post_no_action`；
- `unknown_content_editor`：无法确认是目录资料页、博客站发文入口还是其他内容编辑器的入口；Complete 时使用 `unknown_no_action`。

**论坛 / 社区讨论**（论坛发帖、版块线程、社区问答、讨论区回复等）一律保持原 no-action 规则：按实际形态归入 `short_note` 或 `long_post`（或无法确认时用 `unknown_content_editor`），不得当作 `blog_post` 发文。

### 博客站与相邻类型的区分

只有同时满足以下条件，才可将入口分类为可执行的 `blog_post`：

1. 目标站本身是博客站 / 文章发布站（以文章流、Blog、Articles、Posts 为主要内容形态），而不是目录收录站、产品墙、论坛或短贴社区；
2. 当前入口是该站原生的文章/博客撰写与发布界面（如 New Post、Write Article、Blog Editor、Create Post），包含标题与正文类字段，目标是发布一篇文章；
3. 不是短贴/动态编辑器（`short_note`），不是论坛/讨论发帖，也不是无法确认类型的编辑器（`unknown_content_editor`）。

不得把以下情况误判为 `blog_post`：

- 短贴、短 note、状态更新 → `short_note` → `short_note_no_action`；
- 论坛、社区线程、讨论区 → 保持 no-action（见上）；
- 入口类型无法安全确认 → `unknown_content_editor` → `unknown_no_action`；
- 目录收录表单中的 `Description`、`Introduction`、FAQ、Use Cases 或其他产品说明字段 → 仍属于 `directory_listing`，即使字段要求 Markdown 或较长篇幅；不能因为表单出现 `Publish` 或要求长文案，就把目录收录误分类为内容编辑器。

非博客站的独立 Guest Post / 长文投稿入口仍使用 `long_post` → `long_post_no_action`，不得因为“也是长文”就改判为博客站直接发文。

### no-action 完成映射

对仍属 no-action 的内容编辑器站点，结果分类为 `ineligible`，不能分类为 `unavailable` 或 `submission_failed`。页面上的 `Post`、`Publish` 或 `Submit` 按钮不构成例外。Complete 示例：

```text
Run Item status  = completed
submissionStatus = ineligible
contentSurface   = short_note_no_action | long_post_no_action | unknown_no_action
exactResult      = 内容编辑器入口，属于 no-action，不填写不提交
```

对已确认的 `blog_post`，不得使用上述 no-action / `ineligible` 捷径；写一篇并发布后，按观察到的真实结果选用既有 submission status，`contentSurface` 记为 `blog_post`。

## 站内重复检查

在填写任何产品字段或执行认领前，使用站点真实的搜索控件完成以下查询：

1. 规范 Product URL；
2. 带和不带尾部斜杠的 URL 变体；
3. 裸域名；
4. 官方品牌名或产品名；
5. 从候选标题发现的词序、空格、连字符和大小写变体。

还要检查可用的账号后台、近期列表和分类列表。每个候选结果都必须打开或读取实际出站 URL，再与规范 URL 和域名进行归一化比对。标题相同或不同都不能单独作为重复结论。

对 `blog_post`，站内去重仍须在撰写前完成：若站内已有指向规范 Product URL/域名的等价文章或列表，使用 `duplicate_no_action`，不得再发第二篇。

### 观察结果

使用现有 `evidenceReference` 保存查询词、触发方式、结果 URL、结果数量、候选标题和实际出站 URL。`exactResult` 只保留人类可读摘要（Brennan：`具体原因【报错信息】`；无原始报错则只写原因），例如：

```text
站内去重已通过：5 次查询，0 条匹配出站 URL
站内已确认重复：现有列表指向规范产品 URL
```

如果命中规范 URL 或规范域名，停止当前 Directory，使用 `duplicate_no_action`。不得继续登录、填写或提交。

如果站内没有搜索能力，或无法完整核验候选结果，不得静默当作已清除。只有当前批次明确授权时，才允许一次直接尝试，并记录具体缺口、已完成检查和授权引用。

## 结果与执行边界

目录出现 backlink、reciprocal/permanent backlink、link back 或 Badge 要求时，先执行 Shipmore outbound-link 并验证 Product 首页。对于纯 backlink/reciprocal/permanent backlink，验证通过后条件已经满足，直接继续，不得转而寻找 Badge 入口。对于 Badge 场景，原生 `Verify Badge`、`Check Backlink`、`Verify`、`Continue` 或等价 verifier **可以依赖表单状态**：如果当前不可执行、disabled 或只在后续步骤出现，允许继续填写所有安全、可逆且由已验证 Product 数据支持的字段，把页面推进到最终动作之前，再重新寻找并实际执行 verifier。不得仅因 verifier 未解锁、看到 `reciprocal`/`permanent`/`badge`、示例代码、固定尺寸或没有图片 Badge 就阻塞/判 `ineligible`。如果目录明确要求链接到当前 Directory hostname 下的精确 listing URL，并且该 URL 能从实时页面/响应中验证，则使用 outbound-link 自定义 `linkedHref`，不得把这一要求视为能力缺失。只有在表单已经准备到最终动作前后，原生校验明确失败并指出普通链接不足，或始终没有 verifier 且页面技术要求明确不可歧义地要求 endpoint 无法实现的特定图片、HTML/script/属性或指定锚文本时，才进入额外修改判断。

入口发现和站内去重必须发生在以下动作之前：

- 登录或注册（仅为目录认证或博客站发文认证而必需的登录除外）；
- 填写产品字段或撰写博客正文；
- 上传素材；
- 保存草稿；
- 接受非必需协议或订阅；
- Submit、Publish、Claim 或发送官方邮件。

站内搜索已确认重复、入口属于 no-action 内容编辑器（短贴、非博客长文、论坛/讨论、未知编辑器）或入口类型无法安全确认时，停止该站并保留当前页面和 evidence reference。不要为了获得更清晰的结果而反复提交或创建第二个账号。已确认的 `blog_post` 不在此停止范围内：去重通过后继续撰写一篇并发布。
