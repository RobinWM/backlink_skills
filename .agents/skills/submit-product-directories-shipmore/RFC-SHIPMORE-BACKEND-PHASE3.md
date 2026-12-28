# Shipmore 后端三期提效对接方案（RFC）

> 面向仓库：`shipmore-app-nextjs`（后端权威队列/目录元数据）与 `backlink_skills/.agents/skills/submit-product-directories-shipmore`（浏览器执行 Worker）。
>
> 前置基线：Worker 侧已完成一期（[IMPLEMENTATION-MERGED-ADOPTIONS.md](IMPLEMENTATION-MERGED-ADOPTIONS.md)）与二期（标签页配额 `tab_budget.py`、点击前后基线与瞬时回执捕获 `submission_evidence.py`、前端校验拦截安全释放、Complete 前本地证据一致性校验）。

---

## 1. 背景与目标

二期已将单次提交的浏览器稳定性与误报率压低，但跨 Product、跨站点的吞吐与人工体验仍存在三个必须由 **Shipmore 服务端权威状态机** 承接的瓶颈（Worker 侧绝不建立第二套本地队列）：

1. **重复探索成本高**：多个 Product 投递同一 Directory 时，每次都要重新摸索免费档入口、表单字段限制、Logo 规格与回执位置。
2. **等待型阻塞浪费并发槽位与人工注意力**：
   - Magic link / 验证邮件目前同步轮询最多 2 分钟，占住并发槽位和 lease；
   - 人机验证（CAPTCHA / Turnstile）目前只能直接 `blocked_manual_verification` 终止，或在并发/桌面控制模式下打断正常批跑、甚至发生多 Worker 抢占桌面。
3. **跨主机恢复边界（既有 P0/P1 遗留）**：[production-hardening.md](references/production-hardening.md) 记录的同机亲和（`hostAffinity`）与跨主机 `prepare_final_action` fencing 尚未在服务端落地，且与本期的“异步延后回到原浏览器会话”共享同一套字段设计，适合一次改表合并落地。

### 非目标

- 不在 Worker 侧引入本地 SQLite 控制面或第二套队列；
- 不改变既有 `claim` / `heartbeat` / `complete` / `recover` 的向后兼容行为；
- 不允许目录经验存储任何 Product 私有事实、账号凭据、邮箱或带令牌链接。

---

## 2. 能力一：目录级公开经验沉淀（`directoryExperiences`）

### 2.1 数据模型

新增表 `directory_experience`（或作为 `directory` 的结构化子表，按 `directoryId` 归属，跨用户/跨 Product 共享）：

| 字段 | 类型 | 约束 / 说明 |
| --- | --- | --- |
| `id` | string / uuid | 主键 |
| `directoryId` | string | 外键指向 `directory.id`，建索引 `(directoryId, observedAt DESC)` |
| `kind` | enum | `entry` \| `field` \| `image` \| `free_tier` \| `verify_entry` |
| `note` | varchar(180) | 简短公开操作经验，不含任何私有信息 |
| `noteHash` | char(64) | `sha256(directoryId + ":" + kind + ":" + normalize(note))`，唯一索引防重复写入 |
| `observedAt` | date / timestamp | 观察日期（ISO `YYYY-MM-DD`） |
| `verifiedPublic` | boolean | 必须为 `true` 才允许入库 |
| `createdByWorkerId` | string (nullable) | 仅作审计追溯，不下发给其他用户 |
| `createdAt` | timestamp | 创建时间 |

- **容量控制**：`claim` 下发时每个目录默认只返回按 `observedAt DESC, createdAt DESC` 排序的最近 **10 条**；旧经验随新观察自然沉底，页面改版后由新条目覆盖认知。

### 2.2 双重隐私与质量硬过滤（服务端 + Worker 侧一致）

任一写入请求在服务端落库前**必须**执行硬校验（不通过返回 `400`，不静默截断敏感串）：

