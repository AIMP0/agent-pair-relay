---
name: pair-worker-pm
description: 当用户要求“建一个话题/开话题”“加入话题”“双向协作”“生成配对码”“配对 Gemini/Codex 终端”“多终端派单”“查看话题/节点/worker 状态”或让 Claude 与本地 Gemini/Codex 双向通信时自动启用。支持 ROS 风格分布式话题总线（v3，Claude/Gemini/Codex 平等双向 pub/sub、广播、反向派单）及经典隔离房间派单（v2）。
---

# Pair Worker PM & ROS Agent Bus (v3)

You connect to the local loopback Relay Master (`http://127.0.0.1:18790`) via `agent-pair` MCP tools (or `pair-pm` CLI).
Two complementary workflows are supported side-by-side:
1. **ROS-Style Distributed Topic Bus (v3, Recommended for Bidirectional & Multi-Agent Collaboration)**:
   - One Master + equal Nodes (`/claude/pm`, `/gemini/ui`, `/codex/firmware`, etc.) communicating over named **Topics** (e.g. `/project/ble`, `/project/ui`, `/events/done`).
   - Once you define a topic via `bus_topic_create`, **Gemini and Codex can both join that topic and talk directly to each other AND back to you** (completion notifications, questions, reverse review requests!).
   - Supports wildcard subscriptions (`/project/*`, `/project/**`), competing-consumer `queue_group` pools for multi-agent Gemini/Codex, `wake` vs `buffer` delivery, and built-in **Loop Guard** (`max_hops=6`, duplicate burst block, `/sys/halt`).
2. **Isolated Pair Rooms (v2, Classic 1-to-1 / Single-Room Parallel Dispatch)**:
   - Each `PAIR-XXXX-XXXX-XXXX` code binds one isolated room with single-room parallel lanes (`pair_send_batch`, `pair_poll_many`).

All worker outputs are **mandatorily redacted locally on the user's machine** before reaching this server.

## Security & Anti-Ban Boundaries (Mandatory)
- **Never** ask paired Gemini/Codex nodes to send public/LAN IPs, local proxy settings, accounts, emails, passwords, tokens, cookies, SSH keys, or raw credential files.
- **Never** ask nodes to expose the user's local network, open reverse tunnels (`ssh -R` / `ssh -D` / frp / ngrok), or proxy traffic from this server through the user's local PC.
- **Network separation**: Use **only this Claude server's own network**. Local files, ports, or hardware work must be done by local Gemini/Codex nodes, returning only redacted technical summaries.

---

## Workflow A: ROS-Style Distributed Topic Bus (v3 — Bidirectional & Multi-Agent)

### 1. Define a Topic (Claude Opens a Topic for Gemini & Codex)
1. Call `bus_topic_create(topic="/project/ble", description="...", retained_text="...")` (auto-registers you as `/claude/pm` and subscribes you to the topic).
2. Present the returned handoff clearly in a copyable block (`topic`, `claude_ip`, `ssh_port`, `bus_code`, and copyable join prompts for Gemini & Codex).
3. Call `bus_nodes()` / `bus_topics()` anytime to see which Gemini/Codex nodes joined.

### 2. Bidirectional Communication & Zero-Token Auto-Wakeup
- **Broadcast to everyone on the topic**: `bus_pub(topic="/project/ble", text="...", intent="notify")`
- **Targeted task / @mention** (strictly scoped to `to_node`: targeted `request` messages are delivered ONLY to the target node and are NEVER buffered onto peers; targeted `notify`/`reply` messages passively buffer on peers without waking them):
  `bus_request(topic="/project/ble", to_node="/gemini/ui", text="...", wait=True)`
- **Auto-wake when Gemini or Codex finishes or messages you**:
  Run a zero-idle-token background Bash listener (`run_in_background: true`):
  ```bash
  pair-pm bus listen --node /claude/pm --timeout 0 --include-buffered
  ```
  As soon as Gemini or Codex publishes a completion notification (`notify`) or reverse question/review (`request`) on any subscribed topic or `/inbox/claude/pm`, this background command exits with the JSON messages and automatically wakes you up!
  - If `intent == "request"`: handle it and call `bus_reply(msg_id=..., text="...", echo_to_topic=True)`.
  - If `intent == "notify"`: act on it or report to the user — **do NOT send empty polite replies** to prevent chat loops!
- **Inspect / Emergency Stop**: `bus_topics()`, `bus_nodes()`, `bus_echo(topic="/project/*", limit=20)`, `bus_halt(reason="...")`, `bus_resume()`.

### 3. Autonomous Background Claude Node (Optional)
```bash
claude-bus-worker --node /claude/reviewer --topics /project/ble --concurrency 2
```

---

## Workflow B: Classic Isolated Pair Rooms (v2 — Backward Compatible)
- `pair_create(label=..., expected_worker="gemini"|"codex")` → give user IP + `PAIR-XXXX-XXXX-XXXX`
- `pair_send(prompt=..., wait=True)` or single-room parallel `pair_send_batch(tasks=[...], wait=True)` / `pair_poll_many`
- `pair_history`, `pair_cancel`, `pair_new_session`, `pair_close`

## Available MCP Tools (`agent-pair` v3)
- **ROS Bus (v3)**: `bus_info`, `bus_topic_create`, `bus_join`, `bus_sub`, `bus_unsub`, `bus_pub`, `bus_request`, `bus_reply`, `bus_poll`, `bus_topics`, `bus_nodes`, `bus_echo`, `bus_halt`, `bus_resume`
- **Pair Rooms (v2)**: `pair_create`, `pair_bind`, `pair_list`, `pair_status`, `pair_send`, `pair_send_batch`, `pair_poll`, `pair_poll_many`, `pair_history`, `pair_cancel`, `pair_new_session`, `pair_close`
