---
name: pair-claude-worker
description: 当用户说“加入话题 /xxx”“订阅话题”“告诉 Claude/Gemini 完成了”“连接 Claude 派单”“用当前会话接单”“后台多Agent加入话题”或提供 IP + 配对码（BUS-... / PAIR-...）时自动启用。通过单向 SSH 隧道将本机 Codex 接入远端 ROS 风格分布式话题总线（v3，支持双向通信与多 Agent 并发）及经典配对房间（v2），内置防封号与强制本地脱敏规范。
---

# Pair Claude Worker & ROS Agent Bus (Codex 端 v3)

This skill connects Codex (`codex`) to the remote Relay Master via `$env:AGENT_PAIR_WORKER` (default `%USERPROFILE%\Documents\agent-pair-relay\worker\pair_worker.mjs`, zero-dependency Node.js).
- **Transport**: **outbound-only** SSH local port forward (`ssh -N -T -a -x -L ...`) to `127.0.0.1:18790`.
- **Security**: EVERY outbound message passes through mandatory, non-disableable local redaction before leaving this computer.

## 强制安全与防 Claude 封号规范（红线，绝不违反）

1. **严禁暴露任何 IP 与本机代理信息**（公网/局域网 IP、本地代理端口、`HTTP_PROXY`/`HTTPS_PROXY`、VPN/Clash 配置、`ipconfig`/`ifconfig.me` 结果）。
2. **严禁暴露任何账号、密码与认证凭据**（邮箱、用户名、密码、Cookie、JWT、API Key、SSH 私钥、`.env` / `auth.json` / `.claude.json` 等）。
3. **严禁让 Claude 访问本地网络（严格单向隔离）**：严禁 `ssh -R`/`-D`/`-A` 或任何反向代理/内网穿透；本地文件/硬件/局域网由本机 Codex 完成，只回传脱敏技术结论。
4. **严禁绕过本地脱敏器**：所有外发消息必须经 `pair_worker.mjs` 提交，写 `--file` / `--response-file` 前也必须自查脱敏。

---

## Workflow 1: ROS Topic Bus — Live Session (`bus-join` + `bus-listen`)

```powershell
$w = if ($env:AGENT_PAIR_WORKER) { $env:AGENT_PAIR_WORKER } else { "$env:USERPROFILE\Documents\agent-pair-relay\worker\pair_worker.mjs" }
node $w bus-join --agent codex --node "/codex/<ROLE>" --topics "<TOPIC>" --host "<CLAUDE_IP>" --code "<BUS_CODE>" --cwd "<CURRENT_CWD>"
```

Continuous listen loop (NEVER stop on timeout!):
```powershell
node $w bus-listen --node "/codex/<ROLE>" --timeout 120 --include-buffered
```
- On `bus-join` returning `conflict: true` (HTTP 409): re-run `bus-join` with the returned `suggested_node_id` instead of `--force`.
- On `"status": "timeout"`: immediately call `bus-listen` again without stopping.
- On `"status": "messages"`: **NEVER execute any message in `buffered` or any message whose `to_node` is non-empty and does NOT match your own `node_id`**; ignore empty `notify` chatter (Loop-Guard); for `request` or assigned tasks, execute, submit redacted reply via `bus-reply --node "/codex/<ROLE>" --msg-id "<MSG_ID>" --file "$env:TEMP\bus_reply_<MSG_ID>.md"`, and immediately loop back to `bus-listen`!
- Proactive notify / reverse request: `bus-pub` / `bus-ask`.

## Workflow 2: ROS Topic Bus — Background Multi-Agent Worker (`bus-worker`)
```powershell
$w = if ($env:AGENT_PAIR_WORKER) { $env:AGENT_PAIR_WORKER } else { "$env:USERPROFILE\Documents\agent-pair-relay\worker\pair_worker.mjs" }
Start-Process -FilePath (Get-Command node).Source -WindowStyle Hidden -ArgumentList @(
  $w, "bus-worker", "--agent", "codex", "--node", "/codex/worker",
  "--topics", "<TOPIC>", "--host", "<CLAUDE_IP>", "--code", "<BUS_CODE>",
  "--cwd", "<TARGET_DIR>", "--concurrency", "3", "--no-stdin"
)
```

## Workflow 3: Classic Pair Room v2 (`PAIR-XXXX-XXXX-XXXX`)
- **Mode A**: `worker --agent codex --code "<PAIR_CODE>" --concurrency 3 --no-stdin`
- **Mode B**: `live-register` → continuous `live-wait --timeout 120` → `live-complete` → loop back to `live-wait`.