1. `verifiedPublic === true`；
2. `kind` 属于 `{"entry", "field", "image", "free_tier", "verify_entry"}`；
3. `note` 去除首尾空白后长度 `1..180`，不含换行符 `[\r\n]` 和管道符 `|`；
4. 禁止匹配以下任一模式（与 Worker 侧 `diagnostic_sanitizer.py` 及 upstream `site_experience.py` 对齐）：
   - 任意 URL：`https?://`；
   - 任意邮箱地址：`[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}`；
   - 电话号码形态：`(?:\+?\d[\d ()-]{7,}\d)`；
   - 敏感关键词与键值对：`password|passwd|cookie|token|secret|otp|magic[-_]?link|x-api-key|authorization|密码|口令|凭据|令牌|会话|账号|邮箱地址|收件人|手机号|回执编号|投稿编号`；
   - 超长不透明串（疑似 token/key）：`\b[A-Za-z0-9_-]{32,}\b`。

### 2.3 API 契约

#### A. 下发：扩展 `claim` 响应中的 `Directory` 块

无需新增查询接口，`POST /api/backlinks/agent/queue`（`operation: "claim"`）在 `data` 中新增可选字段：

```json
{
  "directoryId": "dir_123",
  "directoryName": "Example Directory",
  "directoryUrl": "https://directory.example",
  "submitUrl": "https://directory.example/submit",
  "directoryExperiences": [
    {
      "kind": "free_tier",
      "note": "免费提交入口位于 Pricing 页底部 Basic Free 卡片",
      "observedAt": "2026-12-28"
    },
    {
      "kind": "image",
      "note": "Logo 仅接受正方形 PNG 且不大于 2MB",
      "observedAt": "2026-12-28"
    }
  ]
}
```

#### B. 写入：独立轻量端点（可选、非阻断）

复用个人 API Key 鉴权（`x-api-key: {SHIPMORE_API_KEY}`），失败不得阻断 Run Item 的 `complete`：

```text
POST {BACKLINK_APP_URL}/api/directories/{directoryId}/experiences
x-api-key: {SHIPMORE_API_KEY}
Content-Type: application/json
```

请求体：

```json
{
  "runItemId": "<leased-run-item-id>",
  "workerId": "<same-worker-id>",
  "kind": "free_tier",
  "note": "免费提交入口位于 Pricing 页底部 Basic Free 卡片",
  "observedAt": "2026-12-28",
  "verifiedPublic": true
}
```

响应：

```json
{
  "success": true,
  "deduplicated": false,
  "data": {
    "id": "exp_001",
    "directoryId": "dir_123",
    "kind": "free_tier",
    "note": "免费提交入口位于 Pricing 页底部 Basic Free 卡片",
    "observedAt": "2026-12-28"
  }
}
```

- 服务端校验 `runItemId + workerId` 指向该 `directoryId`（防止越权污染无关目录），命中 `noteHash` 时返回 `200 { success: true, deduplicated: true }` 保持幂等。

### 2.4 Worker 侧使用规则

- **读取**：`directoryExperiences` 仅作先验线索；当实时页面与历史经验冲突时，**始终以当前实时页面为准**。
- **写回**：仅在当前 Run Item 实测确认了可跨产品复用的公开 UI 行为时追加 1–2 条，并经客户端本地隐私校验后发送；调用失败只记非机密日志，继续完成 `complete`。

---

## 3. 能力二：异步延后调度与批尾集中收尾（`defer` + `closing`）

### 3.1 核心流转

```text
queued (regular)
   │
   ▼ claim(hostId, provider)
claimed / running
   ├── 正常完成 / 永久阻塞 / 失败 ──► complete(...) ──► terminal
   │
   ├── 慢速验证邮件 / Magic Link ──► defer(reason=awaiting_email, phase=regular, notBeforeAt=+60s)
   │                                       │  (立即释放 worker 槽位，去跑其他目录)
   │                                       ▼ 到点后优先回到原 hostId + provider
   │                                  re-claim ──► 查邮箱续跑 ──► complete
   │
   └── 人机验证 / 需人工现场接管 ──► 填完可填字段后 defer(reason=manual_verification, phase=closing)
                                           │  (常规站继续全速推进)
                                           ▼ 当 Run 中无可执行 regular 任务后
                                      claim(claimPhase=closing, hostId)
                                           │  (同机获取视觉互斥锁，逐站独占前台交接)
                                           ▼ 回到原页核验站方真实状态 ──► complete
```

### 3.2 `run_item` 最小字段增量

在现有 `run_item` 表上增加以下可空/带默认值的列（兼容所有既有历史数据）：

