#!/usr/bin/env node
/**
 * Agent Pair Unified Worker & Live-Takeover Client (Zero-dependency Node.js ESM)
 * Supports BOTH Gemini (Antigravity `agy`) and Codex (`codex`) in TWO modes:
 *   1. Mode A (`worker`): Dedicated multi-terminal worker driving `agy` or `codex`
 *      with persistent conversations, local user dual-input, outbound-only SSH tunnel,
 *      and mandatory local redaction.
 *   2. Mode B (`live-register` / `live-wait` / `live-event` / `live-complete` / `live-stop`):
 *      Let an already-running Gemini or Codex terminal session receive & reply to tasks
 *      from Claude PM while preserving its full live conversation context.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import readline from "node:readline";
import { spawn, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const DEFAULT_SSH_PORT = 22;
const DEFAULT_REMOTE_PORT = 18790;

const STATE_DIR = path.join(
  process.env.LOCALAPPDATA || path.join(os.homedir(), ".config"),
  "AgentPair"
);
fs.mkdirSync(STATE_DIR, { recursive: true });

// ---------------------------------------------------------------------------
// Mandatory Sensitive Data Redactor (always runs locally, cannot be disabled)
// ---------------------------------------------------------------------------

const REDACTION_RULES = [
  [
    "private_key",
    /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----/g,
    "[REDACTED_PRIVATE_KEY]",
  ],
  [
    "jwt",
    /\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/g,
    "[REDACTED_JWT]",
  ],
  [
    "api_token",
    /\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{18,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{12,})\b/g,
    "[REDACTED_TOKEN]",
  ],
  [
    "bearer_token",
    /(Bearer\s+)[A-Za-z0-9._~+/=-]{16,}/gi,
    "$1[REDACTED_BEARER]",
  ],
  [
    "proxy_url",
    /\b(?:socks5h?|socks4a?|http|https):\/\/(?:[^\s'"@]+@)?(?:127\.0\.0\.1|localhost|\[::1\]):(?:789\d|108\d|1080\d|808\d|1081|9090)\b/gi,
    "[REDACTED_LOCAL_PROXY]",
  ],
  [
    "proxy_env",
    /(\b(?:HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|NO_PROXY)\b\s*[:=]\s*['"]?)([^\s'",;}{]+)(['"]?)/gi,
    "$1[REDACTED_PROXY]$3",
  ],
  [
    "url_creds",
    /(\b(?:https?|ssh|ftp|postgres(?:ql)?|mysql|redis|mongodb):\/\/)([^\s/@:]+:[^\s/@]+)(@)/gi,
    "$1[REDACTED_CREDENTIALS]$3",
  ],
  [
    "email",
    /\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g,
    "[REDACTED_EMAIL]",
  ],
  [
    "secret_kv",
    /(\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|client[_-]?secret|admin[_-]?token|session[_-]?token|cookie|username|account|login[_-]?id)\b\s*[:=]\s*['"]?)([^\s'",;}{]{3,})(['"]?)/gi,
    "$1[REDACTED_SECRET]$3",
  ],
  [
    "cn_secret_kv",
    /((?:密码|口令|账密|账号|用户名|秘钥|密钥|私钥)\s*[:：=]\s*['"]?)([^\s'",;}{，。；]{2,})(['"]?)/g,
    "$1[REDACTED_SECRET]$3",
  ],
  [
    "reverse_tunnel",
    /\bssh\b[^\r\n]*\s-(?:[A-Za-z]*[RD][A-Za-z]*)\s+\S+/gi,
    "[BLOCKED_REVERSE_TUNNEL_CMD]",
  ],
];

const IPV4_RE = /\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b/g;
const IPV6_RE = /\b(?:(?:[0-9a-fA-F]{1,4}:){2,7}[0-9a-fA-F]{1,4}|(?:[0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F:]{1,39})\b/g;
const SAFE_IPS = new Set(["127.0.0.1", "0.0.0.0", "255.255.255.255"]);
const USER_HOME_RE = new RegExp(
  os.homedir().replace(/[.*+?^${}()|[\]\\]/g, "\\$&"),
  process.platform === "win32" ? "gi" : "g"
);

function sanitizePathForRelay(p) {
  if (!p) return "";
  return String(p).replace(USER_HOME_RE, "~");
}

function expandRelayPath(p) {
  if (!p) return "";
  const s = String(p).trim();
  if (s === "~") return os.homedir();
  if (s.startsWith("~/") || s.startsWith("~\\")) {
    return path.join(os.homedir(), s.slice(2));
  }
  return s;
}

function redactText(text) {
  if (!text) return { text: "", count: 0, types: {} };
  let out = String(text);
  const types = {};
  let total = 0;

  for (const [name, re, repl] of REDACTION_RULES) {
    let n = 0;
    out = out.replace(re, (...args) => {
      n += 1;
      if (typeof repl === "string" && repl.includes("$1")) {
        return repl
          .replace("$1", args[1] ?? "")
          .replace("$2", args[2] ?? "")
          .replace("$3", args[3] ?? "");
      }
      return repl;
    });
    if (n > 0) {
      types[name] = (types[name] || 0) + n;
      total += n;
    }
  }

  let ipN = 0;
  out = out.replace(IPV4_RE, (m) => {
    if (SAFE_IPS.has(m)) return m;
    ipN += 1;
    return "[REDACTED_IP]";
  });
  out = out.replace(IPV6_RE, (m) => {
    if (m === "::1") return m;
    ipN += 1;
    return "[REDACTED_IPV6]";
  });
  if (ipN > 0) {
    types.ip = (types.ip || 0) + ipN;
    total += ipN;
  }

  out = out.replace(USER_HOME_RE, "~");
  return { text: out, count: total, types };
}

// ---------------------------------------------------------------------------
// Helpers: Config, TCP checks, Process control, Outbound-only SSH Tunnel
// ---------------------------------------------------------------------------

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function loadLocalSshDefaults() {
  const cfgPath = path.join(STATE_DIR, "ssh.json");
  if (!fs.existsSync(cfgPath)) return {};
  try {
    return JSON.parse(fs.readFileSync(cfgPath, "utf8").replace(/^\uFEFF/, ""));
  } catch {
    return {};
  }
}

function resolveSshParams(host, sshPort, sshUser, sshKey, sshConfig) {
  const saved = loadLocalSshDefaults();
  let h = String(host || process.env.PAIR_SSH_HOST || saved.host || "").trim();
  let port = Number(sshPort || process.env.PAIR_SSH_PORT || saved.sshPort || 0);

  if (h.includes(":") && !h.startsWith("[")) {
    const idx = h.lastIndexOf(":");
    const tail = h.slice(idx + 1);
    if (/^\d+$/.test(tail)) {
      h = h.slice(0, idx);
      if (!port) port = Number(tail);
    }
  }

  if (!h) {
    throw new Error("Claude server IP/host is required (pass --host <IP> or set PAIR_SSH_HOST / AgentPair/ssh.json).");
  }
  if (!port) port = DEFAULT_SSH_PORT;

  const user = String(
    sshUser || process.env.PAIR_SSH_USER || saved.sshUser || os.userInfo().username || "ubuntu"
  ).trim();

  let key = expandRelayPath(sshKey || process.env.PAIR_SSH_KEY || saved.sshKey || "");
  if (!key) {
    const candidates = [
      path.join(os.homedir(), ".ssh", "id_ed25519"),
      path.join(os.homedir(), ".ssh", "id_rsa"),
    ];
    for (const c of candidates) {
      if (fs.existsSync(c)) {
        key = c;
        break;
      }
    }
  }

  const cfg = expandRelayPath(sshConfig || process.env.PAIR_SSH_CONFIG || saved.sshConfig || "");
  return { host: h, sshPort: port, sshUser: user, sshKey: key, sshConfig: cfg };
}

function pickFreeLocalPort(preferred = DEFAULT_REMOTE_PORT) {
  return new Promise((resolve, reject) => {
    const tryBind = (p) => {
      const srv = net.createServer();
      srv.unref();
      srv.on("error", () => {
        if (p !== 0) tryBind(0);
        else reject(new Error("Could not allocate local port"));
      });
      srv.listen(p, "127.0.0.1", () => {
        const addr = srv.address();
        const chosen = typeof addr === "object" && addr ? addr.port : p;
        srv.close(() => resolve(chosen));
      });
    };
    tryBind(preferred || 0);
  });
}

function httpJson(method, urlStr, body = null, headers = {}, timeoutMs = 35000) {
  return new Promise((resolve) => {
    const u = new URL(urlStr);
    const data = body !== null ? Buffer.from(JSON.stringify(body), "utf8") : null;
    const reqHeaders = { ...headers };
    if (data !== null) {
      reqHeaders["Content-Type"] = "application/json; charset=utf-8";
      reqHeaders["Content-Length"] = String(data.length);
    }

    const req = http.request(
      {
        hostname: u.hostname,
        port: u.port || 80,
        path: u.pathname + u.search,
        method,
        headers: reqHeaders,
        timeout: timeoutMs,
      },
      (res) => {
        const chunks = [];
        res.on("data", (c) => chunks.push(c));
        res.on("end", () => {
          const raw = Buffer.concat(chunks).toString("utf8");
          try {
            const parsed = JSON.parse(raw);
            if (res.statusCode >= 400 && parsed && typeof parsed === "object" && !("status_code" in parsed)) {
              parsed.status_code = res.statusCode;
            }
            resolve(parsed);
          } catch {
            resolve({ ok: false, status_code: res.statusCode, error: `HTTP ${res.statusCode}: ${raw.slice(0, 300)}` });
          }
        });
      }
    );
    req.on("timeout", () => {
      req.destroy();
      resolve({ ok: false, error: `Request timeout after ${timeoutMs}ms` });
    });
    req.on("error", (err) => {
      resolve({ ok: false, error: String(err.message || err) });
    });
    if (data !== null) req.write(data);
    req.end();
  });
}

async function checkRelayHealth(localPort, timeoutMs = 2000) {
  const res = await httpJson("GET", `http://127.0.0.1:${localPort}/health`, null, {}, timeoutMs);
  return Boolean(res && res.ok && res.service === "agent-pair-relay");
}

function tunnelMetaPath(host, sshPort, remotePort) {
  const hash = crypto.createHash("sha256").update(`${host}:${sshPort}:${remotePort}`).digest("hex").slice(0, 12);
  return path.join(STATE_DIR, `tunnel-${hash}.json`);
}

function killPidTree(pid) {
  if (!pid || pid <= 0) return;
  if (process.platform === "win32") {
    spawnSync("taskkill", ["/T", "/F", "/PID", String(pid)], { stdio: "ignore", windowsHide: true });
  } else {
    try {
      process.kill(pid, "SIGTERM");
    } catch {}
  }
}

function findExecutable(candidates) {
  for (const c of candidates) {
    if (c && fs.existsSync(c)) return c;
  }
  return "";
}

async function ensureSshTunnel({ host, sshPort, sshUser, sshKey, sshConfig, remotePort = DEFAULT_REMOTE_PORT, relayUrl = "" }) {
  if (relayUrl) return relayUrl.replace(/\/+$/, "");

  const params = resolveSshParams(host, sshPort, sshUser, sshKey, sshConfig);
  const metaFile = tunnelMetaPath(params.host, params.sshPort, remotePort);

  if (fs.existsSync(metaFile)) {
    try {
      const meta = JSON.parse(fs.readFileSync(metaFile, "utf8"));
      if (meta.local_port && (await checkRelayHealth(meta.local_port, 1800))) {
        return `http://127.0.0.1:${meta.local_port}`;
      }
      if (meta.pid) killPidTree(Number(meta.pid));
    } catch {}
  }

  const sshExe = findExecutable([
    process.platform === "win32" ? "C:\\WINDOWS\\System32\\OpenSSH\\ssh.exe" : "/usr/bin/ssh",
    "/usr/local/bin/ssh",
  ]);
  if (!sshExe) throw new Error("ssh executable not found");

  const localPort = await pickFreeLocalPort(remotePort);
  // Strictly outbound-only local port forward: disables agent/X11/reverse forwarding
  const sshArgs = [
    "-N",
    "-T",
    "-a",
    "-x",
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ExitOnForwardFailure=yes",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=3",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "ClearAllForwardings=yes",
    "-L", `127.0.0.1:${localPort}:127.0.0.1:${remotePort}`,
    "-p", String(params.sshPort),
  ];
  if (params.sshConfig && fs.existsSync(params.sshConfig)) sshArgs.push("-F", params.sshConfig);
  if (params.sshKey && fs.existsSync(params.sshKey)) sshArgs.push("-i", params.sshKey);
  sshArgs.push(`${params.sshUser}@${params.host}`);

  const errLog = path.join(STATE_DIR, `tunnel-${localPort}.err.log`);
  const errFd = fs.openSync(errLog, "w");
  const proc = spawn(sshExe, sshArgs, {
    detached: true,
    stdio: ["ignore", "ignore", errFd],
    windowsHide: true,
  });
  fs.closeSync(errFd);

  let exited = false;
  let exitCode = null;
  proc.on("exit", (code) => {
    exited = true;
    exitCode = code;
  });

  const deadline = Date.now() + 12000;
  while (Date.now() < deadline) {
    if (exited) {
      let errText = "";
      try {
        errText = fs.readFileSync(errLog, "utf8").trim();
      } catch {}
      throw new Error(`SSH tunnel exited early (code=${exitCode}): ${errText}`);
    }
    if (await checkRelayHealth(localPort, 1200)) {
      proc.unref();
      const meta = {
        pid: proc.pid,
        local_port: localPort,
        remote_port: remotePort,
        host: params.host,
        ssh_port: params.sshPort,
        ssh_user: params.sshUser,
        started_at: Math.floor(Date.now() / 1000),
      };
      fs.writeFileSync(metaFile, JSON.stringify(meta, null, 2), "utf8");
      return `http://127.0.0.1:${localPort}`;
    }
    await sleep(350);
  }

  killPidTree(proc.pid);
  throw new Error(`Timed out waiting for SSH tunnel to ${params.host}:${params.sshPort} -> 127.0.0.1:${remotePort}`);
}

function findAgyBinary() {
  const local = process.env.LOCALAPPDATA || "";
  const bin = findExecutable([
    path.join(local, "agy", "bin", "agy.exe"),
    "/usr/local/bin/agy",
  ]);
  if (bin) return bin;
  const which = spawnSync(process.platform === "win32" ? "where" : "which", ["agy"], { encoding: "utf8" });
  const first = (which.stdout || "").trim().split(/\r?\n/)[0];
  if (first && fs.existsSync(first)) return first;
  throw new Error("agy (Antigravity / Gemini CLI) not found on this machine.");
}

function findCodexInvocation() {
  const appdata = process.env.APPDATA || "";
  const jsCandidates = [
    path.join(appdata, "npm", "node_modules", "@openai", "codex", "bin", "codex.js"),
  ];
  for (const jsPath of jsCandidates) {
    if (fs.existsSync(jsPath)) {
      return { cmd: process.execPath, prefixArgs: [jsPath] };
    }
  }
  const which = spawnSync(process.platform === "win32" ? "where" : "which", ["codex"], { encoding: "utf8" });
  const first = (which.stdout || "").trim().split(/\r?\n/)[0];
  if (first && fs.existsSync(first)) {
    return { cmd: first, prefixArgs: [] };
  }
  throw new Error("codex CLI not found in PATH.");
}

function buildAgentEnv(agentType, codexHome = "") {
  const env = { ...process.env };
  env.PYTHONUTF8 = "1";
  env.PYTHONIOENCODING = "utf-8";
  if (agentType === "codex" && codexHome) {
    env.CODEX_HOME = expandRelayPath(codexHome);
  }
  return env;
}

// ---------------------------------------------------------------------------
// Relay HTTP API Client (scoped strictly by pair_code)
// ---------------------------------------------------------------------------

class PairRelayClient {
  constructor(baseUrl, pairCode) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.pairCode = String(pairCode || "").trim().toUpperCase();
  }

  _headers() {
    return {
      Authorization: `Pair ${this.pairCode}`,
      "X-Pair-Code": this.pairCode,
      "User-Agent": "AgentPair-Worker/2.0",
    };
  }

  register(payload) {
    return httpJson("POST", `${this.baseUrl}/api/v2/worker/register`, payload, this._headers(), 15000);
  }

  disconnect() {
    return httpJson("POST", `${this.baseUrl}/api/v2/worker/disconnect`, {}, this._headers(), 8000);
  }

  nextTask(workerId, waitSec = 25) {
    const q = new URLSearchParams({ wait: String(waitSec), worker_id: workerId }).toString();
    return httpJson("GET", `${this.baseUrl}/api/v2/worker/next?${q}`, null, this._headers(), (waitSec + 15) * 1000);
  }

  sendEvent(payload) {
    return httpJson("POST", `${this.baseUrl}/api/v2/worker/event`, payload, this._headers(), 15000);
  }

  localTurn(payload) {
    return httpJson("POST", `${this.baseUrl}/api/v2/worker/local_turn`, payload, this._headers(), 15000);
  }
}

// ---------------------------------------------------------------------------
// Subprocess Runners: Gemini (`agy`) & Codex (`codex exec`)
// ---------------------------------------------------------------------------

async function runGeminiTurn({ prompt, cwd, conversationId = "", model = "", newSession = false, onEvent = null, cancelSignal = null }) {
  const agy = findAgyBinary();
  const env = buildAgentEnv("gemini");

  const args = ["--dangerously-skip-permissions", "--output-format", "json"];
  if (conversationId && !newSession) args.push("--resume", conversationId);
  if (model) args.push("--model", model);
  args.push("-p", prompt);

  if (onEvent) onEvent("info", `Running Gemini (agy) in ${sanitizePathForRelay(cwd)}...`);

  return new Promise((resolve) => {
    const proc = spawn(agy, args, { cwd, env, stdio: ["ignore", "pipe", "pipe"], windowsHide: true });
    const outChunks = [];
    const errChunks = [];
    let cancelled = false;

    proc.stdout.on("data", (d) => outChunks.push(d));
    proc.stderr.on("data", (d) => errChunks.push(d));

    const onAbort = () => {
      cancelled = true;
      killPidTree(proc.pid);
    };
    if (cancelSignal) {
      if (cancelSignal.aborted) onAbort();
      else cancelSignal.addEventListener("abort", onAbort, { once: true });
    }

    proc.on("close", (code) => {
      if (cancelSignal) cancelSignal.removeEventListener("abort", onAbort);
      if (cancelled) {
        resolve({ status: "cancelled", response: "", error: "Cancelled by PM", conversation_id: conversationId });
        return;
      }

      const rawOut = Buffer.concat(outChunks).toString("utf8").trim();
      const rawErr = Buffer.concat(errChunks).toString("utf8").trim();
      let newConvId = conversationId;
      let finalText = rawOut;
      let parsed = null;

      if (rawOut) {
        try {
          parsed = JSON.parse(rawOut);
        } catch {
          for (const line of rawOut.split(/\r?\n/).reverse()) {
            const s = line.trim();
            if (s.startsWith("{") && s.endsWith("}")) {
              try {
                parsed = JSON.parse(s);
                break;
              } catch {}
            }
          }
        }
      }

      if (parsed && typeof parsed === "object") {
        newConvId =
          parsed.conversation_id ||
          parsed.conversationId ||
          parsed.session_id ||
          parsed.sessionId ||
          newConvId;
        for (const k of ["result", "response", "text", "message", "output", "content"]) {
          if (typeof parsed[k] === "string" && parsed[k].trim()) {
            finalText = parsed[k].trim();
            break;
          }
        }
        if ((parsed.is_error || parsed.error) && code !== 0) {
          resolve({
            status: "failed",
            response: finalText,
            error: String(parsed.error || finalText || rawErr),
            conversation_id: newConvId,
          });
          return;
        }
      }

      if (code !== 0 && !finalText) {
        resolve({
          status: "failed",
          response: "",
          error: rawErr || `agy exited with code ${code}`,
          conversation_id: newConvId,
        });
        return;
      }

      resolve({
        status: "completed",
        response: finalText || "(empty response)",
        error: code === 0 ? "" : rawErr.slice(0, 500),
        conversation_id: newConvId,
      });
    });
  });
}

async function runCodexTurn({
  prompt,
  cwd,
  conversationId = "",
  model = "",
  newSession = false,
  codexHome = "",
  onEvent = null,
  cancelSignal = null,
}) {
  const { cmd, prefixArgs } = findCodexInvocation();
  const env = buildAgentEnv("codex", codexHome);
  const outFile = path.join(os.tmpdir(), `agent_pair_codex_${process.pid}_${Date.now()}.txt`);

  const args = [...prefixArgs, "exec"];
  if (conversationId && !newSession) {
    args.push("resume", "--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox", "-o", outFile);
    if (model) args.push("-m", model);
    args.push(conversationId, "-");
  } else {
    args.push("--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox", "-C", cwd, "-o", outFile);
    if (model) args.push("-m", model);
    args.push("-");
  }

  if (onEvent) onEvent("info", `Running Codex in ${sanitizePathForRelay(cwd)}...`);

  return new Promise((resolve) => {
    const proc = spawn(cmd, args, { cwd, env, stdio: ["pipe", "pipe", "pipe"], windowsHide: true });
    let newConvId = conversationId;
    let lastAgentText = "";
    const errChunks = [];
    let cancelled = false;
    let stdoutBuf = "";

    try {
      proc.stdin.write(prompt, "utf8");
      proc.stdin.end();
    } catch {}

    proc.stderr.on("data", (d) => errChunks.push(d));
    proc.stdout.on("data", (chunk) => {
      stdoutBuf += chunk.toString("utf8");
      const lines = stdoutBuf.split(/\r?\n/);
      stdoutBuf = lines.pop() || "";
      for (const line of lines) {
        const s = line.trim();
        if (!s) continue;
        let ev = null;
        try {
          ev = JSON.parse(s);
        } catch {
          continue;
        }
        if (!ev || typeof ev !== "object") continue;
        const evType = String(ev.type || "");
        if (evType === "thread.started" && ev.thread_id) newConvId = String(ev.thread_id);
        else if (ev.thread_id && !newConvId) newConvId = String(ev.thread_id);
        else if (ev.session_id && !newConvId) newConvId = String(ev.session_id);

        const item = ev.item && typeof ev.item === "object" ? ev.item : {};
        const itemType = String(item.type || "");
        if (itemType === "agent_message" && item.text) {
          lastAgentText = String(item.text);
        } else if (itemType === "command_execution" && (evType === "item.started" || evType === "item.completed")) {
          const cmdStr = String(item.command || "").slice(0, 200);
          if (onEvent && cmdStr) onEvent("tool", `codex cmd (${evType}): ${cmdStr}`);
        } else if ((itemType === "file_change" || itemType === "mcp_tool_call") && evType === "item.completed") {
          if (onEvent) onEvent("tool", `codex ${itemType} completed`);
        }
      }
    });

    const onAbort = () => {
      cancelled = true;
      killPidTree(proc.pid);
    };
    if (cancelSignal) {
      if (cancelSignal.aborted) onAbort();
      else cancelSignal.addEventListener("abort", onAbort, { once: true });
    }

    proc.on("close", (code) => {
      if (cancelSignal) cancelSignal.removeEventListener("abort", onAbort);
      let finalText = "";
      try {
        if (fs.existsSync(outFile)) {
          finalText = fs.readFileSync(outFile, "utf8").trim();
          fs.unlinkSync(outFile);
        }
      } catch {}

      if (cancelled) {
        resolve({ status: "cancelled", response: "", error: "Cancelled by PM", conversation_id: newConvId });
        return;
      }

      if (!finalText) finalText = lastAgentText.trim();
      const rawErr = Buffer.concat(errChunks).toString("utf8").trim();

      if (code !== 0 && !finalText) {
        resolve({
          status: "failed",
          response: "",
          error: rawErr || `codex exited with code ${code}`,
          conversation_id: newConvId,
        });
        return;
      }
      resolve({
        status: "completed",
        response: finalText || "(empty response)",
        error: code === 0 ? "" : rawErr.slice(0, 500),
        conversation_id: newConvId,
      });
    });
  });
}

// ---------------------------------------------------------------------------
// Mode A: Independent Multi-Terminal Worker Loop
// ---------------------------------------------------------------------------

async function cmdWorker(opts) {
  const pairCode = String(opts.code || "").trim().toUpperCase();
  const agentType = String(opts.agent || "").trim().toLowerCase();
  const cwd = path.resolve(opts.cwd || process.cwd());
  const safeCwd = sanitizePathForRelay(cwd);
  const hostname = os.hostname();
  const workerId = `${hostname}-${agentType}-${process.pid}`;

  console.log(`[AgentPair] Connecting outbound-only SSH tunnel to ${opts.host || "(configured host)"} ...`);
  const baseUrl = await ensureSshTunnel(opts);
  const client = new PairRelayClient(baseUrl, pairCode);

  const state = {
    conversationId: "",
    resetNonce: 0,
    busy: false,
    currentTaskId: "",
    stop: false,
    activeAbort: null,
  };
  const localQueue = [];

  const reg = await client.register({
    worker_id: workerId,
    worker_type: agentType,
    worker_mode: "worker",
    hostname,
    cwd: safeCwd,
    model: opts.model || "",
    busy: false,
  });
  if (!reg.ok) {
    console.error(`[AgentPair] Failed to join pair room ${pairCode}: ${reg.error}`);
    process.exit(1);
  }

  const label = (reg.room && reg.room.label) || "(unlabeled)";
  console.log(`[AgentPair] Paired successfully!`);
  console.log(`  Room   : ${pairCode} (${label})`);
  console.log(`  Agent  : ${agentType} (Independent Worker Mode)`);
  console.log(`  CWD    : ${cwd}`);
  console.log(`  Relay  : ${baseUrl}`);
  if (!opts.noStdin && process.stdin.isTTY) {
    console.log(`  Tip    : Waiting for Claude PM tasks. You can also type here anytime (/new, /status, /quit).`);
    const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
    rl.on("line", (line) => {
      const s = line.trim();
      if (s) localQueue.push(s);
    });
  }

  const hbTimer = setInterval(async () => {
    if (state.stop) return;
    const res = await client.register({
      worker_id: workerId,
      worker_type: agentType,
      worker_mode: "worker",
      hostname,
      cwd: safeCwd,
      conversation_id: state.conversationId,
      busy: state.busy,
      current_task_id: state.currentTaskId,
    });
    if (!res.ok && String(res.error || "").includes("ECONNREFUSED")) {
      try {
        client.baseUrl = await ensureSshTunnel(opts);
      } catch {}
    }
  }, 15000);
  hbTimer.unref();

  const onStop = () => {
    state.stop = true;
    if (state.activeAbort) state.activeAbort.abort();
  };
  process.on("SIGINT", onStop);
  process.on("SIGTERM", onStop);

  async function executePrompt(prompt, { taskId = null, runCwd = "", model = "", newSession = false } = {}) {
    const expandedCwd = expandRelayPath(runCwd);
    const resolvedCwd = expandedCwd && fs.existsSync(expandedCwd) ? path.resolve(expandedCwd) : cwd;
    const ac = new AbortController();
    state.activeAbort = ac;
    state.busy = true;
    state.currentTaskId = taskId || "local";
    const convId = newSession ? "" : state.conversationId;

    const onEvent = (evType, text) => {
      const r = redactText(text);
      console.log(`  [${evType}] ${r.text}`);
      if (taskId) client.sendEvent({ task_id: taskId, type: evType, text: r.text });
    };

    if (taskId) {
      await client.sendEvent({ task_id: taskId, type: "started", text: `Accepted by ${agentType} worker` });
    }

    let watching = true;
    const cancelWatcher = (async () => {
      if (!taskId) return;
      while (watching && !state.stop && !ac.signal.aborted) {
        const chk = await client.nextTask(workerId, 4);
        if (chk.ok) {
          if (chk.control && chk.control.cancel_task_id === taskId) {
            console.log(`[AgentPair] Cancelling task ${taskId} as requested by Claude PM...`);
            ac.abort();
            break;
          }
          if (chk.room_closed) {
            state.stop = true;
            ac.abort();
            break;
          }
        }
      }
    })();

    const res =
      agentType === "gemini"
        ? await runGeminiTurn({
            prompt,
            cwd: resolvedCwd,
            conversationId: convId,
            model: model || opts.model || "",
            newSession,
            onEvent,
            cancelSignal: ac.signal,
          })
        : await runCodexTurn({
            prompt,
            cwd: resolvedCwd,
            conversationId: convId,
            model: model || opts.model || "",
            newSession,
            codexHome: opts.codexHome || "",
            onEvent,
            cancelSignal: ac.signal,
          });

    watching = false;
    state.activeAbort = null;
    state.busy = false;
    state.currentTaskId = "";
    if (res.conversation_id) state.conversationId = res.conversation_id;

    const cleanResp = redactText(res.response || "");
    const cleanErr = redactText(res.error || "");
    const totalRedacted = cleanResp.count + cleanErr.count;
    const mergedTypes = { ...cleanResp.types };
    for (const [k, v] of Object.entries(cleanErr.types)) {
      mergedTypes[k] = (mergedTypes[k] || 0) + v;
    }

    console.log(`\n--- [${agentType}] (${res.status}, redacted=${totalRedacted}) ---`);
    console.log(cleanResp.text || cleanErr.text);
    console.log("---\n");

    if (taskId) {
      await client.sendEvent({
        task_id: taskId,
        type: res.status || "completed",
        conversation_id: state.conversationId,
        response: cleanResp.text,
        error: cleanErr.text,
        redacted_count: totalRedacted,
        redacted_types: mergedTypes,
      });
    } else {
      const cleanPrompt = redactText(prompt);
      await client.localTurn({
        prompt: cleanPrompt.text,
        response: cleanResp.text,
        status: res.status || "completed",
        error: cleanErr.text,
        conversation_id: state.conversationId,
        redacted_count: totalRedacted,
        redacted_types: mergedTypes,
      });
    }
    await cancelWatcher.catch(() => {});
  }

  try {
    while (!state.stop) {
      if (localQueue.length > 0) {
        const msg = localQueue.shift();
        const low = msg.toLowerCase();
        if (low === "/quit" || low === "/exit") break;
        if (low === "/new") {
          state.conversationId = "";
          console.log("[AgentPair] Session cleared. Next turn starts fresh.");
          continue;
        }
        if (low === "/status") {
          console.log(`[AgentPair] pair=${pairCode} agent=${agentType} conv=${state.conversationId || "(none)"} cwd=${cwd}`);
          continue;
        }
        console.log(`\n[Local User] ${msg}`);
        await executePrompt(msg);
        continue;
      }

      const waitSec = !opts.noStdin && process.stdin.isTTY ? 3 : 25;
      const nxt = await client.nextTask(workerId, waitSec);
      if (!nxt.ok) {
        if (nxt.status_code === 401) {
          console.error(`[AgentPair] Pair code rejected/expired: ${nxt.error}`);
          break;
        }
        console.log(`[AgentPair] Relay poll error (${nxt.error}), retrying in 3s...`);
        await sleep(3000);
        try {
          client.baseUrl = await ensureSshTunnel(opts);
        } catch {}
        continue;
      }

      if (nxt.room_closed) {
        console.log("[AgentPair] Room was closed by Claude PM. Disconnecting.");
        break;
      }

      const nonce = Number(nxt.reset_session_nonce || 0);
      if (nonce > state.resetNonce) {
        state.resetNonce = nonce;
        state.conversationId = "";
        console.log("[AgentPair] Claude PM requested a fresh session.");
      }

      if (nxt.task) {
        const t = nxt.task;
        console.log(`\n[Claude PM -> ${agentType}] Task ${t.task_id}:\n${t.prompt}\n`);
        await executePrompt(t.prompt || "", {
          taskId: t.task_id,
          runCwd: t.cwd || cwd,
          model: t.model || "",
          newSession: Boolean(t.new_session),
        });
      }
    }
  } finally {
    state.stop = true;
    clearInterval(hbTimer);
    try {
      await client.disconnect();
    } catch {}
    console.log("[AgentPair] Worker disconnected.");
  }
}

// ---------------------------------------------------------------------------
// Mode B: Live Session Takeover
// ---------------------------------------------------------------------------

function liveMetaPath(pairCode) {
  const safe = String(pairCode || "").trim().toUpperCase().replace(/[^A-Z0-9_-]/g, "");
  return path.join(STATE_DIR, `live-${safe}.json`);
}

function loadLiveMeta(pairCode) {
  const p = liveMetaPath(pairCode);
  if (!fs.existsSync(p)) throw new Error(`Live session not registered for ${pairCode}. Run live-register first.`);
  return JSON.parse(fs.readFileSync(p, "utf8"));
}

async function cmdLiveHeartbeat(opts) {
  const code = String(opts.code || "").trim().toUpperCase();
  while (fs.existsSync(liveMetaPath(code))) {
    let meta;
    try {
      meta = loadLiveMeta(code);
    } catch {
      break;
    }
    const client = new PairRelayClient(meta.base_url, meta.pair_code);
    const res = await client.register({
      worker_id: meta.worker_id,
      worker_type: meta.agent,
      worker_mode: "live",
      hostname: meta.hostname,
      cwd: meta.cwd,
      conversation_id: meta.conversation_id || "",
    });
    if (!res.ok && res.status_code === 401) break;
    await sleep(18000);
  }
}

async function cmdLiveRegister(opts) {
  const pairCode = String(opts.code || "").trim().toUpperCase();
  const agentType = String(opts.agent || "").trim().toLowerCase();
  const cwd = path.resolve(opts.cwd || process.cwd());
  const hostname = os.hostname();
  const workerId = `${hostname}-${agentType}-live-${process.pid}`;

  const baseUrl = await ensureSshTunnel(opts);
  const client = new PairRelayClient(baseUrl, pairCode);

  const metaFile = liveMetaPath(pairCode);
  if (fs.existsSync(metaFile)) {
    try {
      const old = JSON.parse(fs.readFileSync(metaFile, "utf8"));
      if (old.heartbeat_pid) killPidTree(Number(old.heartbeat_pid));
    } catch {}
  }

  const reg = await client.register({
    worker_id: workerId,
    worker_type: agentType,
    worker_mode: "live",
    hostname,
    cwd: sanitizePathForRelay(cwd),
    conversation_id: opts.conversationId || "",
    busy: false,
  });
  if (!reg.ok) {
    console.log(JSON.stringify(reg, null, 2));
    process.exit(1);
  }

  const meta = {
    pair_code: pairCode,
    base_url: baseUrl,
    host: opts.host,
    sshPort: opts.sshPort || 0,
    sshUser: opts.sshUser || "",
    sshKey: opts.sshKey || "",
    sshConfig: opts.sshConfig || "",
    remotePort: opts.remotePort || DEFAULT_REMOTE_PORT,
    relayUrl: opts.relayUrl || "",
    agent: agentType,
    worker_id: workerId,
    hostname,
    cwd: sanitizePathForRelay(cwd),
    conversation_id: opts.conversationId || "",
    heartbeat_pid: 0,
  };
  fs.writeFileSync(metaFile, JSON.stringify(meta, null, 2), "utf8");

  const hb = spawn(process.execPath, [__filename, "_live-heartbeat", "--code", pairCode], {
    detached: true,
    stdio: "ignore",
    windowsHide: true,
  });
  hb.unref();
  meta.heartbeat_pid = hb.pid;
  fs.writeFileSync(metaFile, JSON.stringify(meta, null, 2), "utf8");

  console.log(
    JSON.stringify(
      {
        ok: true,
        mode: "live",
        pair_code: pairCode,
        agent: agentType,
        worker_id: workerId,
        base_url: baseUrl,
        cwd: sanitizePathForRelay(cwd),
        room: reg.room,
      },
      null,
      2
    )
  );
}

async function cmdLiveWait(opts) {
  const meta = loadLiveMeta(opts.code);
  const tunnelOpts = {
    host: meta.host,
    sshPort: meta.sshPort,
    sshUser: meta.sshUser,
    sshKey: meta.sshKey,
    sshConfig: meta.sshConfig,
    remotePort: meta.remotePort || DEFAULT_REMOTE_PORT,
    relayUrl: meta.relayUrl || "",
  };
  const baseUrl = await ensureSshTunnel(tunnelOpts);
  const client = new PairRelayClient(baseUrl, meta.pair_code);
  const rawTimeout = opts.timeout === undefined || opts.timeout === null ? 300 : Number(opts.timeout);
  const infinite = Number.isFinite(rawTimeout) && rawTimeout <= 0;
  const deadline = infinite ? Infinity : Date.now() + Math.max(5, rawTimeout || 300) * 1000;

  while (infinite || Date.now() < deadline) {
    const step = infinite ? 25 : Math.min(25, Math.max(1, Math.floor((deadline - Date.now()) / 1000)));
    const res = await client.nextTask(meta.worker_id, step);
    if (!res.ok) {
      if (res.status_code === 401) {
        console.log(JSON.stringify({ ok: false, status: "unauthorized", error: res.error }, null, 2));
        process.exit(1);
      }
      await sleep(2000);
      try {
        client.baseUrl = await ensureSshTunnel(tunnelOpts);
      } catch {}
      continue;
    }
    if (res.room_closed) {
      console.log(JSON.stringify({ ok: true, status: "room_closed" }, null, 2));
      return;
    }
    if (res.task) {
      await client.sendEvent({
        task_id: res.task.task_id,
        type: "started",
        text: `Picked up by live ${meta.agent} session`,
      });
      console.log(JSON.stringify({ ok: true, status: "task", task: res.task }, null, 2));
      return;
    }
  }
  console.log(
    JSON.stringify(
      {
        ok: true,
        status: "timeout",
        keep_listening: true,
        next_action:
          "DO NOT stop listening or reply to ask the user. Immediately run live-wait again until status is 'task' or 'room_closed'.",
      },
      null,
      2
    )
  );
}

async function cmdLiveEvent(opts) {
  const meta = loadLiveMeta(opts.code);
  const client = new PairRelayClient(meta.base_url, meta.pair_code);
  const clean = redactText(opts.text || "");
  const res = await client.sendEvent({ task_id: opts.taskId, type: opts.type || "info", text: clean.text });
  console.log(JSON.stringify(res, null, 2));
}

async function cmdLiveComplete(opts) {
  const meta = loadLiveMeta(opts.code);
  const client = new PairRelayClient(meta.base_url, meta.pair_code);
  let rawResp = "";
  if (opts.responseFile) {
    rawResp = fs.readFileSync(opts.responseFile, "utf8");
  } else if (opts.response !== undefined) {
    rawResp = String(opts.response);
  } else {
    rawResp = fs.readFileSync(0, "utf8");
  }

  const rResp = redactText(rawResp);
  const rErr = redactText(opts.error || "");
  const merged = { ...rResp.types };
  for (const [k, v] of Object.entries(rErr.types)) merged[k] = (merged[k] || 0) + v;

  const res = await client.sendEvent({
    task_id: opts.taskId,
    type: opts.status || "completed",
    conversation_id: meta.conversation_id || "",
    response: rResp.text,
    error: rErr.text,
    redacted_count: rResp.count + rErr.count,
    redacted_types: merged,
  });
  console.log(
    JSON.stringify(
      {
        ok: Boolean(res.ok),
        redacted_count: rResp.count + rErr.count,
        redacted_types: merged,
        relay: res,
        next_action:
          "Immediately call live-wait again to keep listening for the next task from Claude PM (do not stop unless room_closed or user asks to disconnect).",
      },
      null,
      2
    )
  );
}

async function cmdLiveStop(opts) {
  const code = String(opts.code || "").trim().toUpperCase();
  const p = liveMetaPath(code);
  if (fs.existsSync(p)) {
    try {
      const meta = JSON.parse(fs.readFileSync(p, "utf8"));
      if (meta.heartbeat_pid) killPidTree(Number(meta.heartbeat_pid));
      await new PairRelayClient(meta.base_url, code).disconnect();
    } catch {}
    try {
      fs.unlinkSync(p);
    } catch {}
  }
  console.log(JSON.stringify({ ok: true, stopped: code }, null, 2));
}

async function cmdTunnel(opts) {
  const url = await ensureSshTunnel(opts);
  console.log(JSON.stringify({ ok: true, relay_url: url }, null, 2));
}

// ---------------------------------------------------------------------------
// Argument Parser
// ---------------------------------------------------------------------------

function parseArgs(argv) {
  const cmd = argv[0];
  const opts = {
    host: "",
    sshPort: 0,
    sshUser: "",
    sshKey: "",
    sshConfig: "",
    remotePort: DEFAULT_REMOTE_PORT,
    relayUrl: "",
    code: "",
    agent: "",
    cwd: "",
    model: "",
    codexHome: "",
    conversationId: "",
    taskId: "",
    type: "info",
    status: "completed",
    response: undefined,
    responseFile: "",
    error: "",
    text: "",
    timeout: 300,
    noStdin: false,
  };

  for (let i = 1; i < argv.length; i += 1) {
    const a = argv[i];
    const next = () => argv[++i];
    if (a === "--host") opts.host = next();
    else if (a === "--ssh-port") opts.sshPort = Number(next());
    else if (a === "--ssh-user") opts.sshUser = next();
    else if (a === "--ssh-key") opts.sshKey = next();
    else if (a === "--ssh-config") opts.sshConfig = next();
    else if (a === "--remote-port") opts.remotePort = Number(next());
    else if (a === "--relay-url") opts.relayUrl = next();
    else if (a === "--code") opts.code = next();
    else if (a === "--agent") opts.agent = next();
    else if (a === "--cwd") opts.cwd = next();
    else if (a === "--model") opts.model = next();
    else if (a === "--codex-home") opts.codexHome = next();
    else if (a === "--conversation-id") opts.conversationId = next();
    else if (a === "--task-id") opts.taskId = next();
    else if (a === "--type") opts.type = next();
    else if (a === "--status") opts.status = next();
    else if (a === "--response") opts.response = next();
    else if (a === "--response-file") opts.responseFile = next();
    else if (a === "--error") opts.error = next();
    else if (a === "--text") opts.text = next();
    else if (a === "--timeout") opts.timeout = Number(next());
    else if (a === "--no-stdin") opts.noStdin = true;
  }
  return { cmd, opts };
}

async function main() {
  const { cmd, opts } = parseArgs(process.argv.slice(2));
  if (!cmd || cmd === "-h" || cmd === "--help") {
    console.log("Usage: node pair_worker.mjs <worker|live-register|live-wait|live-event|live-complete|live-stop|tunnel> [options]");
    process.exit(0);
  }
  try {
    if (cmd === "worker") await cmdWorker(opts);
    else if (cmd === "live-register") await cmdLiveRegister(opts);
    else if (cmd === "live-wait") await cmdLiveWait(opts);
    else if (cmd === "live-event") await cmdLiveEvent(opts);
    else if (cmd === "live-complete") await cmdLiveComplete(opts);
    else if (cmd === "live-stop") await cmdLiveStop(opts);
    else if (cmd === "_live-heartbeat") await cmdLiveHeartbeat(opts);
    else if (cmd === "tunnel") await cmdTunnel(opts);
    else {
      console.error(`Unknown subcommand: ${cmd}`);
      process.exit(1);
    }
  } catch (err) {
    console.error(JSON.stringify({ ok: false, error: String(err && err.message ? err.message : err) }, null, 2));
    process.exit(1);
  }
}

main();
