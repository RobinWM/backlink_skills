# Shipmore Queue API 契约

## 端点

Queue 的 claim/heartbeat/complete/recover 使用以下认证端点：

```text
POST {BACKLINK_APP_URL}/api/backlinks/agent/queue
x-api-key: {SHIPMORE_API_KEY}
Content-Type: application/json
```

`SHIPMORE_API_KEY` 为 Dashboard 个人 API key。生产不再接受共享 `BACKLINK_AGENT_TOKEN` 或 `Authorization: Bearer`；跨用户 run 访问由服务端拒绝。不得在 campaign record、证据、截图或 completion metadata 中记录 API key。

必需 backlink 注册使用独立端点（同一鉴权）：

```text
POST {BACKLINK_APP_URL}/api/outbound-links
x-api-key: {SHIPMORE_API_KEY}
Content-Type: application/json
```

请求体：

```json
{
  "runItemId": "<leased-run-item-id>",
  "workerId": "<same-worker-id-used-to-claim>",
  "linkedHref": "<optional-verified-exact-url-on-current-directory-hostname>"
}
```

`linkedHref` 可选；省略时服务端继续使用当前 Run Item 的 `directoryUrl`。提供时必须是 http(s) URL，且 hostname（忽略开头 `www.`）必须与当前 Directory hostname 一致。它用于目录明确要求精确 listing URL 的场景，必须来自当前实时页面/响应，不能猜测。

调用前发送 heartbeat。非成功响应或租约丢失/归属异常/过期都是本 worker 尝试的终止条件：停止，不要继续提交目录。

随附的 `add-outbound-link` 命令会完成注册和验证，可通过 `--linked-href` 传入精确目标 URL。命令只抓取 Product 首页，跟随普通 HTTP 重定向，解析 `<a href>`，每 20 秒轮询，最多 6 次；验证目标以 API 返回的实际 `linkedHref` 为准。hostname/path 必须精确匹配；`http/https`、开头 `www.` 和结尾斜杠可不同。超时输出 `backlink verification timeout` 并以非零状态退出。

## Claim

请求：

```json
{
  "operation": "claim",
  "runId": "<run-id>",
  "workerId": "<stable-worker-id>",
  "leaseSeconds": 300,
  "hostId": "<optional-persistent-worker-instance-id>",
  "provider": "ego-browser | default | agent-browser",
  "claimPhase": "auto | regular | closing"
}
```

成功的 claim 会返回 `data.id`，将其作为后续 heartbeat 和 complete 的 `runItemId`。载荷还包含既有提交元数据、目录属性（含可选 `directoryExperiences` 公开经验）、调度亲和字段（`schedulePhase`、`deferReason`、`deferCount`、`recoveryNote`、`crossHostTakeover`）、Product 资料、资源、`productMarkdown` 和 `productTemplate`（若有）。

`reason` 含义：

- `claimed`：新任务已租给本 worker；
- `reused`：同一 `runId + workerId` 已持有活跃任务，应恢复返回的任务；
- `queue_waiting`：当前常规任务均处于 `notBeforeAt` 等待期，载荷附带 `nextAvailableAt`，managed worker 会短暂退避后再 `claim`；
- `run_paused`：Run 暂停，不得执行可变浏览器操作；
- `run_terminal`：Run 已完成或取消，停止；
- `queue_empty`：没有排队任务，停止 worker loop；
- `run_not_found`：Run 无效，视为配置/错误状态。

响应可能丢失时，用相同 `runId` 和 `workerId` 重试 claim，预期返回 `reused`。生产 workerId 必须是持久化且跨机器不冲突的 instance/slot ID；不要在多机部署中复用 `shipmore-worker-01` 这类通用名称。

### 调试模式：屏蔽历史 Submission 业务字段

当前 Queue client 默认启用该调试行为：

```text
SHIPMORE_DEBUG_IGNORE_HISTORY=1
```

如需恢复正常历史生命周期判断，显式设置 `SHIPMORE_DEBUG_IGNORE_HISTORY=0`。启用时，随附的 Queue client 会在 **claim 响应交给 worker 前**生成一个去历史化视图，并增加：

```json
{"debugHistoryIgnored": true}
```

它不会修改服务端 claim/lease 语义，也不会把 `reused` 伪装成 `claimed`。Run Item ID、Run Item status、worker/lease 字段和 reason 保持原样。