| 字段 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `schedulePhase` | enum | `'regular'` | `'regular'` \| `'closing'` |
| `deferReason` | enum (nullable) | `null` | `'awaiting_email'` \| `'manual_verification'` |
| `notBeforeAt` | timestamp (nullable) | `null` | 早于该时间点不得被 `claim` |
| `deferCount` | int | `0` | 累计延后次数，防死循环 |
| `preferredHostId` | string (nullable) | `null` | 期望回到的宿主机持久化 ID（`worker_identity.py`） |
| `preferredProvider` | string (nullable) | `null` | 期望回到的浏览器 provider（`ego-browser` \| `agent-browser`） |
| `recoveryNote` | varchar(500) (nullable) | `null` | 非机密恢复摘要（如已填字段、当前停驻阶段、公开入口；禁止带 token/邮箱） |

建议索引：`(runId, status, schedulePhase, notBeforeAt, queueOrder)`。

### 3.3 Queue API 增量：`operation: "defer"`

端点不变：`POST {BACKLINK_APP_URL}/api/backlinks/agent/queue`。

请求体：

```json
{
  "operation": "defer",
  "runItemId": "<leased-run-item-id>",
  "workerId": "<same-worker-id>",
  "reason": "awaiting_email",
  "phase": "regular",
  "notBeforeAt": "2026-12-28T11:02:00Z",
  "preferredHostId": "shipmore-win01-a8f03172bc94de10",
  "preferredProvider": "ego-browser",
  "recoveryNote": "已触发登录邮件，等待到达后由原会话续跑",
  "submissionStatus": "awaiting_email_verification"
}
```

服务端处理约束：

1. **租约校验**：与 `heartbeat` / `complete` 相同，必须是当前有效租约所有者，否则返回 `409`；
2. **延后上限熔断**：
   - `awaiting_email` 默认单任务最多延后 **3 次**（如 +60s / +120s / +180s）；
   - `manual_verification` 默认单任务最多延后 **1 次**（转入 `closing` 等待集中收尾）；
   - 超过上限时拒绝 `defer`（返回 `409 { reason: "defer_limit_exceeded" }`），由 Worker 按常规终态 `complete(status="blocked", ...)` 结束，避免任务永远在队列打转；
3. **状态变更**：将 `run_item.status` 置回 `queued`（清除 `claimedBy` / `leaseExpiresAt`），写入上述延后元数据并 `deferCount += 1`；若携带 `submissionStatus`，仅允许写回对应的非终态（`awaiting_email_verification` / `form_in_progress` / `blocked_manual_verification`），**绝不得降级覆盖**既有 `published` / `submitted` / `awaiting_approval` / `submission_outcome_unknown`；
4. **隐私校验**：`recoveryNote` 执行与 `exactResult` 相同的脱敏检查（禁止原始邮箱、密码、OTP、magic link、token URL）。

响应：

```json
{
  "success": true,
  "reason": "deferred",
  "data": {
    "id": "<run-item-id>",
    "status": "queued",
    "schedulePhase": "regular",
    "deferReason": "awaiting_email",
    "deferCount": 1,
    "notBeforeAt": "2026-12-28T11:02:00Z"
  }
}
```

### 3.4 `claim` 调度扩展（完全向后兼容）

`claim` 请求增加 3 个可选字段（老 Worker 不传时保持原行为）：

```json
{
  "operation": "claim",
  "runId": "<run-id>",
  "workerId": "<stable-worker-id>",
  "leaseSeconds": 300,
  "hostId": "shipmore-win01-a8f03172bc94de10",
  "provider": "ego-browser",
  "claimPhase": "auto"
}
```

- `claimPhase` 可选值：
  - `"auto"`（默认）：先跑完 `regular`，当 Run 中无任何可领且未过期的 `regular` 任务时再自动进入 `closing`；
  - `"regular"`：只领常规任务（适合无人值守后台并发池，跳过需人工交接的验证收尾）；
  - `"closing"`：只领批尾验证收尾任务（适合有人工在场的单槽位桌面收尾 worker）。

**推荐挑选优先级（单事务 `SELECT ... FOR UPDATE SKIP LOCKED`）**：

