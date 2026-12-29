# default（AI Agent 自带浏览器）运行规范

本文件定义 `BACKLINK_BROWSER_PROVIDER=default` 的执行路径，表示直接使用当前 AI Agent 运行时自带的浏览器（例如 T3 Code 内置 `preview_*` 浏览器、或其他宿主 Agent 内置浏览器工具）执行目录页面交互。业务判断仍由 Codex 和 Shipmore 状态机完成。

## 1. 适用范围

- `default` 表示复用当前 AI Agent 自身内置的浏览器能力，无需额外安装或切换 `ego-browser` / `agent-browser`。
- 同一个 Run Item 在第一次浏览器动作前锁定为 `default` 后，直到 Complete 都不得中途切换到 `ego-browser` 或 `agent-browser`。
- `default` provider 不读取 `BACKLINK_AGENT_BROWSER_AUTH_STATE` auth seed，直接使用当前 Agent 内置浏览器自身的已授权会话或持久化 profile。

```text
BACKLINK_BROWSER_PROVIDER=default
```

## 2. Provider 锁定

领取任务时可直接通过 `--lock-provider` 合并锁定（省去一次独立 CLI 调用）：

```bash
python3 scripts/shipmore_queue_client.py claim --run-id <runId> --compact --lock-provider
```

或单独执行：

```bash
python3 scripts/browser_action_guard.py select --run-item-id <runItemId> --provider default
```

## 3. 标签页与配额约束

1. 打开新目录页前先调用 `preview_status` 检查当前标签页列表；若已有前一个已完成/已关闭任务遗留的空闲标签页，优先复用该标签页直接 `preview_navigate`，避免无谓 `preview_open` 和重复冷启动；
2. 同一 Run 从第 2 条任务起（已读取过产品信息后），优先使用 `python3 scripts/shipmore_queue_client.py claim --run-id <runId> --compact` 省略重复的 `productMarkdown` 大文本，降低上下文膨胀；
3. 单 Run Item 活动页默认上限为 **10**（`SHIPMORE_MAX_ACTIVE_TABS=10`），登录弹窗、Gmail 辅助页、查重页等均计入配额；用完后及时关闭辅助页，可用 `python3 scripts/browser_action_guard.py tab-budget --tabs-json '<json>'` 检查配额与可安全回收的辅助页；
4. 页面导航、弹窗、OAuth 返回或验证完成后，必须重新读取最新实时页面 snapshot/状态，不复用旧定位器。

## 4. Lease mutation gate

每一次可变浏览器操作之前，必须执行：

```bash
python3 scripts/browser_action_guard.py mutation-check --run-item-id <runItemId>
```

包括但不限于：导航后填表、选择、勾选、上传、登录/OAuth 确认、触发验证邮件、保存草稿以及最终动作。guard 失败时立即停止。

## 5. 最终动作与留证

Submit、Publish、Claim、Gmail Send 仍严格只能执行一次：

1. 点击前采集当前 URL、可见文本基线及网络状态，并执行：
   ```bash
   python3 scripts/browser_action_guard.py final-begin --run-item-id <runItemId> --action-type submit
   ```
   （配置 API 凭据时默认同步向服务端申请跨主机 `prepare_final_action` 原子 fence，并返回稳定 `completionEventId`。）
2. 通过 Agent 自带浏览器执行**一次**最终点击；
3. 若页面已明确给出成功/审核中回执（无需前端校验重试），可直接使用合并命令一步完成 `dispatched → resolve → complete`（自动复用 journal 的 `completionEventId`）：
   ```bash
   python3 scripts/shipmore_queue_client.py complete \
     --run-item-id <runItemId> \
     --resolve-final-action submit --final-outcome confirmed \
     --status completed --submission-status <published|awaiting_approval|...> ...
   ```
   若疑似被纯前端校验拦截需要评估并释放 fence，使用 `browser_action_guard.py final-finish`（或分步执行 `final-dispatched` → `final-evaluate` → `final-resolve`）。

## 6. 认证、隐私与安全边界

- 认证业务顺序完全遵循 [account-authentication.md](account-authentication.md)。
- 遇到登录或人工验证（CAPTCHA / Turnstile）且内置浏览器支持实时共享画面时，可交由用户在界面直接完成，随后回到原标签页核验站方真实状态再继续。
- 严禁绕过 CAPTCHA、Turnstile 或访问控制；严禁把邮箱、密码、OTP、magic link、Cookie 或 token URL 写入日志、截图或 Shipmore evidence。

## 7. 2–3 并发执行规范（T3 Code / 多 Subagent 模式）

当需要加速单次 Run（建议 2–3 并发，勿超过 3 以避免内置浏览器争抢）时，遵循以下硬约束：

1. **独立 Worker 身份**：主会话为每个并发子代理分配全局唯一的 `BACKLINK_WORKER_ID`（例如 `<prefix>-01`、`<prefix>-02`、`<prefix>-03`），共享同一个 `runId`，不得共用 `workerId`；
2. **独占标签页隔离**：每个子代理启动时调用 `preview_open(reuseExistingTab=false)` 创建自己的专属主 `tabId`，并仅对自己打开的 `tabId`（及其衍生的 OAuth/弹窗页）执行 `preview_navigate` / `preview_click` / `preview_close`，**严禁切换或关闭其他并发 worker 的标签页**；
3. **两阶段调度（Regular 并行 + Closing 集中收尾）**：
   - 并发子代理使用 `shipmore_queue_client.py claim --run-id <runId> --claim-phase regular --compact`（第 1 条除外）只领取常规站；
   - 遇到需等待邮件验证的站，调用 `defer --reason awaiting_email --phase regular --not-before-at <+3m>` 立即释放去跑下一站；
   - 遇到 TOTP / CAPTCHA / 人工验证的站，调用 `defer --reason manual_verification --phase closing` 推入收尾阶段，不阻塞并行队列；
   - 当所有并发子代理都收到 `queue_empty` 或 `queue_waiting` 退出后，由**主会话单线程**调用 `claim --claim-phase closing` 逐一与用户协作完成剩余人工验证项。
4. **共享登录态注意**：`default` 浏览器多个标签页共享同一浏览器 profile/Cookie，OAuth 弹窗若短暂抢占焦点，子代理必须始终显式携带自己的 `tabId` 执行后续操作，并在操作前重新 `preview_snapshot`。