业务历史字段按以下方式归一化：

```text
submissionStatus   -> not_attempted
verificationStatus -> not_checked

route/accountAlias/actionChannel/contentSurface/... -> null
submittedAt/exactResult/evidenceReference/publicListingUrl -> null
backendCheckedAt/mailboxCheckedAt/publicPageCheckedAt/lastCheckedAt -> null
followUpAt/followUpNote -> null
emailSendAttempts -> 0
```

Product、Directory、有效提交身份字段不变。

该模式只改变 worker 的本地 claim 视图，不删除数据库历史。provider lock、browser restore、lease guard、final-action journal 和 completion eventId 仍必须执行。Complete 仍会正常写回本次结果，因此只能用于明确的调试 Run/调试数据，不应用于需要保留历史生命周期的生产记录。

## Heartbeat

请求：

```json
{
  "operation": "heartbeat",
  "runItemId": "<run-item-id>",
  "workerId": "<same-worker-id-used-to-claim>",
  "leaseSeconds": 300
}
```

Heartbeat 会将 claimed 任务转为 running，并从 heartbeat 时间延长租约。收到 `409 Lease is missing, expired, or owned by another worker` 时必须停止修改目录，也不得假装仍拥有任务而调用 complete。

## Complete

请求示例：

```json
{
  "operation": "complete",
  "eventId": "<stable-id-for-this-logical-completion>",
  "runItemId": "<run-item-id>",
  "workerId": "<same-worker-id>",
  "status": "completed",
  "submissionStatus": "awaiting_approval",
  "verificationStatus": "no_verification_presented",
  "exactResult": "提交已被接受并进入审核队列",
  "evidenceReference": "ev-opaque-123",
  "publicListingUrl": null,
  "followUpAt": null,
  "followUpNote": null
}
```

Run Item 的终止状态：

```text
completed
blocked
failed
skipped
```

可选字段：`verificationStatus`、`lastError`、`exactResult`、`evidenceReference`、`publicListingUrl`、`backendCheckedAt`、`mailboxCheckedAt`、`publicPageCheckedAt`、`followUpAt`、`followUpNote`。时间必须是 API 接受的 ISO 8601 日期时间。`failed` 必须有非空 `lastError`；`published` 必须有非空公开列表 URL。`exactResult` / `lastError` 必须是人类可读原因，格式 `具体原因【报错信息】`（无原始报错则只写原因）；不得只贴原始站点/浏览器报错，也不得写入邮箱、密码、OTP、Cookie 等机密。

### Complete 幂等

`eventId` 标识一个逻辑完成操作。第一次请求前生成并保留稳定 event ID；响应丢失或不确定时，用相同 event ID 和相同逻辑字段重试。

```text
第一次成功：idempotent = false
同一操作重试：idempotent = true
```

不要仅因网络响应丢失就生成新的 event ID。有 Final Action 时，managed runtime 应使用 final-action journal 中预先生成的 `completionEventId`。

## Recover

恢复所有过期租约：

```json
{"operation":"recover"}
```

只恢复一个 Run：

```json
{"operation":"recover","runId":"<run-id>"}
```

恢复会把过期的 claimed/running 任务改回 queued，清除 worker/lease 字段并记录恢复错误。租约过期本身不会立即改写记录，后续 recover 或 claim 才会触发转换。

## 租约策略

API 接受 30–3600 秒租约。交互式浏览器任务使用 300 秒时，目标是每 60–120 秒 heartbeat；可预测的长步骤可使用更长租约，但仍要定期 heartbeat。用户交接前尽可能延长租约；过期后停止作为所有者操作，让 recover/reclaim 建立新租约。

## Claim 载荷是任务信封

worker 必须以返回的 claim 载荷作为契约，不得依赖 Shipmore 内部数据库结构。字段可能来自 Product 事实、用户提交默认值或产品级覆盖值，Shipmore 会在返回任务前完成解析。

### Run Item

```text
id
runId
queueOrder
status
claimedBy
claimedAt
heartbeatAt
leaseExpiresAt
```

### 既有 Submission 快照

```text
productDirectoryId
submissionStatus
verificationStatus
route
accountAlias
submittedAt
exactResult
evidenceReference
publicListingUrl
backendCheckedAt
mailboxCheckedAt
publicPageCheckedAt
lastCheckedAt
followUpAt
followUpNote
```

