#!/usr/bin/env python3
"""
MCP Stdio Server for Claude PM -> Multi-Terminal Gemini & Codex Workers via Agent Pair Relay v2.
- Each Claude terminal gets its own MCP stdio process, so DEFAULT_PAIR_CODE is isolated per terminal.
- Also supports passing explicit pair_code on every tool call so one Claude terminal can manage
  multiple Gemini and/or Codex workers simultaneously.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DATA_DIR = os.environ.get(
    "PAIR_RELAY_DIR",
    os.path.expanduser("~/.local/share/agent-pair-relay"),
)
CONFIG_PATH = os.environ.get("PAIR_RELAY_CONFIG", os.path.join(DATA_DIR, "config.json"))
RELAY_URL = os.environ.get("PAIR_RELAY_URL", "http://127.0.0.1:18790").rstrip("/")

DEFAULT_PAIR_CODE = os.environ.get("PAIR_CODE", "").strip().upper()


def load_admin_token():
    if os.environ.get("PAIR_ADMIN_TOKEN"):
        return os.environ["PAIR_ADMIN_TOKEN"].strip()
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return str(json.load(f).get("admin_token", "")).strip()
    except Exception:
        return ""


def safe_int(val, default, lo=None, hi=None):
    try:
        v = int(val)
    except (TypeError, ValueError):
        v = default
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def normalize_code(raw):
    return str(raw or "").strip().upper()


def resolve_pair_code(args):
    code = normalize_code((args or {}).get("pair_code"))
    if code:
        return code
    return DEFAULT_PAIR_CODE


def api_call(method, path, body=None, timeout=45):
    token = load_admin_token()
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "AgentPair-Claude-MCP/2.0",
    }
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(RELAY_URL + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")[:400]
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
        return {"ok": False, "error": f"HTTP {e.code}: {raw}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def format_pairing_handoff(room):
    code = room.get("pair_code", "")
    host = room.get("relay_host", "YOUR_CLAUDE_SERVER_IP")
    ssh_port = room.get("ssh_port", 22)
    label = room.get("label", "")
    return {
        "pair_code": code,
        "claude_ip": host,
        "ssh_port": ssh_port,
        "label": label,
        "gemini_or_codex_prompt": f"连接 Claude 派单：IP {host}，配对码 {code}",
        "live_takeover_prompt": f"用当前会话接单连接 Claude：IP {host}，配对码 {code}",
    }


def handle_tool_call(name, args):
    global DEFAULT_PAIR_CODE
    args = args if isinstance(args, dict) else {}

    if name == "pair_create":
        label = str(args.get("label", "")).strip()
        expected = str(args.get("expected_worker", "")).strip().lower()
        ttl_hours = safe_int(args.get("ttl_hours", 72), 72, 1, 720)
        res = api_call(
            "POST",
            "/api/v2/rooms",
            {"label": label, "expected_worker": expected, "ttl_hours": ttl_hours},
        )
        if res.get("ok") and isinstance(res.get("room"), dict):
            code = res["room"]["pair_code"]
            if args.get("set_default", True):
                DEFAULT_PAIR_CODE = code
            res["default_bound_in_this_terminal"] = DEFAULT_PAIR_CODE
            res["handoff"] = format_pairing_handoff(res["room"])
        return res

    if name == "pair_bind":
        code = normalize_code(args.get("pair_code"))
        if not code:
            return {"ok": False, "error": "pair_code is required"}
        res = api_call("GET", f"/api/v2/rooms/{urllib.parse.quote(code)}/status")
        if res.get("ok"):
            DEFAULT_PAIR_CODE = code
            res["default_bound_in_this_terminal"] = DEFAULT_PAIR_CODE
        return res

    if name == "pair_list":
        res = api_call("GET", "/api/v2/rooms")
        if res.get("ok"):
            res["default_bound_in_this_terminal"] = DEFAULT_PAIR_CODE
        return res

    if name == "pair_status":
        code = resolve_pair_code(args)
        if not code:
            return {
                "ok": False,
                "error": "No pair_code provided and no default room bound in this terminal. Call pair_create or pair_bind first.",
            }
        res = api_call("GET", f"/api/v2/rooms/{urllib.parse.quote(code)}/status")
        if res.get("ok"):
            res["default_bound_in_this_terminal"] = DEFAULT_PAIR_CODE
        return res

    if name == "pair_send":
        code = resolve_pair_code(args)
        if not code:
            return {
                "ok": False,
                "error": "No pair_code provided and no default room bound in this terminal. Call pair_create or pair_bind first.",
            }
        prompt = str(args.get("prompt", "")).strip()
        if not prompt:
            return {"ok": False, "error": "prompt is required"}
        wait = bool(args.get("wait", True))
        timeout_sec = safe_int(args.get("timeout_sec", 180), 180, 5, 600)
        payload = {
            "prompt": prompt,
            "source": "claude_pm",
            "new_session": bool(args.get("new_session", False)),
            "model": str(args.get("model", "")).strip(),
            "cwd": str(args.get("cwd", "")).strip(),
        }
        sent = api_call("POST", f"/api/v2/rooms/{urllib.parse.quote(code)}/send", payload)
        if not sent.get("ok") or not wait:
            return sent

        tid = sent["task_id"]
        deadline = time.time() + timeout_sec
        last = None
        while time.time() < deadline:
            step_wait = min(25, max(1, int(deadline - time.time())))
            last = api_call(
                "GET",
                f"/api/v2/rooms/{urllib.parse.quote(code)}/task/{urllib.parse.quote(tid)}?wait={step_wait}",
                timeout=step_wait + 15,
            )
            if not last.get("ok"):
                return last
            task = last.get("task", {})
            if task.get("status") in ("completed", "failed", "cancelled"):
                return {
                    "ok": True,
                    "pair_code": code,
                    "task_id": tid,
                    "status": task.get("status"),
                    "conversation_id": task.get("conversation_id", ""),
                    "response": task.get("response", ""),
                    "error": task.get("error", ""),
                    "redacted_count": task.get("redacted_count", 0),
                    "redacted_types": task.get("redacted_types", {}),
                    "recent_events": (task.get("events") or [])[-8:],
                }
        task = (last or {}).get("task", {})
        return {
            "ok": True,
            "pair_code": code,
            "task_id": tid,
            "status": task.get("status", "running"),
            "timed_out_waiting": True,
            "worker_online": (last or {}).get("worker_online", sent.get("worker_online", False)),
            "recent_events": (task.get("events") or [])[-12:],
            "hint": "Task is still running on worker. Call pair_poll with this task_id and pair_code to continue waiting.",
        }

    if name == "pair_poll":
        code = resolve_pair_code(args)
        tid = str(args.get("task_id", "")).strip()
        if not code:
            return {"ok": False, "error": "pair_code required (or bind a default room first)"}
        if not tid:
            return {"ok": False, "error": "task_id is required"}
        wait_sec = safe_int(args.get("wait_sec", 15), 15, 0, 50)
        res = api_call(
            "GET",
            f"/api/v2/rooms/{urllib.parse.quote(code)}/task/{urllib.parse.quote(tid)}?wait={wait_sec}",
            timeout=wait_sec + 15,
        )
        if res.get("ok") and isinstance(res.get("task"), dict):
            task = res["task"]
            return {
                "ok": True,
                "pair_code": code,
                "task_id": tid,
                "status": task.get("status"),
                "worker_online": res.get("worker_online", False),
                "conversation_id": task.get("conversation_id", ""),
                "response": task.get("response", ""),
                "error": task.get("error", ""),
                "redacted_count": task.get("redacted_count", 0),
                "recent_events": (task.get("events") or [])[-12:],
            }
        return res

    if name == "pair_history":
        code = resolve_pair_code(args)
        if not code:
            return {"ok": False, "error": "pair_code required (or bind a default room first)"}
        limit = safe_int(args.get("limit", 10), 10, 1, 50)
        return api_call("GET", f"/api/v2/rooms/{urllib.parse.quote(code)}/history?limit={limit}")

    if name == "pair_cancel":
        code = resolve_pair_code(args)
        if not code:
            return {"ok": False, "error": "pair_code required (or bind a default room first)"}
        clear_queue = bool(args.get("clear_queue", False))
        return api_call(
            "POST",
            f"/api/v2/rooms/{urllib.parse.quote(code)}/cancel",
            {"clear_queue": clear_queue},
        )

    if name == "pair_new_session":
        code = resolve_pair_code(args)
        if not code:
            return {"ok": False, "error": "pair_code required (or bind a default room first)"}
        return api_call("POST", f"/api/v2/rooms/{urllib.parse.quote(code)}/new_session", {})

    if name == "pair_close":
        code = resolve_pair_code(args)
        if not code:
            return {"ok": False, "error": "pair_code required (or bind a default room first)"}
        res = api_call("POST", f"/api/v2/rooms/{urllib.parse.quote(code)}/close", {})
        if res.get("ok") and DEFAULT_PAIR_CODE == code:
            DEFAULT_PAIR_CODE = ""
        return res

    return {"ok": False, "error": f"Unknown tool: {name}"}


TOOLS = [
    {
        "name": "pair_create",
        "description": "Create a new isolated pairing room & pair code so a local Gemini or Codex terminal can connect to this Claude terminal. Automatically binds the new pair_code as this terminal's default.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "description": "Short human label for this paired worker."},
                "expected_worker": {"type": "string", "enum": ["", "gemini", "codex"], "description": "Optional hint for expected worker type."},
                "set_default": {"type": "boolean", "description": "Bind as default pair_code for this Claude terminal (default true)."},
            },
        },
    },
    {
        "name": "pair_bind",
        "description": "Bind an existing pair_code as this Claude terminal's default target room.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_code": {"type": "string", "description": "Room pair code (e.g. PAIR-XXXX-XXXX-XXXX)."},
            },
            "required": ["pair_code"],
        },
    },
    {
        "name": "pair_list",
        "description": "List all active pairing rooms with live worker online/busy state, worker_type (gemini/codex), worker_mode (worker/live), hostname, and cwd.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "pair_status",
        "description": "Check live status of the bound (or specified) paired Gemini/Codex worker.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_code": {"type": "string", "description": "Optional pair_code; defaults to this terminal's bound room."},
            },
        },
    },
    {
        "name": "pair_send",
        "description": "Dispatch a task instruction to the paired Gemini or Codex worker terminal. Outputs are mandatorily redacted locally before returning.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Clear, actionable task instruction for Gemini or Codex."},
                "pair_code": {"type": "string", "description": "Optional pair_code; defaults to this terminal's bound room."},
                "wait": {"type": "boolean", "description": "Wait for completion (default true)."},
                "timeout_sec": {"type": "integer", "description": "Max seconds to wait before returning task_id for polling (default 180, max 600)."},
                "new_session": {"type": "boolean", "description": "Start a fresh worker conversation instead of continuing the current one."},
                "model": {"type": "string", "description": "Optional model override for this turn."},
                "cwd": {"type": "string", "description": "Optional working directory override on the worker machine."},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "pair_poll",
        "description": "Poll a running task on the paired Gemini/Codex worker and view recent progress events.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID returned by pair_send."},
                "pair_code": {"type": "string", "description": "Optional pair_code; defaults to this terminal's bound room."},
                "wait_sec": {"type": "integer", "description": "Seconds to long-poll before returning (default 15, max 50)."},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "pair_history",
        "description": "Read recent shared conversation turns (both Claude PM dispatches and local user turns) in the paired room.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_code": {"type": "string", "description": "Optional pair_code; defaults to this terminal's bound room."},
                "limit": {"type": "integer", "description": "Max turns to return (default 10, max 50)."},
            },
        },
    },
    {
        "name": "pair_cancel",
        "description": "Cancel the currently running task on the paired worker (and optionally clear its pending queue).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_code": {"type": "string", "description": "Optional pair_code; defaults to this terminal's bound room."},
                "clear_queue": {"type": "boolean", "description": "Also cancel queued pending tasks in this room."},
            },
        },
    },
    {
        "name": "pair_new_session",
        "description": "Reset the paired Gemini/Codex worker's conversation so the next task starts with a clean context.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_code": {"type": "string", "description": "Optional pair_code; defaults to this terminal's bound room."},
            },
        },
    },
    {
        "name": "pair_close",
        "description": "Close and unpair a room when finished with this paired terminal.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_code": {"type": "string", "description": "Optional pair_code; defaults to this terminal's bound room."},
            },
        },
    },
]


def send_rpc(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            method = req.get("method", "")
            params = req.get("params") or {}

            if method == "initialize":
                send_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "agent-pair", "version": "2.0.0"},
                        },
                    }
                )
            elif method in ("notifications/initialized", "notifications/cancelled"):
                continue
            elif method == "ping":
                send_rpc({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                send_rpc({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
            elif method == "tools/call":
                tool_name = params.get("name", "")
                tool_args = params.get("arguments") or {}
                try:
                    result = handle_tool_call(tool_name, tool_args)
                except Exception as e:
                    result = {"ok": False, "error": f"Tool execution error: {e}"}
                send_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(result, ensure_ascii=False, indent=2),
                                }
                            ],
                            "isError": not bool(result.get("ok", False)),
                        },
                    }
                )
            elif req_id is not None:
                send_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                )
        except Exception as e:
            if req_id is not None:
                send_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32603, "message": str(e)},
                    }
                )


if __name__ == "__main__":
    main()
