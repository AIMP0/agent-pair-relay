# Claude ↔ Gemini & Codex 多终端配对派单使用教程

> 让远端服务器上的 **Claude** 担任产品经理 / 技术负责人，通过 **IP + 配对码** 实时派活给本地电脑上的 **Gemini (`agy`)** 和 **Codex (`codex`)**，支持 **多个终端 ↔ 多个终端** 隔离并行。

---

## 一、工作原理与核心特性（30 秒看懂）

```text
[远端 Claude 服务器（仅用服务器自带网络）]                    [本地电脑（无需公网 IP）]
Claude 终端 1 ──► agent-pair MCP ──┐                      ┌── Gemini 终端 A (PAIR-AAAA-...)
Claude 终端 2 ──► agent-pair MCP ──┼─► Relay Hub          │    (agy --resume 或 接管当前会话)
Claude 终端 N ──► pair-pm CLI    ──┘   127.0.0.1:18790 ◄══╪══ 单向 SSH -L 隧道 (禁反向访问)
                                       (多房间隔离)        │
                                                          └── Codex  终端 B (PAIR-BBBB-...)
                                                               (codex exec resume 或 接管当前会话)
                                                               ↑ 回传前本地强制脱敏 IP/账密/代理
```

- **不需要每次手动提醒它们用 Skill**：新开的 Claude / Gemini / Codex 终端会自动扫描加载各自的 Skill，直接说人话就能触发。
- **不需要本地电脑有公网 IP**：由本地脚本通过你本机的 SSH 私钥主动向 Claude 服务器建单向 SSH 隧道取单、本地执行、本地脱敏后交回。
- **零公网端口暴露**：中继服务仅监听远端回环 `127.0.0.1:18790`（`systemd --user` 常驻自启）。

---

## 二、3 步快速上手（最常用 1 对 1）

### 第 1 步：在 Claude 终端生成配对码
新开一个 Claude 终端，直接发：
```text
生成一个配对码，备注：前端页面
```
Claude 会回复：
- **IP**：`<YOUR_CLAUDE_SERVER_IP>`（例如 `203.0.113.10`）
- **配对码**：`PAIR-XXXX-XXXX-XXXX`

> 如果是已经开着的**旧 Claude 终端**、不想重启，直接发：`用 pair-pm 生成一个配对码，备注：前端页面` 即可。

### 第 2 步：在 Gemini 或 Codex 终端接入配对
打开目标 **Gemini** 或 **Codex** 终端，二选一直接发送：

- **模式 A：独立 Worker 模式（默认推荐，后台干活、省 token、适合多开）**
  ```text
  连接 Claude 派单：IP <YOUR_CLAUDE_SERVER_IP>，配对码 PAIR-XXXX-XXXX-XXXX
  ```
  *(如需指定项目目录，在句尾补一句：`，目录 <你的项目路径>`)*

- **模式 B：接管当前会话模式（适合聊到一半直接请 Claude 来监工，完整保留当前聊天上下文）**
  ```text
  用当前会话接单连接 Claude：IP <YOUR_CLAUDE_SERVER_IP>，配对码 PAIR-XXXX-XXXX-XXXX
  ```

等它提示 **已配对成功 / 已在线等待派单** 即可。

### 第 3 步：回 Claude 终端下任务并验收
回到刚才那个 Claude 终端，直接下指令：
```text
看一下配对的 worker 在线了没。如果在线，让它检查 xxx 并修复，改完跑测试把结果发给你验收。
```
之后 Claude 会自动派单、查进度、看结果，不满意会继续打回返工。

---

## 三、三端详细操作指南