当 `debugHistoryIgnored=true` 时，上述字段除 `productDirectoryId` 外按前述调试规则归一化，不得作为历史事实恢复使用。

### Directory

```text
directoryId
directoryName
directoryUrl
submitUrl
directoryPricing
directoryCategory
directoryDofollow
directoryAccountRequired
```

### Product 事实和内容

```text
productId
productName
productUrl
productDescription
productCategoryId
productTagline
productPricingModel
productTwitterUrl
productGithubRepoUrl
productLogo
productOgImage
productMarkdown
productTemplate
```

`productGithubRepoUrl` 是 Product 的官方仓库/源码 URL，仅有该字段不能证明开源。需要 OSS 资格时必须有独立已验证证据。

### 有效提交身份

```text
productContactEmail
productCompanyName
productFounderName
productLinkedinUrl
productFounderGithubUrl
```

这些值已经由 Shipmore 根据账号默认值和产品覆盖值解析完成。不要在 Skill 中重建回退逻辑。优先使用明确字段；`productMarkdown` 只能概括已有事实，不能虚构创始人、公司、邮箱、上线时间、价格、社交账号或开源状态。

如果专用 claim 字段为空，不得从无关文本静默推断。可在运行时清楚验证官方产品站点的当前事实，否则使用 `blocked_missing_verified_data`。`productContactEmail` 只能用于授权表单，不得复制到 exactResult、证据标签、截图或可分享日志。

`directoryDofollow` 只是目录元数据，不能作为操纵排名或索要 followed link 的指令。

`directoryPricing` 为 claim 快照中的目录定价枚举：`free` | `paid` | `backlink`。实时观察与之不一致时，通过下方 Directory Admin API 纠正。单路径分类：站点标 Free/$0 但仍要求 badge / reciprocal / backlink 时观察为 **`backlink`，绝不能记 `free`**；真 `free` 仅限无付款且无上述要求。页面多路径并存时，在正确分类后再按 **`free` > `backlink` > `paid`** 收敛为单一枚举（见 `map_observed_pricing` / `resolve_observed_pricing` / `sync-observed-pricing`）。


## Directory Admin API

可选、非阻断。优先与 Queue 相同：个人 `SHIPMORE_API_KEY` + 请求头 `x-api-key`；服务端应按调用方 admin 角色授权（ShipMore 仍在落地）。**不要**再配置或生成共享 `DIRECTORY_ADMIN_API_TOKEN`。完整契约见 shipmore-app-nextjs `docs/apis/DIRECTORY-ADMIN-API.md`。Skill 侧通过 `scripts/directory_admin_client.py` 调用，避免在 shell 历史中手写带 secret 的 curl。

### 全量更新

```text
PATCH {BACKLINK_APP_URL}/api/admin/directories
x-api-key: {SHIPMORE_API_KEY}
Content-Type: application/json
```

定价纠正示例：

```json
{
  "directoryId": "<claim directoryId>",
  "pricing": "paid"
}
```

`pricing` 仅允许 `free` | `paid` | `backlink`。存在 `backlinkDirsItemId` 时服务端会同步 BLDirs。也可携带 `status`、`rejectedReason`、`remark`、`dofollow` 等字段；`remark` 对应 Admin「反向链接」列表的「备注」列。本 Skill 默认定价只用 `pricing`，拒绝目录优先用下方 status-only 端点。

当 `status` 为 `rejected` 且携带非空 `rejectedReason`、又未显式提供非空 `remark` 时，客户端会把 `rejectedReason` 同步写入 `remark`，避免 Admin 备注列空白；若同时传了显式 `--remark` / `remark`，则保留显式值、不覆盖。非 `rejected` 状态（或未设 `status`）即使有 `rejectedReason` 也不会自动镜像到 `remark`。允许单独只更新 `remark`。

CLI：

