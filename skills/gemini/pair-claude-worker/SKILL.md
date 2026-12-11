---
name: pair-claude-worker
description: 当用户说“加入话题 /xxx”“订阅话题”“告诉 Claude 完成了”“让 Claude/Codex 评审”“连接 Claude 派单”“用当前会话接单”“后台多Agent加入话题”或提供 IP + 配对码（BUS-... / PAIR-...）时自动启用。通过单向 SSH 隧道将本机 Gemini (Antigravity) 接入远端 ROS 风格分布式话题总线（v3，支持双向通信与多 Agent 并发）及经典配对房间（v2），内置防封号与强制本地脱敏规范。
---

# Pair Claude Worker & ROS Agent Bus (Gemini 端 v3)

This skill connects Gemini (`agy`) to the remote Relay Master via `$env:AGENT_PAIR_WORKER` (default `%USERPROFILE%\Documents\agent-pair-relay\worker\pair_worker.mjs`, zero-dependency Node.js).
- **Transport**: **outbound-only** SSH local port forward (`ssh -N -T -a -x -L ...`) to `127.0.0.1:18790` (zero public ports, zero reverse tunnels).
- **Security**: EVERY outbound message passes through mandatory, non-disableable local redaction before leaving this computer.
- **Multi-Agent Parallelism**: Gemini supports BOTH multi-lane background workers (`bus-worker` / `worker`, default `--concurrency 3`) AND live-session internal subagent fan-out (`invoke_subagent` with `Workspace: "share"` / `run_workflow`).

## 强制安全与防 Claude 封号规范（红线，绝不违反）

1. **严禁暴露任何 IP 与本机代理信息**（公网/局域网 IP、本地代理端口、`HTTP_PROXY`/`HTTPS_PROXY`、VPN/Clash 配置、`ipconfig`/`ifconfig.me` 结果）。
2. **严禁暴露任何账号、密码与认证凭据**（邮箱、用户名、密码、Cookie、JWT、API Key、SSH 私钥、`.env` / `auth.json` / `.claude.json` 等）。
3. **严禁让 Claude 访问本地网络（严格单向隔离）**：严禁 `ssh -R`/`-D`/`-A` 或任何反向代理/内网穿透；本地文件/局域网/硬件由本机 Gemini 完成，只回传脱敏技术结论。
4. **严禁绕过本地脱敏器**：所有外发消息必须经 `pair_worker.mjs` 提交，写 `--file` / `--response-file` 前也必须自查脱敏。

---

## Workflow 1: ROS Topic Bus — Live Session (`bus-join` + `bus-listen`)

### Step 1: Join Topic(s)
```powershell
$w = if ($env:AGENT_PAIR_WORKER) { $env:AGENT_PAIR_WORKER } else { "$env:USERPROFILE\Documents\agent-pair-relay\worker\pair_worker.mjs" }
node $w bus-join `
  --agent gemini `
  --node "/gemini/<ROLE_OR_NAME>" `
  --topics "<TOPIC_1>,<TOPIC_2>" `
  --host "<CLAUDE_IP>" `
  --code "<BUS_CODE>" `
  --cwd "<CURRENT_CWD>"
```
(After first connect, `--code` and `--host` are remembered locally.)

### Step 2: Reactive Background Listen (Zero Idle Tokens)
Launch `bus-listen --timeout 0` asynchronously (`WaitMsBeforeAsync: 500`) — do NOT poll in a loop; end your turn so the system wakes you automatically when Claude or Codex publishes:
```powershell
node $w bus-listen --node "/gemini/<ROLE_OR_NAME>" --timeout 0 --include-buffered
```

### Step 3: Handle Incoming Messages (with Multi-Agent Subagents!)
- **Node Name Conflict Rule**: If `bus-join` returns `conflict: true` (HTTP 409), re-run `bus-join` using the returned `suggested_node_id` (e.g. `/gemini/ui-2`) instead of `--force`.
- **Strict Ownership & Loop-Guard Rules (NEVER violate)**:
  - **NEVER execute any message inside `buffered`** (passive peer context only).
  - **NEVER execute any message whose `to_node` is non-empty and does NOT match your own `node_id`**.
  - Do NOT send empty polite replies ("收到/好的") to pure `notify` broadcasts.
- For `intent == "request"` or assigned work:
  - Break large/independent subtasks across parallel **`invoke_subagent`** workers (use `Workspace: "share"` for concurrent file edits!) or `run_workflow`.
  - Write your concise redacted summary to `$env:TEMP\bus_reply_<MSG_ID>.md` and reply via `bus-reply`:
    ```powershell
    node $w bus-reply --node "/gemini/<ROLE_OR_NAME>" --msg-id "<MSG_ID>" --file "$env:TEMP\bus_reply_<MSG_ID>.md"
    ```
- Immediately return to Step 2 (`bus-listen --timeout 0`)!

### Proactive Notify / Reverse Request
- **汇报完成 / 广播 (`bus-pub`)**: `node $w bus-pub --node "/gemini/<ROLE>" --topic "<TOPIC>" --intent notify --file "$env:TEMP\bus_msg.md"` (optional `--to "/claude/pm"`).
- **反向请示并等回复 (`bus-ask`)**: `node $w bus-ask --node "/gemini/<ROLE>" --topic "<TOPIC>" --to "/claude/pm" --timeout 180 --file "$env:TEMP\bus_ask.md"`.
- **拓扑看板**: `node $w bus-ui --open` (opens `http://127.0.0.1:18799`).

---

## Workflow 2: ROS Topic Bus — Background Multi-Agent Worker (`bus-worker`)
Run as background daemon (`IsDaemon: true`, `WaitMsBeforeAsync: 5000`):
```powershell
node $w bus-worker --agent gemini --node "/gemini/pool-1" --topics "<TOPIC>" --queue-group "gemini-pool" --host "<CLAUDE_IP>" --code "<BUS_CODE>" --cwd "<TARGET_DIR>" --concurrency 3 --no-stdin
```

---

## Workflow 3: Classic Pair Room v2 (`PAIR-XXXX-XXXX-XXXX`)
- **Mode A**: `node $w worker --agent gemini --host "<CLAUDE_IP>" --code "<PAIR_CODE>" --cwd "<TARGET_DIR>" --concurrency 3 --no-stdin`
- **Mode B**: `live-register` → `live-wait --timeout 0` → `live-complete` → immediately loop back to `live-wait --timeout 0`.