### 1. Claude 端（PM / 技术负责人）
- **自动加载**：新开 Claude 终端自动加载 `pair-worker-pm` Skill 与 `agent-pair` MCP（每个 Claude 终端独立记住自己生成的默认配对码）。
- **常用口令（直接对 Claude 说）**：
  - 生成配对码：`生成一个配对码，备注：后端接口`
  - 查所有房间：`列出当前所有配对房间和在线状态`
  - 查当前绑定 worker：`看一下配对的 worker 状态`
  - 查看共享历史（含本地插话）：`看一下 worker 最近 10 条历史`
  - 临时急停：`取消当前正在执行的任务`
  - 换新任务清上下文：`让 worker 开一个新会话`
  - 重绑旧配对码（重启 Claude 后）：`绑定已有配对码 PAIR-XXXX-XXXX-XXXX`
  - 收工解绑：`关闭当前配对`
- **命令行备选（在远端 Claude 服务器终端手动运行）**：
  ```bash
  pair-pm create --label "任务名" --worker gemini   # 或 --worker codex
  pair-pm list
  pair-pm status
  pair-pm send "你的具体任务指令"
  pair-pm send --code PAIR-XXXX-XXXX-XXXX --no-wait "并行派发不阻塞"
  pair-pm poll <task_id> 20
  pair-pm history 10
  pair-pm cancel
  pair-pm new
  pair-pm close
  ```

### 2. Gemini 端（执行工程师 · Antigravity `agy`）
- **自动加载**：新开 Gemini 终端自动发现 `pair-claude-worker` Skill。
- **两种接单模式**：
  - **独立 Worker（默认）**：后台常驻运行 `agy --dangerously-skip-permissions --resume <conversation_id>`，不抢焦点、空闲零 token 消耗、多轮自动续聊。
  - **接管当前会话**：当前窗口后台等单，Claude 一派单即自动唤醒，带着已有上下文执行并回报；说 `断开 Claude 配对` 退出。
- **手动开独立可见交互窗口（支持随时在本地插话）**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File `
    $env:USERPROFILE\Documents\agent-pair-relay\worker\start-worker.ps1 `
    -Agent gemini -HostIp "<YOUR_CLAUDE_SERVER_IP>" -Code PAIR-XXXX-XXXX-XXXX `
    -Cwd "<YOUR_PROJECT_DIR>" -NewWindow
  ```
  *(窗口内支持 `/new` 清上下文、`/status` 看状态、`/quit` 退出，本地对话也会同步进 Claude 历史。)*

### 3. Codex 端（执行工程师 · `codex`）
- **自动加载**：将 `skills/codex/pair-claude-worker/SKILL.md` 放到 `$CODEX_HOME/skills/`（默认 `~/.codex/skills/`），新开 Codex 终端自动识别。
- **两种接单模式**：
  - **独立 Worker（默认）**：自动沿用当前 `CODEX_HOME` 与环境代理，通过 `codex exec` + `codex exec resume <thread_id>` 多轮续聊。
  - **接管当前会话**：在已有 Codex 对话中直接等单、执行、回报；说 `断开 Claude 配对` 退出。
- **手动开独立可见交互窗口（可指定 `CODEX_HOME`）**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File `
    $env:USERPROFILE\Documents\agent-pair-relay\worker\start-worker.ps1 `
    -Agent codex -HostIp "<YOUR_CLAUDE_SERVER_IP>" -Code PAIR-XXXX-XXXX-XXXX `
    -CodexHome "<OPTIONAL_CODEX_HOME>" -Cwd "<YOUR_PROJECT_DIR>" -NewWindow
  ```

---

## 四、多终端并行玩法

### 玩法 1：N 个 Claude ↔ N 个 Gemini / Codex（多项目互不干扰）
1. 开 **Claude 终端 1** → `生成一个配对码，备注：项目A` → 得到 `PAIR-A...` → 发给 **Gemini 终端 1**（项目 A 目录）。
2. 开 **Claude 终端 2** → `生成一个配对码，备注：项目B` → 得到 `PAIR-B...` → 发给 **Codex 终端 2**（项目 B 目录）。
3. 两条线完全隔离、共用底层一条 SSH 隧道，各自独立排队与验收。