1. 既有 `reused` 逻辑不变（同一 `runId + workerId` 已有活跃任务则原样返回）；
2. **到期延后的本机常规任务**：`schedulePhase = 'regular'` 且 `deferReason IS NOT NULL` 且 `notBeforeAt <= now()` 且 `(preferredHostId = hostId OR preferredHostId IS NULL)` 且 `(preferredProvider = provider OR preferredProvider IS NULL)`，按 `notBeforeAt ASC, queueOrder ASC`；
3. **普通新常规任务**：`schedulePhase = 'regular'` 且 `deferReason IS NULL` 且 `(notBeforeAt IS NULL OR notBeforeAt <= now())`，按 `queueOrder ASC`；
4. **常规任务未耗尽但全部处于 `notBeforeAt > now()` 等待期**：返回 `reason: "queue_waiting"` 并附 `nextAvailableAt: "<ISO timestamp>"`，Worker 可休眠至该时间点（上限如 30s）后再 `claim`，不再误判成 `queue_empty` 提前退出；
5. **批尾收尾任务（仅当 `claimPhase` 为 `"closing"`，或 `"auto"` 且本 Run 已无任何 `regular` 排队/运行中任务）**：`schedulePhase = 'closing'` 且 `(preferredHostId = hostId OR preferredHostId IS NULL)`，按 `queueOrder ASC`。

### 3.5 Worker 侧配套：同机桌面视觉互斥锁

当进入 `closing` 阶段（含 Grok Bot box 桌面 `computerUse` 或本地人工接管）：

- Worker 在拉起前台页面或请求用户交接前，申请本机跨进程排他锁 `~/.shipmore/visual-closing.lock`（兼容 Windows `msvcrt` 与 POSIX `fcntl`，复用 `worker_identity.py` 的锁模式）；
- 同一宿主机同一时刻只允许 **1 个** `closing` 任务占用前台桌面；其余并发 slot 在拿到常规任务时继续后台执行，或等待锁释放；
- 用户完成验证归还控制后，必须回到原会话/原标签页核验**站方真实状态**，再 `complete` 并释放锁。

---

## 4. 能力三：合并落地的既有 P0/P1 服务端边界

为避免短期内多次迁移 `run_item` 表和 Queue API，建议与能力二同期落地 [production-hardening.md](references/production-hardening.md) 中已识别的两项服务端能力：

### 4.1 同机亲和（Host Affinity）与降级策略

- `claim` 与 `heartbeat` 持久化记录 `claimedHostId`（来自请求 `hostId`）与 `claimedProvider`；
- `recover` 回收过期租约时，将 `preferredHostId = claimedHostId`、`preferredProvider = claimedProvider` 保留一个**亲和宽限期**（如 `affinityUntil = now() + 10 minutes`）；
- 宽限期内优先由原宿主机重新领取（复用本机 browser restore state 与 final-action journal）；超过宽限期仍未被原机领走时，才允许其他主机领取，并在 `claim` 响应中标明 `crossHostTakeover: true`（提示接管 Worker 若疑似已执行最终动作，直接只读核验或记 `submission_outcome_unknown`，绝不盲目重投）。

### 4.2 跨主机 Final-Action Fencing（`prepare_final_action`）

在 `POST /api/backlinks/agent/queue` 新增 `operation: "prepare_final_action"`，彻底封死“Host A 点击 Submit 后磁盘永久损坏 → Host B recover 后重复点击”的理论窗口：

```json
{
  "operation": "prepare_final_action",
  "runItemId": "<leased-run-item-id>",
  "workerId": "<same-worker-id>",
  "actionType": "submit",
  "idempotencyKey": "<client-generated-or-journal-key>"
}
```

服务端原子表 `run_item_final_action`（唯一约束 `(runItemId, actionType)`，或允许在收到明确 `client_validation_blocked` 释放事件后递增 `attemptSeq`）：

- **首次调用**：校验租约有效，插入记录并返回 `{ success: true, allowed: true, finalActionId, fenceToken, completionEventId }`；
- **重复调用**（同机重启或跨机 recover 后再次尝试）：返回 `409 { success: false, allowed: false, reason: "final_action_already_prepared", finalActionId, state, completionEventId }`，服务端直接拒绝二次放行；
- **纯前端拦截释放（对齐二期客户端逻辑）**：仅当客户端传回经校验的零业务请求前端拦截证据（`matchedRequests === 0 && !urlChanged && !observerFailed` 且 `interactionAttempts < 4`）调用 `operation: "release_client_blocked_final_action"` 时，服务端才允许下一次 `prepare_final_action`（保持同一个 `completionEventId`）。

---

## 5. 兼容性、分阶段落地与回滚

### 5.1 推荐三步灰度

