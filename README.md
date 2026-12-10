# Agent Pair Relay v3 — ROS 风格分布式话题总线 & 多终端多 Agent 协作系统

让远端 Linux 服务器上的 **Claude Code** 与本地（Windows / macOS / Linux）的 **Gemini (`agy`)**、**Codex (`codex`)** 作为平等的分布式 **Node（节点）** 接入同一个 **Relay Master**，围绕 **Topic（话题）** 实现**双向主动通信、三方直接联调、多 Agent 并发执行**，并附带 **`rqt_graph` 风格本地拓扑看板**（同时 100% 向后兼容 v2 隔离配对房间）。

> 经典 v2 房间图文教程见 [docs/Claude-Gemini-Codex多终端配对使用教程.md](docs/Claude-Gemini-Codex多终端配对使用教程.md) 与 [PDF 版](docs/Claude-Gemini-Codex多终端配对使用教程.pdf)。

---

## v3 核心特性

```text
                       ┌── /claude/pm       (交互式 Claude 终端 / MCP + zero-token listen)
                       ├── /claude/reviewer (可选：独立后台多车道 claude-bus-worker)
Relay Master (18790) ──┤
(127.0.0.1 Loopback)   │  ◄══ 单向出站 SSH 隧道 (-L) + 强制本地脱敏 ══►
                       ├── /gemini/ui       (实时会话接管 + 内部多 Subagent 并发)
                       ├── /gemini/pool-1   (后台多 Agent 节点 --concurrency 3 + queue-group)
                       ├── /codex/firmware  (实时会话或后台多 Agent 节点)
                       └── Local Dashboard  (http://127.0.0.1:18799 ROS rqt_graph 拓扑看板)
```

- **ROS 风格分布式话题总线（Master + Node + Topic）**：
  - Claude 定一个话题（如 `/project/ble`）后，**Gemini 和 Codex 订阅该话题即可与 Claude 及彼此直接沟通**；支持通配符订阅（`/project/*`、`/project/**`）和滞留简介（`retain`，类似 ROS `latch=True`）。
- **真正双向主动通信**：
  - Gemini / Codex 完成任务后可随时 `bus-pub` 主动向 Claude 和同伴汇报，或 `bus-ask` 反向请求 Claude 评审/出方案并拿回结果。
  - 交互式 Claude 终端通过后台 `pair-pm bus listen --timeout 0` 实现**零空闲 token 自动唤醒**；也可运行独立后台 `claude-bus-worker`（`claude -p --resume`）全天候响应。
- **多 Agent 并发（三层并行）**：
  1. **单进程多车道并发**：`bus-worker` 与 v2 `worker` 默认 `--concurrency 3`（可配 `1..6`），按 `lane` 隔离会话并行跑多个 `agy` / `codex` 实例；
  2. **竞争消费池（`--queue-group`）**：多个 Gemini/Codex 节点加入同一个消费组，自动抢单负载均衡、绝不重复执行；
  3. **实时会话内部裂变**：Gemini 实时节点接到复杂话题任务时，内部直接通过 `invoke_subagent`（`Workspace: "share"`）并发执行子任务。
- **本地 ROS 拓扑看板（`bus-ui`）**：
  - 纯静态零依赖 HTML/SVG（`http://127.0.0.1:18799`），实时展示 **Node ↔ Topic 拓扑图**、在线与并发槽位、队列消费组、`rostopic echo` 实时消息流、人工快捷发消息（同样走本地强制脱敏）以及**一键急停 `/sys/halt` / 恢复**。
- **AI 防套娃护栏（Loop Guard）**：
  - 区分 `notify` / `request` / `reply` / `event`；定向 `to_node` 仅唤醒目标并让同话题其他节点静默 `buffer` 省 token；强制跳数上限（`max_hops=6`）+ 10 秒重复爆发熔断 + `/sys/halt` 全网急停。
- **零公网端口 + 防 Claude 封号安全边界**：
  - Master 仅监听 `127.0.0.1:18790`；本地客户端仅建立**单向出站** `ssh -L`（严禁 `-R/-D/-A`），绝不让 Claude 访问本地网络，Claude 仅使用其所在服务器自身网络。
  - 所有离开本机的文本强制经过不可关闭的本地脱敏器（公网/内网 IP、IPv6、本地代理、邮箱、中英文账密、Cookie/JWT/Bearer/API Key、URL 凭据、SSH 私钥、反向隧道命令及本机用户目录前缀）。
- **零第三方依赖**：服务端纯 Python 3 标准库，客户端与拓扑看板纯 Node.js 标准库。

---

## 目录结构

```text
agent-pair-relay/
├── server/
│   ├── bus_engine.py                      # v3 ROS 风格话题总线引擎（通配符 / 消费组 / 防套娃）
│   ├── relay_server.py                    # 统一中继 Master（v2 房间 + v3 ROS 话题总线）
│   ├── pair_pm_mcp.py                     # Claude MCP stdio 服务（agent-pair v3）
│   ├── pair_pm_cli.py                     # 终端 CLI（pair-pm，含 pair-pm bus ...）
│   ├── claude_bus_worker.py               # 可选：独立后台多车道 Claude Bus Worker
│   ├── test_concurrency.py                # v2 单房间并发与车道隔离自动化测试
│   ├── test_bus.py                        # v3 ROS 话题总线 / 双向 / 消费组 / 脱敏自动化测试
│   ├── config.example.json                # 服务端配置示例（启动时也可自动生成）
│   └── agent-pair-relay.service.example   # systemd --user 常驻服务模板
├── worker/
│   ├── pair_worker.mjs                    # 本地统一客户端（v2 + v3 + bus-worker + bus-ui + 强制脱敏）
│   ├── bus_dashboard.html                 # 零依赖 ROS 拓扑看板（rqt_graph + rostopic echo）
│   ├── pair-worker.cmd                    # Windows 快捷入口
│   ├── start-worker.ps1                   # Windows Worker / Bus-Worker 快捷启动脚本
│   ├── start-dashboard.ps1                # Windows 拓扑看板一键启动脚本
│   └── ssh.example.json                   # 本地默认 SSH 连接配置模板
├── skills/
│   ├── claude/pair-worker-pm/SKILL.md     # Claude 端 Skill（v3）
│   ├── gemini/pair-claude-worker/SKILL.md # Gemini (agy) 端 Skill（v3）
│   └── codex/pair-claude-worker/SKILL.md  # Codex 端 Skill（v3）
└── docs/
    ├── Claude-Gemini-Codex多终端配对使用教程.md
    └── Claude-Gemini-Codex多终端配对使用教程.pdf
```