### 玩法 2：1 个 Claude 同时指挥 1 个 Gemini + 1 个 Codex
1. 在同一个 Claude 终端里说：`生成两个配对码，一个备注 前端-Gemini，一个备注 后端-Codex`。
2. 把两个配对码分别发给一个 Gemini 终端和一个 Codex 终端。
3. 回 Claude 终端说：`并行派单：让 前端-Gemini 改页面样式，同时让 后端-Codex 补接口和单测，两边做完你汇总验收`。

---

## 五、安全与防 Claude 封号规范（双重硬编码内置）

为防止隐私泄露与 Claude 账号触发异常 IP/网络风控，已在 **三端 Skill** 和 **底层代码** 做了双重硬约束（强制生效、无法关闭）：

1. **网络严格单向隔离（绝不让 Claude 访问本地网络）**
   - SSH 隧道强制锁定 `-N -T -a -x -o ClearAllForwardings=yes -L`，彻底禁止 `-R` / `-D` / `-A`、反向代理或内网穿透。
   - **Claude 端**只能使用其所在服务器自身纯净网络；本地局域网、设备调试与本地文件操作一律由本地 Gemini / Codex 独立完成，只回传脱敏后的纯技术结论。
2. **本地强制脱敏（不可关闭）**
   - 所有离开本机发往 Claude 的文本在 `pair_worker.mjs` 中强制过滤：
     - 公网 IP、局域网/内网 IP、IPv6（仅保留 `127.0.0.1`）
     - 本地代理地址与环境变量（`HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` 及常见代理端口）
     - 邮箱、中英文 `账号/用户名/密码/口令/账密/password/secret/cookie`
     - JWT、Bearer Token、API Key（`sk-`/`ghp_`/`AIza`/`AKIA` 等）、URL 账密、SSH 私钥
     - `ssh -R/-D` 反向隧道命令及本机用户目录前缀（自动替换为 `~`）

---

## 六、安装路径与配置速查

| 组件 | 推荐路径 |
|---|---|
| 本机客户端目录 | `%USERPROFILE%\Documents\agent-pair-relay` |
| 本机默认 SSH 配置（**勿提交 Git**） | `%LOCALAPPDATA%\AgentPair\ssh.json`（参考 `worker/ssh.example.json`） |
| Gemini Skill | `%USERPROFILE%\.gemini\antigravity-cli\skills\pair-claude-worker\SKILL.md` |
| Codex Skill | `%USERPROFILE%\.codex\skills\pair-claude-worker\SKILL.md`（或 `$CODEX_HOME\skills\...`） |
| 远端服务端与 CLI | `~/.local/share/agent-pair-relay/`、`~/.local/bin/pair-pm` |
| 远端 Claude Skill | `~/.claude/skills/pair-worker-pm/SKILL.md`（MCP 名称：`agent-pair`） |

---

## 七、常见问题排查（FAQ）

1. **发了口令但没自动触发 Skill？**
   - 确认是**新开**的终端；或者直接点名：`使用 pair-claude-worker skill 连接 Claude：IP <服务器IP>，配对码 PAIR-...`（Claude 端点名 `pair-worker-pm`）。
2. **如何自检本机 SSH 隧道是否通畅？**
   ```powershell
   node $env:USERPROFILE\Documents\agent-pair-relay\worker\pair_worker.mjs tunnel --host <YOUR_CLAUDE_SERVER_IP>
   ```
   返回 `{"ok": true, "relay_url": "http://127.0.0.1:18790"}` 即链路正常。
3. **Claude 侧显示 `worker.online: false`？**
   - 查看 `%LOCALAPPDATA%\AgentPair\` 日志确认后台进程是否退出；在本地终端重新发送同一个配对码即可无缝重连原房间。
4. **远端如何查看或重启中继服务？**
   ```bash
   systemctl --user status agent-pair-relay.service
   systemctl --user restart agent-pair-relay.service
   curl -s http://127.0.0.1:18790/health
   ```