```bash
python3 scripts/directory_admin_client.py admin-update-directory \
  --directory-id <directoryId> --pricing paid

# 单独更新 Admin 备注列
python3 scripts/directory_admin_client.py admin-update-directory \
  --directory-id <directoryId> --remark '人工备注'

# 拒绝时未传 --remark：rejectedReason 会自动写入 remark
python3 scripts/directory_admin_client.py admin-update-directory \
  --directory-id <directoryId> \
  --status rejected \
  --rejected-reason 'permanent_site_ineligible:press_release_only'

python3 scripts/directory_admin_client.py sync-observed-pricing \
  --directory-id <directoryId> \
  --claim-pricing free \
  --observed-pricing paid

# 同页多路径时可用逗号分隔；先按路径分类，再按 free > backlink > paid 收敛
# （下例含真 free 路径，结果为 free）
python3 scripts/directory_admin_client.py sync-observed-pricing \
  --directory-id <directoryId> \
  --claim-pricing paid \
  --observed-pricing free,paid,backlink

# Free/$0 但仍要求 badge → 单路径观察为 backlink（绝不能传 free）
python3 scripts/directory_admin_client.py sync-observed-pricing \
  --directory-id <directoryId> \
  --claim-pricing free \
  --observed-pricing 'free with badge'
```

### 仅更新状态

```text
PATCH {BACKLINK_APP_URL}/api/admin/directories/status
x-api-key: {SHIPMORE_API_KEY}
Content-Type: application/json
```

```json
{
  "directoryId": "<directoryId>",
  "status": "rejected"
}
```

`status` 允许 `active` | `pending` | `rejected`。服务端会按 Admin UI 语义同步 BLDirs `forceHidden`。

CLI：

```bash
python3 scripts/directory_admin_client.py admin-update-directory-status \
  --directory-id <directoryId> --status rejected

python3 scripts/directory_admin_client.py note-unavailable \
  --directory-id <directoryId> \
  [--shipmore-consecutive-count 3]
```

### Worker 调用时机

| 条件 | 动作 | Complete 仍使用 |
| --- | --- | --- |
| 实时定价枚举 ≠ claim `directoryPricing` | `pricing` PATCH（或 `sync-observed-pricing`） | 常规 submission status（如 `paid_only`） |
| 本次为站点不可达含义的 `unavailable`，且连续第 3 次 | `status` PATCH → `rejected`（或 `note-unavailable`） | `unavailable` |
| 其他 status | **不调用** Admin API | 按 status-mapping |

连续 unavailable 计数：优先 Shipmore claim/product-directory 历史中该 `directoryId` 的连续 `unavailable` 证据（`--shipmore-consecutive-count`，含本次）；否则本地 `SHIPMORE_DIRECTORY_UNAVAILABLE_DIR`（默认 `~/.shipmore/directory-unavailable`）。任意非 unavailable 的成功尝试后调用 `note-reachable-attempt` 重置。

### 失败处理

API key 缺失、401 或非 2xx：在 `exactResult` / `followUpNote` 记录人类可读、非机密说明，例如 `Admin 定价同步失败【HTTP 401】` 或 `Admin 状态同步失败【缺少 API key 或网络错误】`。**仍完成 Run Item**。响应 JSON/日志不得包含 API key。`sync-observed-pricing` / `note-unavailable` 在 Admin 失败时仍以 exit 0 输出 JSON note，便于 worker 继续 Complete。


## Final Action 服务端 fencing 与三期扩展端点

详见 [RFC-SHIPMORE-BACKEND-PHASE3.md](../RFC-SHIPMORE-BACKEND-PHASE3.md)。本客户端已支持以下三期扩展操作（完全向后兼容老服务端/老 Worker）：

- **异步延后（`operation: "defer"`）**：释放当前租约并将任务放回队列等待 `notBeforeAt`（`awaiting_email`）或转入批尾集中收尾阶段（`manual_verification` + `phase: "closing"`）；`recoveryNote` 严禁包含原始邮箱、凭据或带 query 的 token URL。
- **跨主机原子 Fencing（`operation: "prepare_final_action"` / `"release_client_blocked_final_action"`）**：配置 `BACKLINK_APP_URL` + `SHIPMORE_API_KEY` 时默认启用（可显式设 `SHIPMORE_SERVER_FINAL_ACTION_FENCE=0` 关闭）。启用时 `final_action_guard.py` 会在写入本地 journal 前先向服务端申请 `fenceToken` 与稳定 `completionEventId`，并在确认纯前端拦截且零业务请求时同步释放服务端 fence。未开启或离机调试时由本机 durable journal 保底；若 `claim` 返回 `crossHostTakeover: true` 且无法证明原机未执行最终动作，只能只读核验或记 `submission_outcome_unknown`。
- **目录公开经验写回（`POST /api/directories/{directoryId}/experiences`）**：通过 `scripts/site_experience_client.py` 追加经隐私硬校验的公开目录操作经验（可选、失败不阻断 `complete`）。