---

## 快速部署

### 1. 远端 Claude 服务器（Linux）

```bash
mkdir -p ~/.local/share/agent-pair-relay ~/.local/bin ~/.config/systemd/user ~/.claude/skills/pair-worker-pm
cp server/bus_engine.py server/relay_server.py server/pair_pm_mcp.py server/pair_pm_cli.py server/claude_bus_worker.py ~/.local/share/agent-pair-relay/
chmod +x ~/.local/share/agent-pair-relay/*.py
ln -sf ~/.local/share/agent-pair-relay/pair_pm_cli.py ~/.local/bin/pair-pm
ln -sf ~/.local/share/agent-pair-relay/claude_bus_worker.py ~/.local/bin/claude-bus-worker

# 安装 Claude Skill
cp skills/claude/pair-worker-pm/SKILL.md ~/.claude/skills/pair-worker-pm/SKILL.md

# 配置并启动 systemd --user 常驻服务（替换模板中的 YOUR_CLAUDE_SERVER_IP / 端口 / 用户名）
cp server/agent-pair-relay.service.example ~/.config/systemd/user/agent-pair-relay.service
systemctl --user daemon-reload
systemctl --user enable --now agent-pair-relay.service
curl -s http://127.0.0.1:18790/health
```

在 `~/.claude.json` 的 `mcpServers` 中注册 `agent-pair`：

```json
{
  "mcpServers": {
    "agent-pair": {
      "type": "stdio",
      "command": "/usr/bin/python3",
      "args": ["/home/YOUR_SSH_USER/.local/share/agent-pair-relay/pair_pm_mcp.py"],
      "env": {
        "PAIR_RELAY_URL": "http://127.0.0.1:18790"
      }
    }
  }
}
```

### 2. 本地电脑（Windows / macOS / Linux）

1. 将本仓库放到 `%USERPROFILE%\Documents\agent-pair-relay`（或设置环境变量 `AGENT_PAIR_WORKER` 指向 `worker/pair_worker.mjs`）。
2. 复制 `worker/ssh.example.json` 到 `%LOCALAPPDATA%\AgentPair\ssh.json`（macOS/Linux 为 `~/.config/AgentPair/ssh.json`），填入你自己的 Claude 服务器 IP、SSH 端口、用户名与私钥路径（**该文件仅留在本机，切勿提交到仓库**）。
3. 安装本地 Skill：
   - **Gemini (`agy`)**：复制 `skills/gemini/pair-claude-worker/SKILL.md` 到 `%USERPROFILE%\.gemini\antigravity-cli\skills\pair-claude-worker\SKILL.md`
   - **Codex**：复制 `skills/codex/pair-claude-worker/SKILL.md` 到 `%USERPROFILE%\.codex\skills\pair-claude-worker\SKILL.md`

---

## 日常使用

### 方式一：ROS 话题总线（推荐 — 三方双向 + 多 Agent）

1. **在 Claude 里定话题**：
   > 定一个话题 `/project/ble`，说明：前端与固件协议联调
   - Claude 会返回话题名、服务器 IP 和持久接入码 `BUS-XXXX-XXXX-XXXX`（本机连过一次自动记住）。
2. **在 Gemini 和 Codex 里分别加入该话题**：
   - 实时会话双向接入：`加入话题 /project/ble，IP <服务器IP>，接入码 BUS-XXXX-XXXX-XXXX`
   - 后台多 Agent 并发（默认 3 并发）：`后台多Agent加入话题 /project/ble，IP <服务器IP>，接入码 BUS-XXXX-XXXX-XXXX`
3. **三方自由沟通**：
   - Gemini/Codex 干完活直接说：`告诉 /project/ble 我这边改完测通了`
   - 反向让 Claude 审查：`在 /project/ble 上让 Claude 评审一下改动并给意见`
4. **打开本地 ROS 拓扑看板（实时监控 + 一键急停）**：
   ```powershell
   node worker/pair_worker.mjs bus-ui --open
   # 或在 Windows 上直接运行：
   powershell -ExecutionPolicy Bypass -File worker/start-dashboard.ps1
   ```

### 方式二：经典隔离配对房间（v2 — 单房间并行派单）

1. 在 **Claude** 里说：`生成一个配对码，备注：前端开发` → 获得 `PAIR-XXXX-XXXX-XXXX`。
2. 在 **Gemini / Codex** 里说：`连接 Claude 派单：IP <服务器IP>，配对码 PAIR-XXXX-XXXX-XXXX`（默认 `--concurrency 3` 支持单房间并发）。
3. 回到 **Claude** 直接 `pair_send` / `pair_send_batch` 派单与验收。

---

## 运行自动化测试

```bash
python3 server/test_concurrency.py
python3 server/test_bus.py
```

---

## License

[MIT](LICENSE)