| 阶段 | 后端改动 | Worker 侧改动 | 独立上线？ |
| --- | --- | --- | --- |
| **Phase 3A（经验沉淀）** | `directory_experience` 表 + `claim` 下发 `directoryExperiences` + `POST /api/directories/{id}/experiences` | 新增 `site_experience_client`（读 `claim` 经验 + 实测写回，失败不阻断） | 是 |
| **Phase 3B（邮件异步延后 + 亲和）** | `run_item` 调度字段 + `operation: "defer"` + `claim` 支持 `hostId`/`provider`/`queue_waiting` | 邮件验证 1 轮未到即调用 `defer(+60s)`，不再原地睡 2 分钟；`shipmore_worker.py` 支持 `queue_waiting` 退避 | 是 |
| **Phase 3C（批尾收尾 + Fencing）** | `claimPhase=closing` 调度 + `prepare_final_action` 原子表 | 遇到验证墙填完可填项调 `defer(closing)`；引入 `visual-closing.lock`；`final_action_guard.py` 接入服务端 fence token | 是 |

### 5.2 向后兼容与回滚

- **老 Worker 兼容**：所有新增请求字段（`hostId`、`provider`、`claimPhase`）与响应字段（`directoryExperiences`、`crossHostTakeover`、`nextAvailableAt`）均为可选；老 Worker 不传新字段时，服务端退化为现有 FIFO `claim`。
- **灰度开关（Feature Flags）**：
  - `ENABLE_DIRECTORY_EXPERIENCES`：关闭后 `claim` 不下发、写入端点返回 `200 { skipped: true }`；
  - `ENABLE_QUEUE_DEFER`：关闭后 `defer` 返回 `501` 或由 Worker 降级回现有同步轮询 / `blocked_manual_verification`；
  - `ENABLE_SERVER_FINAL_ACTION_FENCE`：关闭后 Worker 仍由二期本机 `FinalActionJournal` 保底。
- **回滚安全**：关闭调度开关时，可将处于 `notBeforeAt > now()` 或 `schedulePhase = 'closing'` 的未完成任务一次性重置回普通 `regular` 立即执行，不丢失任何 `submissionStatus` 历史。

---

## 6. 验收标准与测试清单

### 6.1 后端验收用例

1. **目录经验隐私拦截**：包含邮箱、URL、`token=`、手机号或超长 32 位串的 `note` 写入全部返回 `400`，绝不落库。
2. **目录经验去重与截断**：重复写入同 `(directoryId, kind, note)` 返回 `deduplicated: true`；超过 10 条时 `claim` 只返回最新 10 条。
3. **`notBeforeAt` 调度门禁**：延后任务在 `now < notBeforeAt` 时绝不被任何 `claim` 领走；队列仅剩未到期任务时返回 `reason: "queue_waiting"` 和准确 `nextAvailableAt`。
4. **同机亲和优先**：到期延后任务优先被原 `preferredHostId + preferredProvider` 领走；超过宽限期被异机领走时返回 `crossHostTakeover: true`。
5. **`deferCount` 上限熔断**：同一 Run Item 延后达到上限后再次 `defer` 返回 `409 defer_limit_exceeded`，防止队列死循环。
6. **批尾收尾顺序**：`claimPhase = "auto"` 时，只要存在任意 `regular` 待执行或运行中任务，不得吐出 `closing` 任务；所有 `regular` 结束后才按 `queueOrder` 吐出 `closing`。
7. **跨主机 Final-Action Fencing**：Host A `prepare_final_action` 成功后，Host B recover 并再次调用 `prepare_final_action` 被服务端 `409` 拒绝并返回同一 `completionEventId`。

### 6.2 Worker 侧联调验收用例

1. `claim` 返回 `directoryExperiences` 时，Worker 优先参考但页面漂移时以实时页面为准；写入经验失败（401/500/超时）不影响 `complete`。
2. 触发验证邮件后首轮未到，Worker 调用 `defer(awaiting_email, +60s)` 立即释放槽位去处理下一站，到点后同机续跑完成提交。
3. 遇到 CAPTCHA 时，Worker 填完可填字段后调用 `defer(manual_verification, phase=closing)`，常规站全跑完后在 `visual-closing.lock` 保护下逐站交接并回原页核验完成。
4. `crossHostTakeover: true` 且存在已准备 final action 时，Worker 仅执行只读核验，绝不重复点击 Submit。
