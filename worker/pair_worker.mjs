#!/usr/bin/env node
/**
 * Agent Pair Unified Worker & Live-Takeover Client (Zero-dependency Node.js ESM)
 * Supports BOTH Gemini (Antigravity `agy`) and Codex (`codex`) in TWO modes:
 *   1. Mode A (`worker`): Dedicated multi-terminal worker driving `agy` or `codex`
 *      with persistent conversations, local user dual-input, auto SSH tunnel, and local redaction.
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
const __dirname = path.dirname(__filename);

const DEFAULT_HOST = "";
const DEFAULT_SSH_PORT = 22;
const DEFAULT_REMOTE_PORT = 18790;
const DEFAULT_CONCURRENCY = Math.max(1, Math.min(6, Number(process.env.PAIR_CONCURRENCY || 3) || 3));

const STATE_DIR = path.join(
  process.env.LOCALAPPDATA || path.join(os.homedir(), ".config"),
  "AgentPair"
);
fs.mkdirSync(STATE_DIR, { recursive: true });

// ---------------------------------------------------------------------------
// Sensitive Data Redactor (always runs locally BEFORE leaving this machine)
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

  // Always redact non-loopback IPv4 & IPv6 (cannot be disabled)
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

  // Mask local OS username path prefix
  out = out.replace(USER_HOME_RE, "~");

  return { text: out, count: total, types };
}

// ---------------------------------------------------------------------------
// Helpers: Discovery, TCP checks, Process control, SSH Tunnel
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
    throw new Error("Claude server IP/host is required (pass --host <IP> or configure AgentPair/ssh.json).");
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
      if (c && fs.existsSync(c)) {
        key = c;
        break;
      }
    }
  }

  const cfg = expandRelayPath(sshConfig || process.env.PAIR_SSH_CONFIG || saved.sshConfig || "");
  return { host: h, sshPort: port, sshUser: user, sshKey: key, sshConfig: cfg };
}

function isTcpPortOpen(host, port, timeoutMs = 500) {
  return new Promise((resolve) => {
    const sock = net.createConnection({ host, port: Number(port) });
    let done = false;
    const finish = (ok) => {
      if (done) return;
      done = true;
      try {
        sock.destroy();
      } catch {}
      resolve(ok);
    };
    sock.setTimeout(timeoutMs, () => finish(false));
    sock.on("connect", () => finish(true));
    sock.on("error", () => finish(false));
  });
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

function httpJson(method, urlStr, body = null, headers = {}, timeoutMs = 35000, signal = null) {
  return new Promise((resolve) => {
    if (signal && signal.aborted) {
      resolve({ ok: false, aborted: true, error: "aborted" });
      return;
    }
    const u = new URL(urlStr);
    const data = body !== null ? Buffer.from(JSON.stringify(body), "utf8") : null;
    const reqHeaders = { ...headers };
    if (data !== null) {
      reqHeaders["Content-Type"] = "application/json; charset=utf-8";
      reqHeaders["Content-Length"] = String(data.length);
    }

    let settled = false;
    const finish = (val) => {
      if (settled) return;
      settled = true;
      if (signal) signal.removeEventListener("abort", onAbort);
      resolve(val);
    };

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
            finish(parsed);
          } catch {
            finish({ ok: false, status_code: res.statusCode, error: `HTTP ${res.statusCode}: ${raw.slice(0, 300)}` });
          }
        });
      }
    );
    const onAbort = () => {
      try {
        req.destroy();
      } catch {}
      finish({ ok: false, aborted: true, error: "aborted" });
    };
    if (signal) signal.addEventListener("abort", onAbort, { once: true });

    req.on("timeout", () => {
      req.destroy();
      finish({ ok: false, error: `Request timeout after ${timeoutMs}ms` });
    });
    req.on("error", (err) => {
      finish({ ok: false, error: String(err.message || err) });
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

async function ensureSshTunnel({ host, sshPort, sshUser, sshKey, remotePort = DEFAULT_REMOTE_PORT, relayUrl = "" }) {
  if (relayUrl) return relayUrl.replace(/\/+$/, "");

  const params = resolveSshParams(host, sshPort, sshUser, sshKey);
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

  const localPort = await pickFreeLocalPort(0);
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
    "-o", "ClearAllForwardings=no",
    "-L", `127.0.0.1:${localPort}:127.0.0.1:${remotePort}`,
    "-p", String(params.sshPort),
  ];
  if (params.sshConfig) sshArgs.push("-F", params.sshConfig);
  if (params.sshKey) sshArgs.push("-i", params.sshKey);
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
    path.join(local, "Programs", "FondDot AI", "resources", "app", "agy", "agy.exe"),
  ]);
  if (bin) return bin;
  const which = spawnSync(process.platform === "win32" ? "where" : "which", ["agy"], { encoding: "utf8" });
  const first = (which.stdout || "").trim().split(/\r?\n/)[0];
  if (first && fs.existsSync(first)) return first;
  throw new Error("agy.exe (Antigravity / Gemini CLI) not found on this machine.");
}

function findCodexInvocation() {
  const local = process.env.LOCALAPPDATA || "";
  const appdata = process.env.APPDATA || "";

  // Prefer direct Node entrypoint (zero cmd.exe shell quoting issues!)
  const jsCandidates = [];
  const recoveryDir = path.join(local, "CodexCLI-Recovery");
  if (fs.existsSync(recoveryDir)) {
    const versions = fs.readdirSync(recoveryDir).sort().reverse();
    for (const v of versions) {
      jsCandidates.push(path.join(recoveryDir, v, "node_modules", "@openai", "codex", "bin", "codex.js"));
    }
  }
  jsCandidates.push(path.join(appdata, "npm", "node_modules", "@openai", "codex", "bin", "codex.js"));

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
  throw new Error("codex CLI not found on this machine.");
}

async function buildAgentEnv(agentType) {
  const env = { ...process.env };
  env.PYTHONUTF8 = "1";
  env.PYTHONIOENCODING = "utf-8";

  if (agentType === "gemini") {
    for (const k of [
      "GEMINI_API_KEY",
      "GOOGLE_API_KEY",
      "AGY_ADC_AUTH",
      "GOOGLE_APPLICATION_CREDENTIALS",
      "GEMINI_BASE_URL",
    ]) {
      delete env[k];
    }
  } else if (agentType === "codex") {
    for (const k of Object.keys(env)) {
      if (k.toUpperCase().startsWith("OPENAI_")) delete env[k];
    }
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

  nextTask(workerId, waitSec = 25, capacity = null, signal = null) {
    const params = { wait: String(waitSec), worker_id: workerId };
    if (capacity !== null && capacity !== undefined) {
      params.capacity = String(Math.max(0, Number(capacity) || 0));
    }
    const q = new URLSearchParams(params).toString();
    return httpJson("GET", `${this.baseUrl}/api/v2/worker/next?${q}`, null, this._headers(), (waitSec + 15) * 1000, signal);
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
  const env = await buildAgentEnv("gemini");

  const args = ["--dangerously-skip-permissions", "--output-format", "json"];
  if (conversationId && !newSession) args.push("--resume", conversationId);
  if (model) args.push("--model", model);
  args.push("-p", prompt);

  if (onEvent) onEvent("info", `Running Gemini (agy) in ${cwd}...`);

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
          const lines = rawOut.split(/\r?\n/).reverse();
          for (const line of lines) {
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
  codexAccount = "",
  onEvent = null,
  cancelSignal = null,
}) {
  const { cmd, prefixArgs } = findCodexInvocation();
  const env = await buildAgentEnv("codex", codexAccount);
  const outFile = path.join(
    os.tmpdir(),
    `agent_pair_codex_${process.pid}_${Date.now()}_${crypto.randomBytes(4).toString("hex")}.txt`
  );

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

  if (onEvent) onEvent("info", `Running Codex in ${cwd}...`);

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
// Mode A: Independent Multi-Terminal Worker Loop (with optional local dual-input)
// ---------------------------------------------------------------------------

async function cmdWorker(opts) {
  const pairCode = String(opts.code || "").trim().toUpperCase();
  const agentType = String(opts.agent || "").trim().toLowerCase();
  const cwd = path.resolve(opts.cwd || process.cwd());
  const safeCwd = sanitizePathForRelay(cwd);
  const hostname = os.hostname();
  const workerId = `${hostname}-${agentType}-${process.pid}`;
  const concurrency = Math.max(1, Math.min(6, Number(opts.concurrency || DEFAULT_CONCURRENCY) || DEFAULT_CONCURRENCY));

  console.log(`[AgentPair] Connecting outbound-only SSH tunnel to ${opts.host} ...`);
  const baseUrl = await ensureSshTunnel(opts);
  const client = new PairRelayClient(baseUrl, pairCode);

  const state = {
    conversationId: "",
    resetNonce: 0,
    stop: false,
  };
  const activeTasks = new Map(); // key(taskId or 'local') -> { ac, lane, promise }
  const laneConversations = new Map(); // lane -> conversationId
  const laneResetNonces = new Map(); // lane -> nonce
  const localQueue = [];
  let pollAbort = null;
  let pollCapacity = 0;

  const wakeDispatcher = (force = false) => {
    if (pollAbort && !pollAbort.signal.aborted && (force || pollCapacity === 0)) {
      try {
        pollAbort.abort();
      } catch {}
    }
  };

  const getActiveTaskIds = () => Array.from(activeTasks.keys()).filter((k) => k !== "local");
  const isLaneBusy = (lane) => {
    for (const info of activeTasks.values()) {
      if (info.lane === lane) return true;
    }
    return false;
  };
  const laneConvObject = () => {
    const out = {};
    for (const [k, v] of laneConversations.entries()) {
      if (k && v && !k.startsWith("auto:")) out[k] = v;
    }
    return out;
  };

  const reg = await client.register({
    worker_id: workerId,
    worker_type: agentType,
    worker_mode: "worker",
    hostname,
    cwd: safeCwd,
    model: opts.model || "",
    max_concurrency: concurrency,
    initial: true,
    busy: false,
    active_task_ids: [],
  });
  if (!reg.ok) {
    console.error(`[AgentPair] Failed to join pair room ${pairCode}: ${reg.error}`);
    process.exit(1);
  }

  const label = (reg.room && reg.room.label) || "(unlabeled)";
  console.log(`[AgentPair] Paired successfully!`);
  console.log(`  Room        : ${pairCode} (${label})`);
  console.log(`  Agent       : ${agentType} (Independent Worker Mode)`);
  console.log(`  Concurrency : ${concurrency} ${concurrency > 1 ? "(single-room parallel enabled)" : "(serial)"}`);
  console.log(`  CWD         : ${cwd}`);
  console.log(`  Relay       : ${baseUrl} (via SSH tunnel to ${opts.host})`);
  if (!opts.noStdin && process.stdin.isTTY) {
    console.log(`  Tip         : Waiting for Claude PM tasks. You can also type here anytime (/new [lane], /status, /quit).`);
    const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
    rl.on("line", (line) => {
      const s = line.trim();
      if (s) {
        localQueue.push(s);
        wakeDispatcher();
      }
    });
  }

  const hbTimer = setInterval(async () => {
    if (state.stop) return;
    const runningIds = getActiveTaskIds();
    const res = await client.register({
      worker_id: workerId,
      worker_type: agentType,
      worker_mode: "worker",
      hostname,
      cwd: safeCwd,
      max_concurrency: concurrency,
      conversation_id: laneConversations.get("default") || state.conversationId,
      lane_conversations: laneConvObject(),
      busy: activeTasks.size > 0,
      active_task_ids: runningIds,
      current_task_id: runningIds.length ? runningIds[runningIds.length - 1] : "",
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
    wakeDispatcher(true);
    for (const info of activeTasks.values()) {
      try {
        info.ac.abort();
      } catch {}
    }
  };
  process.on("SIGINT", onStop);
  process.on("SIGTERM", onStop);

  function syncResets(nxt) {
    const nonce = Number(nxt.reset_session_nonce || 0);
    if (nonce > state.resetNonce) {
      state.resetNonce = nonce;
      state.conversationId = "";
      laneConversations.clear();
      console.log("[AgentPair] Claude PM requested a fresh session (all lanes cleared).");
    }
    if (nxt.reset_lanes && typeof nxt.reset_lanes === "object") {
      for (const [ln, val] of Object.entries(nxt.reset_lanes)) {
        const n = Number(val || 0);
        if (n > (laneResetNonces.get(ln) || 0)) {
          laneResetNonces.set(ln, n);
          laneConversations.delete(ln);
          if (ln === "default") state.conversationId = "";
          console.log(`[AgentPair] Claude PM reset lane '${ln}'.`);
        }
      }
    }
  }

  function handleControls(nxt) {
    if (!nxt.control) return;
    const cancelList = [];
    if (Array.isArray(nxt.control.cancel_task_ids)) {
      for (const id of nxt.control.cancel_task_ids) {
        if (id && !cancelList.includes(id)) cancelList.push(id);
      }
    }
    if (nxt.control.cancel_task_id && !cancelList.includes(nxt.control.cancel_task_id)) {
      cancelList.push(nxt.control.cancel_task_id);
    }
    for (const cid of cancelList) {
      const info = activeTasks.get(cid);
      if (info) {
        console.log(`[AgentPair] Cancelling task ${cid} (lane=${info.lane}) as requested by Claude PM...`);
        try {
          info.ac.abort();
        } catch {}
      }
    }
  }

  function launchPrompt(prompt, { taskId = null, lane = "default", runCwd = "", model = "", newSession = false } = {}) {
    const key = taskId || "local";
    const assignedLane = String(lane || "default").trim() || "default";
    const isAutoLane = assignedLane.startsWith("auto:");
    const shortTag = taskId ? `${taskId.slice(-6)}|${isAutoLane ? "auto" : assignedLane}` : "local";
    const expandedCwd = expandRelayPath(runCwd);
    const resolvedCwd = expandedCwd && fs.existsSync(expandedCwd) ? path.resolve(expandedCwd) : cwd;
    const ac = new AbortController();

    const effectiveNewSession = isAutoLane || Boolean(newSession);
    const convId = effectiveNewSession ? "" : laneConversations.get(assignedLane) || "";

    const taskPromise = (async () => {
      const onEvent = (evType, text) => {
        const r = redactText(text);
        console.log(`  [${shortTag}][${evType}] ${r.text}`);
        if (taskId) {
          client.sendEvent({ task_id: taskId, type: evType, text: r.text });
        }
      };

      if (taskId) {
        await client.sendEvent({
          task_id: taskId,
          type: "started",
          text: `Accepted by ${agentType} on ${hostname} (lane=${isAutoLane ? "auto" : assignedLane}, active=${activeTasks.size}/${concurrency})`,
        });
      }

      const res =
        agentType === "gemini"
          ? await runGeminiTurn({
              prompt,
              cwd: resolvedCwd,
              conversationId: convId,
              model: model || opts.model || "",
              newSession: effectiveNewSession,
              onEvent,
              cancelSignal: ac.signal,
            })
          : await runCodexTurn({
              prompt,
              cwd: resolvedCwd,
              conversationId: convId,
              model: model || opts.model || "",
              newSession: effectiveNewSession,
              codexAccount: opts.codexAccount || "",
              onEvent,
              cancelSignal: ac.signal,
            });

      const outConvId = res.conversation_id || convId || "";
      if (!isAutoLane && outConvId) {
        laneConversations.set(assignedLane, outConvId);
        if (assignedLane === "default") state.conversationId = outConvId;
      }

      const cleanResp = redactText(res.response || "");
      const cleanErr = redactText(res.error || "");
      const totalRedacted = cleanResp.count + cleanErr.count;
      const mergedTypes = { ...cleanResp.types };
      for (const [k, v] of Object.entries(cleanErr.types)) {
        mergedTypes[k] = (mergedTypes[k] || 0) + v;
      }

      console.log(`\n--- [${agentType} ${shortTag}] (${res.status}, redacted=${totalRedacted}) ---`);
      console.log(cleanResp.text || cleanErr.text);
      console.log("---\n");

      if (taskId) {
        await client.sendEvent({
          task_id: taskId,
          type: res.status || "completed",
          conversation_id: outConvId,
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
          conversation_id: outConvId,
          redacted_count: totalRedacted,
          redacted_types: mergedTypes,
        });
      }
    })()
      .catch(async (err) => {
        const cleanErr = redactText(String(err && err.message ? err.message : err));
        console.error(`[AgentPair][${shortTag}] Task error: ${cleanErr.text}`);
        if (taskId) {
          await client.sendEvent({
            task_id: taskId,
            type: "failed",
            response: "",
            error: cleanErr.text,
            redacted_count: cleanErr.count,
            redacted_types: cleanErr.types,
          });
        }
      })
      .finally(() => {
        activeTasks.delete(key);
        wakeDispatcher();
      });

    activeTasks.set(key, { ac, lane: assignedLane, promise: taskPromise });
    return taskPromise;
  }

  try {
    while (!state.stop) {
      if (localQueue.length > 0) {
        const peek = localQueue[0];
        const low = peek.toLowerCase();
        if (low === "/quit" || low === "/exit") {
          localQueue.shift();
          break;
        }
        if (low === "/new" || low.startsWith("/new ")) {
          localQueue.shift();
          const targetLane = peek.slice(4).trim();
          if (targetLane) {
            laneConversations.delete(targetLane);
            if (targetLane === "default") state.conversationId = "";
            console.log(`[AgentPair] Lane '${targetLane}' session cleared.`);
          } else {
            state.conversationId = "";
            laneConversations.clear();
            console.log("[AgentPair] All lane sessions cleared. Next turn starts fresh.");
          }
          continue;
        }
        if (low === "/status") {
          localQueue.shift();
          console.log(
            `[AgentPair] pair=${pairCode} agent=${agentType} active=${activeTasks.size}/${concurrency} tasks=[${getActiveTaskIds().join(",")}] lanes=${JSON.stringify(laneConvObject())} cwd=${cwd}`
          );
          continue;
        }
        if (activeTasks.size < concurrency && !isLaneBusy("default")) {
          const msg = localQueue.shift();
          console.log(`\n[Local User] ${msg}`);
          launchPrompt(msg, { lane: "default" });
          continue;
        }
      }

      const freeSlots = Math.max(0, concurrency - activeTasks.size);
      const waitSec =
        freeSlots === 0
          ? 12
          : !opts.noStdin && process.stdin.isTTY
          ? 3
          : 25;

      pollCapacity = freeSlots;
      pollAbort = new AbortController();
      const nxt = await client.nextTask(workerId, waitSec, freeSlots, pollAbort.signal);
      pollAbort = null;
      pollCapacity = 0;

      if (nxt.aborted) continue;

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
        onStop();
        break;
      }

      syncResets(nxt);
      handleControls(nxt);

      if (nxt.task) {
        const t = nxt.task;
        const assignedLane = t.assigned_lane || t.lane || "default";
        console.log(
          `\n[Claude PM -> ${agentType}] Task ${t.task_id} (lane=${assignedLane}, slot=${activeTasks.size + 1}/${concurrency}):\n${t.prompt}\n`
        );
        launchPrompt(t.prompt || "", {
          taskId: t.task_id,
          lane: assignedLane,
          runCwd: t.cwd || cwd,
          model: t.model || "",
          newSession: Boolean(t.new_session),
        });
      }
    }
  } finally {
    state.stop = true;
    clearInterval(hbTimer);
    for (const info of activeTasks.values()) {
      try {
        info.ac.abort();
      } catch {}
    }
    if (activeTasks.size > 0) {
      await Promise.race([
        Promise.allSettled(Array.from(activeTasks.values()).map((x) => x.promise)),
        sleep(2500),
      ]);
    }
    try {
      await client.disconnect();
    } catch {}
    console.log("[AgentPair] Worker disconnected.");
  }
}

// ---------------------------------------------------------------------------
// Mode B: Live Session Takeover (active Gemini or Codex terminal)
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
        cwd,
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
    host: meta.host || DEFAULT_HOST,
    sshPort: meta.sshPort,
    sshUser: meta.sshUser,
    sshKey: meta.sshKey,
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
        text: `Picked up by live ${meta.agent} session on ${meta.hostname}`,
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
// ROS-Style Distributed Topic Bus (v3) — Bidirectional + Multi-Agent
// ---------------------------------------------------------------------------

function busAuthPath() {
  return path.join(STATE_DIR, "bus-auth.json");
}

function loadBusAuth() {
  try {
    const p = busAuthPath();
    if (!fs.existsSync(p)) return {};
    return JSON.parse(fs.readFileSync(p, "utf8")) || {};
  } catch {
    return {};
  }
}

function saveBusAuth(patch) {
  try {
    const cur = loadBusAuth();
    const next = { ...cur, ...patch, updated_at: Date.now() };
    fs.writeFileSync(busAuthPath(), JSON.stringify(next, null, 2), "utf8");
  } catch {}
}

function resolveBusCode(opts) {
  const explicit = String(opts.code || opts.busCode || process.env.BUS_CODE || "").trim().toUpperCase();
  if (explicit) return explicit;
  const auth = loadBusAuth();
  const hostKey = String(opts.host || DEFAULT_HOST).trim();
  return String((auth.hosts && auth.hosts[hostKey]) || auth.last_code || "").trim().toUpperCase();
}

function rememberBusCode(host, code) {
  if (!code) return;
  const cur = loadBusAuth();
  const hosts = { ...(cur.hosts || {}), [String(host || DEFAULT_HOST).trim()]: code };
  saveBusAuth({ last_code: code, hosts });
}

function normalizeNodeName(raw, fallbackAgent = "") {
  let s = String(raw || "").trim().replace(/\\/g, "/");
  if (!s && fallbackAgent) {
    s = `/${fallbackAgent}/${os.hostname().toLowerCase().replace(/[^a-z0-9_-]/g, "") || "win"}`;
  }
  if (s && !s.startsWith("/")) s = "/" + s;
  return s.replace(/\/+/g, "/").replace(/\/$/, "");
}

function busNodeMetaPath(nodeId) {
  const h = crypto.createHash("sha256").update(normalizeNodeName(nodeId)).digest("hex").slice(0, 12);
  return path.join(STATE_DIR, `bus-node-${h}.json`);
}

function resolveSavedBusNode(opts) {
  if (opts.node) {
    const p = busNodeMetaPath(opts.node);
    if (fs.existsSync(p)) return JSON.parse(fs.readFileSync(p, "utf8"));
  }
  const auth = loadBusAuth();
  const agentKey = String(opts.agent || "").trim().toLowerCase();
  const lastId = (agentKey && auth.last_nodes && auth.last_nodes[agentKey]) || auth.last_node || "";
  if (lastId) {
    const p = busNodeMetaPath(lastId);
    if (fs.existsSync(p)) return JSON.parse(fs.readFileSync(p, "utf8"));
  }
  return null;
}

function rememberBusNode(agent, nodeId) {
  if (!nodeId) return;
  const cur = loadBusAuth();
  const last_nodes = { ...(cur.last_nodes || {}) };
  if (agent) last_nodes[agent] = nodeId;
  saveBusAuth({ last_node: nodeId, last_nodes });
}

class BusRelayClient {
  constructor(baseUrl, busCode) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.busCode = String(busCode || "").trim().toUpperCase();
  }

  headers() {
    return {
      Authorization: `Bus ${this.busCode}`,
      "X-Bus-Code": this.busCode,
      "User-Agent": "AgentPair-Bus/3.0",
    };
  }

  info() {
    return httpJson("GET", `${this.baseUrl}/api/v3/bus/info`, null, this.headers(), 15000);
  }
  createTopic(payload) {
    return httpJson("POST", `${this.baseUrl}/api/v3/bus/topics`, payload, this.headers(), 15000);
  }
  registerNode(payload) {
    return httpJson("POST", `${this.baseUrl}/api/v3/bus/nodes/register`, payload, this.headers(), 15000);
  }
  updateSubs(payload) {
    return httpJson("POST", `${this.baseUrl}/api/v3/bus/nodes/sub`, payload, this.headers(), 15000);
  }
  leaveNode(nodeId) {
    return httpJson("POST", `${this.baseUrl}/api/v3/bus/nodes/leave`, { node_id: nodeId }, this.headers(), 10000);
  }
  markDone(nodeId, msgId) {
    return httpJson("POST", `${this.baseUrl}/api/v3/bus/nodes/done`, { node_id: nodeId, msg_id: msgId }, this.headers(), 10000);
  }
  pub(payload) {
    return httpJson("POST", `${this.baseUrl}/api/v3/bus/pub`, payload, this.headers(), 15000);
  }
  reply(payload) {
    return httpJson("POST", `${this.baseUrl}/api/v3/bus/reply`, payload, this.headers(), 15000);
  }
  next(nodeId, { waitSec = 25, limit = 1, includeBuffered = false, capacity = null, claimActive = false, signal = null } = {}) {
    const q = new URLSearchParams({
      node_id: nodeId,
      wait: String(waitSec),
      limit: String(limit),
      include_buffered: includeBuffered ? "1" : "0",
      claim_active: claimActive ? "1" : "0",
    });
    if (capacity !== null && capacity !== undefined) q.set("capacity", String(capacity));
    return httpJson("GET", `${this.baseUrl}/api/v3/bus/next?${q.toString()}`, null, this.headers(), (waitSec + 15) * 1000, signal);
  }
  waitRequest(msgId, waitSec = 20) {
    return httpJson(
      "GET",
      `${this.baseUrl}/api/v3/bus/request/${encodeURIComponent(msgId)}?wait=${waitSec}`,
      null,
      this.headers(),
      (waitSec + 15) * 1000
    );
  }
  topics() {
    return httpJson("GET", `${this.baseUrl}/api/v3/bus/topics`, null, this.headers(), 15000);
  }
  nodes() {
    return httpJson("GET", `${this.baseUrl}/api/v3/bus/nodes`, null, this.headers(), 15000);
  }
  echo(topic = "/**", limit = 20) {
    const q = new URLSearchParams({ topic, limit: String(limit) });
    return httpJson("GET", `${this.baseUrl}/api/v3/bus/echo?${q.toString()}`, null, this.headers(), 15000);
  }
  halt(reason, fromNode) {
    return httpJson("POST", `${this.baseUrl}/api/v3/bus/halt`, { reason, from_node: fromNode }, this.headers(), 10000);
  }
  resume(fromNode) {
    return httpJson("POST", `${this.baseUrl}/api/v3/bus/resume`, { from_node: fromNode }, this.headers(), 10000);
  }
}

function readTextOpt(opts) {
  if (opts.file) return fs.readFileSync(opts.file, "utf8");
  if (opts.responseFile) return fs.readFileSync(opts.responseFile, "utf8");
  if (opts.text) return String(opts.text);
  if (opts.response !== undefined) return String(opts.response);
  return "";
}

function parseTopicList(raw, delivery = "wake", queueGroup = "") {
  const arr = String(raw || "")
    .split(",")
    .map((x) => x.trim())
    .filter(Boolean);
  return arr.map((topic) => ({ topic, delivery: delivery || "wake", queue_group: queueGroup || "" }));
}

async function getBusClientAndMeta(opts) {
  const saved = resolveSavedBusNode(opts);
  const host = opts.host && opts.host !== DEFAULT_HOST ? opts.host : (saved && saved.host) || opts.host || DEFAULT_HOST;
  const code = resolveBusCode({ ...opts, host }) || (saved && saved.bus_code) || "";
  if (!code) {
    throw new Error("Bus join code required (--code BUS-XXXX-XXXX-XXXX). Connect once and it will be remembered automatically.");
  }
  const tunnelOpts = {
    host,
    sshPort: opts.sshPort || (saved && saved.sshPort) || 0,
    sshUser: opts.sshUser || (saved && saved.sshUser) || "",
    sshKey: opts.sshKey || (saved && saved.sshKey) || "",
    remotePort: opts.remotePort || (saved && saved.remotePort) || DEFAULT_REMOTE_PORT,
    relayUrl: opts.relayUrl || (saved && saved.relayUrl) || "",
  };
  const baseUrl = await ensureSshTunnel(tunnelOpts);
  rememberBusCode(host, code);
  const client = new BusRelayClient(baseUrl, code);
  const nodeId = normalizeNodeName(opts.node || (saved && saved.node_id) || "", opts.agent || (saved && saved.agent) || "agent");
  return { client, baseUrl, code, host, tunnelOpts, saved, nodeId };
}

async function cmdBusHeartbeat(opts) {
  const nid = normalizeNodeName(opts.node);
  const p = busNodeMetaPath(nid);
  while (fs.existsSync(p)) {
    let meta;
    try {
      meta = JSON.parse(fs.readFileSync(p, "utf8"));
    } catch {
      break;
    }
    const client = new BusRelayClient(meta.base_url, meta.bus_code);
    const res = await client.registerNode({
      node_id: meta.node_id,
      session_id: meta.session_id || "",
      agent_type: meta.agent || "gemini",
      mode: "live",
      hostname: meta.hostname || os.hostname(),
      cwd: meta.cwd,
      max_concurrency: meta.max_concurrency || 1,
      capabilities: meta.capabilities || ["live", "subagents"],
      replay_last: 0,
    });
    if (!res.ok && (res.status_code === 401 || res.status_code === 409 || res.conflict)) break;
    await sleep(18000);
  }
}

async function cmdBusJoin(opts) {
  const agentType = String(opts.agent || "gemini").trim().toLowerCase();
  const code = resolveBusCode(opts);
  if (!code) {
    throw new Error("Bus join code required on first join (--code BUS-XXXX-XXXX-XXXX or PAIR-...).");
  }
  const cwd = path.resolve(opts.cwd || process.cwd());
  const hostname = os.hostname();
  const nodeId = normalizeNodeName(opts.node || "", agentType);
  const baseUrl = await ensureSshTunnel(opts);
  rememberBusCode(opts.host || DEFAULT_HOST, code);
  const client = new BusRelayClient(baseUrl, code);

  const metaFile = busNodeMetaPath(nodeId);
  let oldMeta = null;
  if (fs.existsSync(metaFile)) {
    try {
      oldMeta = JSON.parse(fs.readFileSync(metaFile, "utf8"));
    } catch {}
  }

  const sessionId =
    String(
      opts.sessionId ||
        opts.conversationId ||
        process.env.ANTIGRAVITY_CONVERSATION_ID ||
        process.env.CODEX_THREAD_ID ||
        ""
    ).trim() || `sess-${crypto.randomUUID()}`;

  const subs = parseTopicList(opts.topics || opts.topic || "", opts.delivery || "wake", opts.queueGroup || "");
  const caps = agentType === "gemini" ? ["gemini", "live", "subagents", "multi-agent", "code"] : [agentType, "live", "code"];
  const reg = await client.registerNode({
    node_id: nodeId,
    session_id: sessionId,
    force: Boolean(opts.force),
    agent_type: agentType,
    mode: "live",
    hostname,
    cwd: sanitizePathForRelay(cwd),
    model: opts.model || "",
    capabilities: caps,
    subscriptions: subs,
    merge_subscriptions: !opts.replaceSubs,
    max_concurrency: Math.max(1, Math.min(6, Number(opts.concurrency || 3) || 3)),
    replay_last: Number.isFinite(Number(opts.replay)) ? Number(opts.replay) : 5,
  });
  if (!reg.ok) {
    console.log(JSON.stringify(reg, null, 2));
    process.exit(1);
  }

  // Only kill old heartbeat AFTER registration succeeds (so 409 conflicts never disrupt the active owner!)
  if (oldMeta && oldMeta.heartbeat_pid) {
    try {
      killPidTree(Number(oldMeta.heartbeat_pid));
    } catch {}
  }

  const meta = {
    node_id: nodeId,
    session_id: sessionId,
    bus_code: code,
    base_url: baseUrl,
    host: opts.host || DEFAULT_HOST,
    sshPort: opts.sshPort || 0,
    sshUser: opts.sshUser || "",
    sshKey: opts.sshKey || "",
    remotePort: opts.remotePort || DEFAULT_REMOTE_PORT,
    relayUrl: opts.relayUrl || "",
    agent: agentType,
    hostname,
    cwd: sanitizePathForRelay(cwd),
    capabilities: caps,
    max_concurrency: Math.max(1, Math.min(6, Number(opts.concurrency || 3) || 3)),
    heartbeat_pid: 0,
  };
  fs.writeFileSync(metaFile, JSON.stringify(meta, null, 2), "utf8");
  const hb = spawn(process.execPath, [__filename, "_bus-heartbeat", "--node", nodeId], {
    detached: true,
    stdio: "ignore",
    windowsHide: true,
  });
  hb.unref();
  meta.heartbeat_pid = hb.pid;
  fs.writeFileSync(metaFile, JSON.stringify(meta, null, 2), "utf8");
  rememberBusNode(agentType, nodeId);

  console.log(
    JSON.stringify(
      {
        ok: true,
        mode: "bus-live",
        node_id: nodeId,
        agent: agentType,
        bus_code: code,
        base_url: baseUrl,
        node: reg.node,
        topic_context: reg.topic_context || [],
      },
      null,
      2
    )
  );
}

async function cmdBusSub(opts, isUnsub = false) {
  const { client, nodeId } = await getBusClientAndMeta(opts);
  const raw = String(opts.topics || opts.topic || "")
    .split(",")
    .map((x) => x.trim())
    .filter(Boolean);
  const payload = isUnsub
    ? { node_id: nodeId, remove: raw }
    : { node_id: nodeId, add: parseTopicList(raw.join(","), opts.delivery || "wake", opts.queueGroup || "") };
  const res = await client.updateSubs(payload);
  console.log(JSON.stringify(res, null, 2));
  if (!res.ok) process.exit(1);
}

async function cmdBusListen(opts) {
  const { client, tunnelOpts, nodeId } = await getBusClientAndMeta(opts);
  const rawTimeout = opts.timeout === undefined || opts.timeout === null ? 0 : Number(opts.timeout);
  const infinite = Number.isFinite(rawTimeout) && rawTimeout <= 0;
  const deadline = infinite ? Infinity : Date.now() + Math.max(5, rawTimeout) * 1000;
  const includeBuffered = Boolean(opts.includeBuffered);
  const limit = Math.max(1, Math.min(20, Number(opts.limit || 10) || 10));

  while (infinite || Date.now() < deadline) {
    const step = infinite ? 25 : Math.min(25, Math.max(1, Math.floor((deadline - Date.now()) / 1000)));
    const res = await client.next(nodeId, { waitSec: step, limit, includeBuffered });
    if (!res.ok) {
      if (res.status_code === 401 || res.status_code === 404) {
        console.log(JSON.stringify(res, null, 2));
        process.exit(1);
      }
      await sleep(2000);
      try {
        client.baseUrl = await ensureSshTunnel(tunnelOpts);
      } catch {}
      continue;
    }
    if (res.superseded) {
      console.log(JSON.stringify({ ok: true, status: "superseded", node_id: nodeId }, null, 2));
      return;
    }
    if (res.messages && res.messages.length) {
      console.log(
        JSON.stringify(
          {
            ok: true,
            status: "messages",
            node_id: nodeId,
            messages: res.messages || [],
            buffered: res.buffered || [],
          },
          null,
          2
        )
      );
      return;
    }
  }
  console.log(JSON.stringify({ ok: true, status: "timeout", node_id: nodeId, messages: [], buffered: [] }, null, 2));
}

async function cmdBusPub(opts) {
  const { client, saved, nodeId } = await getBusClientAndMeta(opts);
  const rawText = readTextOpt(opts).trim();
  if (!rawText) throw new Error("Message text required (--text or --file)");
  const clean = redactText(rawText);
  const res = await client.pub({
    topic: opts.topic || "",
    to_node: opts.to || "",
    from_node: nodeId,
    from_agent: opts.agent || (saved && saved.agent) || "",
    intent: opts.intent || "notify",
    reply_topic: opts.replyTopic || "",
    correlation_id: opts.correlationId || "",
    lane: opts.lane || "",
    hop_count: Number(opts.hopCount || 0) || 0,
    retain: Boolean(opts.retain),
    text: clean.text,
    redacted_count: clean.count,
    redacted_types: clean.types,
  });
  console.log(JSON.stringify({ ...res, redacted_count: clean.count, redacted_types: clean.types }, null, 2));
  if (!res.ok) process.exit(1);
}

async function cmdBusReply(opts) {
  const { client, saved, nodeId } = await getBusClientAndMeta(opts);
  const rawText = readTextOpt(opts).trim();
  const clean = redactText(rawText);
  const cleanErr = redactText(opts.error || "");
  const merged = { ...clean.types };
  for (const [k, v] of Object.entries(cleanErr.types)) merged[k] = (merged[k] || 0) + v;

  const res = await client.reply({
    msg_id: opts.msgId || opts.taskId || "",
    topic: opts.topic || "",
    to_node: opts.to || "",
    from_node: nodeId,
    from_agent: opts.agent || (saved && saved.agent) || "",
    text: clean.text,
    error: cleanErr.text,
    status: opts.status || "completed",
    echo_to_topic: !opts.noEcho,
    redacted_count: clean.count + cleanErr.count,
    redacted_types: merged,
  });
  console.log(JSON.stringify({ ...res, redacted_count: clean.count + cleanErr.count, redacted_types: merged }, null, 2));
  if (!res.ok) process.exit(1);
}

async function cmdBusAsk(opts) {
  const { client, saved, nodeId } = await getBusClientAndMeta(opts);
  const rawText = readTextOpt(opts).trim();
  if (!rawText) throw new Error("Request text required (--text or --file)");
  const clean = redactText(rawText);
  const sent = await client.pub({
    topic: opts.topic || "",
    to_node: opts.to || "",
    from_node: nodeId,
    from_agent: opts.agent || (saved && saved.agent) || "",
    intent: "request",
    lane: opts.lane || "",
    hop_count: Number(opts.hopCount || 0) || 0,
    text: clean.text,
    redacted_count: clean.count,
    redacted_types: clean.types,
  });
  if (!sent.ok || opts.noWait) {
    console.log(JSON.stringify({ ...sent, redacted_count: clean.count }, null, 2));
    if (!sent.ok) process.exit(1);
    return;
  }

  const waitSec = Math.max(5, Math.min(600, Number(opts.timeout || 180) || 180));
  const deadline = Date.now() + waitSec * 1000;
  let last = null;
  while (Date.now() < deadline) {
    const step = Math.min(25, Math.max(1, Math.floor((deadline - Date.now()) / 1000)));
    last = await client.waitRequest(sent.msg_id, step);
    if (!last.ok) {
      console.log(JSON.stringify(last, null, 2));
      process.exit(1);
    }
    const req = last.request || {};
    if ((req.replies && req.replies.length) || ["completed", "failed", "cancelled"].includes(req.status)) {
      console.log(JSON.stringify({ ok: true, msg_id: sent.msg_id, topic: sent.topic, request: req }, null, 2));
      return;
    }
  }
  console.log(
    JSON.stringify(
      { ok: true, msg_id: sent.msg_id, topic: sent.topic, timed_out_waiting: true, request: (last && last.request) || {} },
      null,
      2
    )
  );
}

async function cmdBusTopic(opts) {
  const { client, nodeId } = await getBusClientAndMeta(opts);
  const desc = redactText(opts.desc || "").text;
  const retain = redactText(opts.retainText || "").text;
  const res = await client.createTopic({
    topic: opts.topic || "",
    description: desc,
    created_by: nodeId,
    retained_text: retain,
    subscribe_creator: true,
  });
  console.log(JSON.stringify(res, null, 2));
  if (!res.ok) process.exit(1);
}

async function cmdBusLeave(opts) {
  const saved = resolveSavedBusNode(opts);
  const nodeId = normalizeNodeName(opts.node || (saved && saved.node_id) || "");
  if (nodeId) {
    const p = busNodeMetaPath(nodeId);
    if (fs.existsSync(p)) {
      try {
        const meta = JSON.parse(fs.readFileSync(p, "utf8"));
        if (meta.heartbeat_pid) killPidTree(Number(meta.heartbeat_pid));
        await new BusRelayClient(meta.base_url, meta.bus_code).leaveNode(nodeId);
      } catch {}
      try {
        fs.unlinkSync(p);
      } catch {}
    }
  }
  console.log(JSON.stringify({ ok: true, left: nodeId }, null, 2));
}

async function cmdBusInspect(cmd, opts) {
  const { client, nodeId } = await getBusClientAndMeta(opts);
  let res;
  if (cmd === "bus-info") res = await client.info();
  else if (cmd === "bus-topics") res = await client.topics();
  else if (cmd === "bus-nodes") res = await client.nodes();
  else if (cmd === "bus-echo") res = await client.echo(opts.topic || "/**", Number(opts.limit || 20) || 20);
  else if (cmd === "bus-halt") res = await client.halt(opts.text || "Manual halt", nodeId);
  else if (cmd === "bus-resume") res = await client.resume(nodeId);
  console.log(JSON.stringify(res, null, 2));
  if (!res || !res.ok) process.exit(1);
}

async function cmdBusUi(opts) {
  const { client, tunnelOpts } = await getBusClientAndMeta(opts);
  const htmlPath = path.join(__dirname, "bus_dashboard.html");
  if (!fs.existsSync(htmlPath)) {
    throw new Error(`Dashboard file not found: ${htmlPath}`);
  }
  const preferredPort = Number(opts.port || 18799) || 18799;
  const uiPort = await pickFreeLocalPort(preferredPort);

  const readReqJson = (req) =>
    new Promise((resolve) => {
      const chunks = [];
      let total = 0;
      req.on("data", (c) => {
        total += c.length;
        if (total <= 2 * 1024 * 1024) chunks.push(c);
      });
      req.on("end", () => {
        try {
          resolve(JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}"));
        } catch {
          resolve({});
        }
      });
    });

  const sendJson = (res, obj, status = 200) => {
    const data = Buffer.from(JSON.stringify(obj), "utf8");
    res.writeHead(status, {
      "Content-Type": "application/json; charset=utf-8",
      "Content-Length": String(data.length),
      "Cache-Control": "no-store",
    });
    res.end(data);
  };

  const server = http.createServer(async (req, res) => {
    try {
      const u = new URL(req.url || "/", `http://127.0.0.1:${uiPort}`);
      if (req.method === "GET" && (u.pathname === "/" || u.pathname === "/index.html")) {
        const html = fs.readFileSync(htmlPath, "utf8");
        const buf = Buffer.from(html, "utf8");
        res.writeHead(200, {
          "Content-Type": "text/html; charset=utf-8",
          "Content-Length": String(buf.length),
          "Cache-Control": "no-store",
        });
        res.end(buf);
        return;
      }

      if (req.method === "GET" && u.pathname === "/api/dashboard/snapshot") {
        let health = await httpJson("GET", `${client.baseUrl}/health`, null, {}, 5000);
        if (!health.ok) {
          try {
            client.baseUrl = await ensureSshTunnel(tunnelOpts);
            health = await httpJson("GET", `${client.baseUrl}/health`, null, {}, 5000);
          } catch {}
        }
        const [info, echo] = await Promise.all([client.info(), client.echo("/**", 80)]);
        if (!info.ok) {
          sendJson(res, { ok: false, error: info.error || "Bus info failed" }, 502);
          return;
        }
        sendJson(res, {
          ok: true,
          health,
          info,
          messages: echo.ok ? echo.messages || [] : [],
        });
        return;
      }

      if (req.method === "POST" && u.pathname === "/api/dashboard/pub") {
        const body = await readReqJson(req);
        const clean = redactText(String(body.text || "").trim());
        if (!clean.text) {
          sendJson(res, { ok: false, error: "text is required" }, 400);
          return;
        }
        const r = await client.pub({
          topic: String(body.topic || "").trim(),
          to_node: String(body.to_node || "").trim(),
          from_node: "/human/dashboard",
          from_agent: "human",
          intent: String(body.intent || "notify").trim(),
          text: clean.text,
          redacted_count: clean.count,
          redacted_types: clean.types,
        });
        sendJson(res, { ...r, redacted_count: clean.count, redacted_types: clean.types }, r.ok ? 200 : 400);
        return;
      }

      if (req.method === "POST" && u.pathname === "/api/dashboard/topic") {
        const body = await readReqJson(req);
        const desc = redactText(String(body.description || "")).text;
        const ret = redactText(String(body.retained_text || "")).text;
        const r = await client.createTopic({
          topic: String(body.topic || "").trim(),
          description: desc,
          created_by: "/human/dashboard",
          retained_text: ret,
          subscribe_creator: false,
        });
        sendJson(res, r, r.ok ? 200 : 400);
        return;
      }

      if (req.method === "POST" && u.pathname === "/api/dashboard/halt") {
        const body = await readReqJson(req);
        const r = await client.halt(redactText(String(body.reason || "Dashboard halt")).text, "/human/dashboard");
        sendJson(res, r, r.ok ? 200 : 400);
        return;
      }

      if (req.method === "POST" && u.pathname === "/api/dashboard/resume") {
        const r = await client.resume("/human/dashboard");
        sendJson(res, r, r.ok ? 200 : 400);
        return;
      }

      sendJson(res, { ok: false, error: "Not found" }, 404);
    } catch (err) {
      sendJson(res, { ok: false, error: String(err && err.message ? err.message : err) }, 500);
    }
  });

  await new Promise((resolve, reject) => {
    server.on("error", reject);
    server.listen(uiPort, "127.0.0.1", resolve);
  });

  const url = `http://127.0.0.1:${uiPort}`;
  console.log(`[AgentBus UI] ROS Topology Dashboard listening on ${url}`);
  console.log(`[AgentBus UI] Connected via outbound-only SSH tunnel to ${client.baseUrl} (loopback only, mandatory redaction enabled).`);

  if (opts.open) {
    if (process.platform === "win32") {
      spawn("cmd.exe", ["/c", "start", "", url], { detached: true, stdio: "ignore", windowsHide: true }).unref();
    } else if (process.platform === "darwin") {
      spawn("open", [url], { detached: true, stdio: "ignore" }).unref();
    } else {
      spawn("xdg-open", [url], { detached: true, stdio: "ignore" }).unref();
    }
  }

  const stop = () => {
    server.close(() => process.exit(0));
  };
  process.on("SIGINT", stop);
  process.on("SIGTERM", stop);
}

async function cmdBusWorker(opts) {
  const agentType = String(opts.agent || "gemini").trim().toLowerCase();
  const code = resolveBusCode(opts);
  if (!code) throw new Error("Bus join code required (--code BUS-XXXX-XXXX-XXXX)");
  const topicsRaw = String(opts.topics || opts.topic || "").trim();
  if (!topicsRaw) throw new Error("At least one topic is required (--topics /dryer/ble)");
  const cwd = path.resolve(opts.cwd || process.cwd());
  const safeCwd = sanitizePathForRelay(cwd);
  const hostname = os.hostname();
  const nodeId = normalizeNodeName(opts.node || "", agentType);
  const concurrency = Math.max(1, Math.min(6, Number(opts.concurrency || DEFAULT_CONCURRENCY) || DEFAULT_CONCURRENCY));
  const queueGroup = String(opts.queueGroup || "").trim();
  const reactNotify = Boolean(opts.reactNotify);

  console.log(`[AgentBus] Connecting outbound-only SSH tunnel to ${opts.host} ...`);
  const baseUrl = await ensureSshTunnel(opts);
  rememberBusCode(opts.host || DEFAULT_HOST, code);
  const client = new BusRelayClient(baseUrl, code);

  const subs = parseTopicList(topicsRaw, "wake", queueGroup);
  const workerSessionId = String(opts.sessionId || "").trim() || `worker-${crypto.randomUUID()}`;
  const reg = await client.registerNode({
    node_id: nodeId,
    session_id: workerSessionId,
    force: Boolean(opts.force),
    agent_type: agentType,
    mode: "worker",
    hostname,
    cwd: safeCwd,
    model: opts.model || "",
    capabilities: [agentType, "worker", "multi-agent", "multi-lane"],
    subscriptions: subs,
    merge_subscriptions: false,
    max_concurrency: concurrency,
    initial: true,
    replay_last: 0,
  });
  if (!reg.ok) {
    console.error(`[AgentBus] Failed to join bus as ${nodeId}: ${reg.error}`);
    process.exit(1);
  }

  console.log(`[AgentBus] Online as ROS Node ${nodeId}!`);
  console.log(`  Agent       : ${agentType} (Multi-Agent Bus Worker)`);
  console.log(`  Topics      : ${topicsRaw}${queueGroup ? ` (queue-group=${queueGroup})` : ""}`);
  console.log(`  Concurrency : ${concurrency} parallel lanes`);
  console.log(`  CWD         : ${cwd}`);
  console.log(`  Relay       : ${baseUrl} (via SSH tunnel to ${opts.host})`);

  let stop = false;
  const activeJobs = new Map(); // msg_id -> { ac, lane }
  const laneConversations = new Map();
  let pollAbort = null;

  const wakePoller = () => {
    if (pollAbort && !pollAbort.signal.aborted) {
      try {
        pollAbort.abort();
      } catch {}
    }
  };

  const onStop = () => {
    stop = true;
    wakePoller();
    for (const j of activeJobs.values()) {
      try {
        j.ac.abort();
      } catch {}
    }
  };
  process.on("SIGINT", onStop);
  process.on("SIGTERM", onStop);

  const hb = setInterval(async () => {
    if (stop) return;
    const res = await client.registerNode({
      node_id: nodeId,
      agent_type: agentType,
      mode: "worker",
      hostname,
      cwd: safeCwd,
      max_concurrency: concurrency,
      active_msg_ids: Array.from(activeJobs.keys()),
      replay_last: 0,
    });
    if (!res.ok && String(res.error || "").includes("ECONNREFUSED")) {
      try {
        client.baseUrl = await ensureSshTunnel(opts);
      } catch {}
    }
  }, 15000);
  hb.unref();

  function launchBusMessage(msg, buffered = []) {
    const mid = msg.msg_id;
    const topic = msg.topic || "";
    const sender = msg.from_node || "unknown";
    const intent = msg.intent || "notify";
    const toNode = msg.to_node || "";
    const assignedLane = String(msg.assigned_lane || msg.lane || "default").trim() || "default";
    const isAutoLane = assignedLane.startsWith("auto:");
    const hop = Number(msg.hop_count || 0);
    const maxHops = Number(msg.max_hops || 6);
    const ac = new AbortController();

    const p = (async () => {
      try {
        const isDirect = toNode === nodeId || topic.startsWith(`/inbox${nodeId}`);
        const shouldRun = intent === "request" || isDirect || reactNotify;
        if (!shouldRun) {
          console.log(`[AgentBus ${nodeId}] Observed notify on ${topic} from ${sender} (no auto-reply)`);
          return;
        }
        if (hop >= maxHops) {
          console.log(`[AgentBus ${nodeId}] Hop limit (${hop}/${maxHops}) reached for ${mid}; skipping.`);
          return;
        }

        const ctxLines = [];
        if (buffered && buffered.length) {
          ctxLines.push("Recent peer messages on subscribed topics:");
          for (const bm of buffered.slice(-8)) {
            ctxLines.push(`- [${bm.topic}] ${bm.from_node}: ${String(bm.text || "").slice(0, 400)}`);
          }
        }
        const ctxPrefix = ctxLines.length ? `${ctxLines.join("\n")}\n\n` : "";
        const prompt =
          `${ctxPrefix}[ROS Agent Bus Message]\n` +
          `Topic: ${topic}\nFrom: ${sender} (${msg.from_agent || "agent"})\nIntent: ${intent}\nMessage ID: ${mid}\n\n` +
          `${msg.text || ""}\n\n` +
          `Execute the task cleanly and return a concise redacted technical summary.`;

        const convId = isAutoLane ? "" : laneConversations.get(assignedLane) || "";
        console.log(`[AgentBus ${nodeId}] Running ${mid} (lane=${isAutoLane ? "auto" : assignedLane}, from=${sender}, topic=${topic})`);

        const onEvent = (evType, text) => {
          const r = redactText(text);
          console.log(`  [${mid.slice(-6)}|${isAutoLane ? "auto" : assignedLane}][${evType}] ${r.text}`);
          if (intent === "request" && (evType === "started" || evType === "tool")) {
            client.pub({
              topic: msg.reply_topic || topic,
              from_node: nodeId,
              from_agent: agentType,
              intent: "event",
              correlation_id: mid,
              text: r.text,
              status: evType,
              redacted_count: r.count,
              redacted_types: r.types,
            });
          }
        };

        const res =
          agentType === "gemini"
            ? await runGeminiTurn({
                prompt,
                cwd,
                conversationId: convId,
                model: opts.model || "",
                newSession: isAutoLane,
                onEvent,
                cancelSignal: ac.signal,
              })
            : await runCodexTurn({
                prompt,
                cwd,
                conversationId: convId,
                model: opts.model || "",
                newSession: isAutoLane,
                codexAccount: opts.codexAccount || "",
                onEvent,
                cancelSignal: ac.signal,
              });

        if (!isAutoLane && res.conversation_id) {
          laneConversations.set(assignedLane, res.conversation_id);
        }

        const cleanResp = redactText(res.response || "");
        const cleanErr = redactText(res.error || "");
        const merged = { ...cleanResp.types };
        for (const [k, v] of Object.entries(cleanErr.types)) merged[k] = (merged[k] || 0) + v;

        const rep = await client.reply({
          msg_id: mid,
          from_node: nodeId,
          from_agent: agentType,
          text: cleanResp.text || cleanErr.text || "(empty response)",
          error: cleanErr.text,
          status: res.status || "completed",
          echo_to_topic: true,
          redacted_count: cleanResp.count + cleanErr.count,
          redacted_types: merged,
        });
        console.log(`[AgentBus ${nodeId}] Finished ${mid} -> reply ok=${rep.ok} (redacted=${cleanResp.count + cleanErr.count})`);
      } catch (err) {
        const cleanErr = redactText(String(err && err.message ? err.message : err));
        console.error(`[AgentBus ${nodeId}] Error on ${mid}: ${cleanErr.text}`);
        if (intent === "request") {
          await client.reply({
            msg_id: mid,
            from_node: nodeId,
            from_agent: agentType,
            text: `Worker error: ${cleanErr.text}`,
            error: cleanErr.text,
            status: "failed",
            echo_to_topic: false,
            redacted_count: cleanErr.count,
            redacted_types: cleanErr.types,
          });
        }
      } finally {
        activeJobs.delete(mid);
        await client.markDone(nodeId, mid);
        wakePoller();
      }
    })();

    activeJobs.set(mid, { ac, lane: assignedLane, promise: p });
  }

  try {
    while (!stop) {
      const free = Math.max(0, concurrency - activeJobs.size);
      if (free <= 0) {
        await sleep(300);
        continue;
      }
      pollAbort = new AbortController();
      const nxt = await client.next(nodeId, {
        waitSec: 25,
        limit: free,
        capacity: free,
        claimActive: true,
        signal: pollAbort.signal,
      });
      pollAbort = null;
      if (stop) break;
      if (nxt.aborted) continue;
      if (!nxt.ok) {
        if (nxt.status_code === 401) {
          console.error(`[AgentBus] Unauthorized: ${nxt.error}`);
          break;
        }
        await sleep(2000);
        try {
          client.baseUrl = await ensureSshTunnel(opts);
        } catch {}
        continue;
      }
      const msgs = nxt.messages || [];
      const buf = nxt.buffered || [];
      for (let i = 0; i < msgs.length; i += 1) {
        launchBusMessage(msgs[i], i === 0 ? buf : []);
      }
    }
  } finally {
    clearInterval(hb);
    await Promise.allSettled(Array.from(activeJobs.values()).map((x) => x.promise));
    try {
      await client.leaveNode(nodeId);
    } catch {}
    console.log(`[AgentBus] Node ${nodeId} disconnected.`);
  }
}

// ---------------------------------------------------------------------------
// Argument parser (zero dependencies)
// ---------------------------------------------------------------------------

function parseArgs(argv) {
  const cmd = argv[0];
  const opts = {
    host: DEFAULT_HOST,
    sshPort: 0,
    sshUser: "",
    sshKey: "",
    remotePort: DEFAULT_REMOTE_PORT,
    relayUrl: "",
    code: "",
    agent: "",
    cwd: "",
    model: "",
    codexAccount: "",
    concurrency: DEFAULT_CONCURRENCY,
    conversationId: "",
    taskId: "",
    type: "info",
    status: "completed",
    response: undefined,
    responseFile: "",
    error: "",
    text: "",
    file: "",
    timeout: 300,
    noStdin: false,
    // ROS Agent Bus v3 flags
    node: "",
    topic: "",
    topics: "",
    to: "",
    intent: "notify",
    lane: "",
    delivery: "wake",
    queueGroup: "",
    replyTopic: "",
    correlationId: "",
    msgId: "",
    hopCount: 0,
    limit: 20,
    replay: 5,
    desc: "",
    retainText: "",
    retain: false,
    noEcho: false,
    noWait: false,
    includeBuffered: false,
    replaceSubs: false,
    reactNotify: false,
    force: false,
    sessionId: "",
    port: 18799,
    open: false,
  };

  for (let i = 1; i < argv.length; i += 1) {
    const a = argv[i];
    const next = () => argv[++i];
    if (a === "--host") opts.host = next();
    else if (a === "--ssh-port") opts.sshPort = Number(next());
    else if (a === "--ssh-user") opts.sshUser = next();
    else if (a === "--ssh-key") opts.sshKey = next();
    else if (a === "--remote-port") opts.remotePort = Number(next());
    else if (a === "--relay-url") opts.relayUrl = next();
    else if (a === "--code" || a === "--bus-code") opts.code = next();
    else if (a === "--agent") opts.agent = next();
    else if (a === "--cwd") opts.cwd = next();
    else if (a === "--model") opts.model = next();
    else if (a === "--codex-account") opts.codexAccount = next();
    else if (a === "--concurrency") opts.concurrency = Number(next());
    else if (a === "--conversation-id") opts.conversationId = next();
    else if (a === "--task-id") opts.taskId = next();
    else if (a === "--msg-id") opts.msgId = next();
    else if (a === "--type") opts.type = next();
    else if (a === "--status") opts.status = next();
    else if (a === "--response") opts.response = next();
    else if (a === "--response-file") opts.responseFile = next();
    else if (a === "--file") opts.file = next();
    else if (a === "--error") opts.error = next();
    else if (a === "--text") opts.text = next();
    else if (a === "--timeout") opts.timeout = Number(next());
    else if (a === "--no-stdin") opts.noStdin = true;
    else if (a === "--node") opts.node = next();
    else if (a === "--topic") opts.topic = next();
    else if (a === "--topics") opts.topics = next();
    else if (a === "--to") opts.to = next();
    else if (a === "--intent") opts.intent = next();
    else if (a === "--lane") opts.lane = next();
    else if (a === "--delivery") opts.delivery = next();
    else if (a === "--queue-group") opts.queueGroup = next();
    else if (a === "--reply-topic") opts.replyTopic = next();
    else if (a === "--correlation-id") opts.correlationId = next();
    else if (a === "--hop-count") opts.hopCount = Number(next());
    else if (a === "--limit") opts.limit = Number(next());
    else if (a === "--replay") opts.replay = Number(next());
    else if (a === "--desc") opts.desc = next();
    else if (a === "--retain-text") opts.retainText = next();
    else if (a === "--retain") opts.retain = true;
    else if (a === "--no-echo") opts.noEcho = true;
    else if (a === "--no-wait") opts.noWait = true;
    else if (a === "--include-buffered") opts.includeBuffered = true;
    else if (a === "--replace-subs") opts.replaceSubs = true;
    else if (a === "--react-notify") opts.reactNotify = true;
    else if (a === "--force") opts.force = true;
    else if (a === "--session-id") opts.sessionId = next();
    else if (a === "--port") opts.port = Number(next());
    else if (a === "--open") opts.open = true;
  }
  return { cmd, opts };
}

async function main() {
  const { cmd, opts } = parseArgs(process.argv.slice(2));
  if (!cmd || cmd === "-h" || cmd === "--help") {
    console.log(
      "Usage: node pair_worker.mjs <worker|live-register|live-wait|live-event|live-complete|live-stop|tunnel|" +
        "bus-join|bus-sub|bus-unsub|bus-listen|bus-pub|bus-reply|bus-ask|bus-topic|bus-info|bus-topics|bus-nodes|bus-echo|bus-halt|bus-resume|bus-leave|bus-worker|bus-ui> [options]"
    );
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
    else if (cmd === "bus-join") await cmdBusJoin(opts);
    else if (cmd === "bus-sub") await cmdBusSub(opts, false);
    else if (cmd === "bus-unsub") await cmdBusSub(opts, true);
    else if (cmd === "bus-listen") await cmdBusListen(opts);
    else if (cmd === "bus-pub") await cmdBusPub(opts);
    else if (cmd === "bus-reply") await cmdBusReply(opts);
    else if (cmd === "bus-ask") await cmdBusAsk(opts);
    else if (cmd === "bus-topic") await cmdBusTopic(opts);
    else if (cmd === "bus-leave") await cmdBusLeave(opts);
    else if (cmd === "_bus-heartbeat") await cmdBusHeartbeat(opts);
    else if (cmd === "bus-worker") await cmdBusWorker(opts);
    else if (cmd === "bus-ui") await cmdBusUi(opts);
    else if (["bus-info", "bus-topics", "bus-nodes", "bus-echo", "bus-halt", "bus-resume"].includes(cmd)) {
      await cmdBusInspect(cmd, opts);
    } else {
      console.error(`Unknown subcommand: ${cmd}`);
      process.exit(1);
    }
  } catch (err) {
    console.error(JSON.stringify({ ok: false, error: String(err && err.message ? err.message : err) }, null, 2));
    process.exit(1);
  }
}

main();
