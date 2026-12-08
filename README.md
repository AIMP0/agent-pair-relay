# Agent Pair Relay — Claude ↔ Gemini & Codex 多终端配对派单系统

让远端 Linux 服务器上的 **Claude Code** 担任产品经理 / 技术负责人，通过 **IP + 配对码** 与单向 SSH 隧道，实时指挥本地（Windows / macOS / Linux）的 **Gemini (`agy`)** 和 **Codex (`codex`)** 终端并行开发，支持 **N 个 Claude 终端 ↔ M 个 Gemini/Codex 终端** 隔离协作。

> 完整图文教程见 [docs/Claude-Gemini-Codex多终端配对使用教程.md](docs/Claude-Gemini-Codex多终端配对使用教程.md) 与 [PDF 版](docs/Claude-Gemini-Codex多终端配对使用教程.pdf)。

---

## 核心特性

- **多终端完全隔离**：每个配对码 `PAIR-XXXX-XXXX-XXXX` 对应独立房间（独立任务队列、会话上下文、历史与取消/重开信号），支持 `N ↔ N` 与 `1 ↔ N` 并行。
- **双引擎支持**：同时支持 **Gemini (`agy`)** 与 **Codex (`codex`)**，多轮任务自动 `--resume` / `codex exec resume` 保留上下文。
- **双工作模式**：
  - **独立 Worker 模式（默认）**：后台常驻接单、空闲零 token 消耗、不抢焦点，也支持独立交互窗口本地插话。
  - **接管当前会话模式**：直接把已经聊到一半的 Gemini / Codex 终端交给 Claude 监工，完整继承已有上下文。
- **零公网端口 + 防 Claude 封号设计**：
  - 中继服务仅绑定服务器回环 `127.0.0.1:18790`；本地客户端只建**严格单向出站**的 SSH 隧道（`-N -T -a -x -o ClearAllForwardings=yes -L`），彻底禁用 `-R/-D/-A`，绝不让 Claude 访问本地网络，Claude 仅使用其所在服务器自身网络。
  - 客户端内置**不可关闭的本地强制脱敏**：在任何文本离开本机前自动打码公网/内网 IP、IPv6、本地代理地址/环境变量、邮箱、中英文账密、Cookie/JWT/Bearer/API Key、URL 凭据、SSH 私钥、反向隧道命令与本机用户目录前缀。
- **零第三方依赖**：服务端纯 Python 3 标准库，客户端纯 Node.js 标准库。

---

## 目录结构

```text
agent-pair-relay/
├── server/
│   ├── relay_server.py                    # 多房间中继 Hub v2（Python 3 stdlib）
│   ├── pair_pm_mcp.py                     # Claude MCP stdio 服务（agent-pair）
│   ├── pair_pm_cli.py                     # 终端 CLI（pair-pm）
│   ├── config.example.json                # 服务端配置示例（启动时也可自动生成）
│   └── agent-pair-relay.service.example   # systemd --user 常驻服务模板
├── worker/
│   ├── pair_worker.mjs                    # 本地统一客户端（Gemini & Codex，双模式 + 强制脱敏）
│   ├── pair-worker.cmd                    # Windows 快捷入口
│   ├── start-worker.ps1                   # Windows 独立窗口启动脚本
│   └── ssh.example.json                   # 本地默认 SSH 连接配置模板
├── skills/
│   ├── claude/pair-worker-pm/SKILL.md     # Claude 端 Skill
│   ├── gemini/pair-claude-worker/SKILL.md # Gemini (agy) 端 Skill
│   └── codex/pair-claude-worker/SKILL.md  # Codex 端 Skill
└── docs/
    ├── Claude-Gemini-Codex多终端配对使用教程.md
    └── Claude-Gemini-Codex多终端配对使用教程.pdf
```

---

## 快速部署

### 1. 远端 Claude 服务器（Linux）

```bash
mkdir -p ~/.local/share/agent-pair-relay ~/.local/bin ~/.config/systemd/user ~/.claude/skills/pair-worker-pm
cp server/relay_server.py server/pair_pm_mcp.py server/pair_pm_cli.py ~/.local/share/agent-pair-relay/
chmod +x ~/.local/share/agent-pair-relay/*.py
ln -sf ~/.local/share/agent-pair-relay/pair_pm_cli.py ~/.local/bin/pair-pm

# 安装 Claude Skill
cp skills/claude/pair-worker-pm/SKILL.md ~/.claude/skills/pair-worker-pm/SKILL.md

# 配置并启动 systemd --user 常驻服务（按需替换 YOUR_CLAUDE_SERVER_IP / 端口 / 用户名）
cp server/agent-pair-relay.service.example ~/.config/systemd/user/agent-pair-relay.service
# 编辑 ~/.config/systemd/user/agent-pair-relay.service 后执行：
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
   - **Codex**：复制 `skills/codex/pair-claude-worker/SKILL.md` 到 `%USERPROFILE%\.codex\skills\pair-claude-worker\SKILL.md`（若使用自定义 `CODEX_HOME`，复制到对应 `$CODEX_HOME/skills/pair-claude-worker/SKILL.md`）

### 3. 日常使用（3 步）

1. 新开 **Claude** 终端：`生成一个配对码，备注：前端开发` → 获得 IP 与 `PAIR-XXXX-XXXX-XXXX`。
2. 新开 **Gemini** 或 **Codex** 终端：
   - 独立 Worker：`连接 Claude 派单：IP <服务器IP>，配对码 PAIR-XXXX-XXXX-XXXX`
   - 接管当前会话：`用当前会话接单连接 Claude：IP <服务器IP>，配对码 PAIR-XXXX-XXXX-XXXX`
3. 回到 **Claude** 终端直接派活与验收即可。

---

## License

[MIT](LICENSE)
