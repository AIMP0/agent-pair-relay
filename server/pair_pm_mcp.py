#!/usr/bin/env python3
"""
MCP Stdio Server for Claude PM -> Multi-Terminal Gemini & Codex Workers via Agent Pair Relay v2.
- Each Claude terminal gets its own MCP stdio process, so `DEFAULT_PAIR_CODE` is isolated per terminal.
- Also supports passing explicit `pair_code` on every tool call so one Claude terminal can manage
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
DEFAULT_BUS_NODE_ID = os.environ.get("BUS_NODE_ID", "").strip()


def resolve_bus_node_id(args):
    nid = str((args or {}).get("node_id") or "").strip()
    if nid:
        return nid if nid.startswith("/") else "/" + nid
    if DEFAULT_BUS_NODE_ID:
        return DEFAULT_BUS_NODE_ID if DEFAULT_BUS_NODE_ID.startswith("/") else "/" + DEFAULT_BUS_NODE_ID
    return "/claude/pm"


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
    global DEFAULT_PAIR_CODE, DEFAULT_BUS_NODE_ID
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
            "lane": str(args.get("lane", "")).strip()[:48],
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
                    "lane": task.get("lane", ""),
                    "assigned_lane": task.get("assigned_lane", ""),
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
            "lane": task.get("lane", ""),
            "assigned_lane": task.get("assigned_lane", ""),
            "status": task.get("status", "running"),
            "timed_out_waiting": True,
            "worker_online": (last or {}).get("worker_online", sent.get("worker_online", False)),
            "recent_events": (task.get("events") or [])[-12:],
            "hint": "Task is still running on worker. Call pair_poll with this task_id and pair_code to continue waiting.",
        }

    if name == "pair_send_batch":
        code = resolve_pair_code(args)
        if not code:
            return {
                "ok": False,
                "error": "No pair_code provided and no default room bound in this terminal. Call pair_create or pair_bind first.",
            }
        items = args.get("tasks")
        if not isinstance(items, list) or not items:
            return {"ok": False, "error": "tasks must be a non-empty array of {prompt, ...}"}
        if len(items) > 12:
            return {"ok": False, "error": "tasks batch size max is 12"}
        wait = bool(args.get("wait", True))
        timeout_sec = safe_int(args.get("timeout_sec", 240), 240, 5, 600)
        sent_ids = []
        dispatched = []
        for idx, item in enumerate(items):
            if isinstance(item, str):
                item = {"prompt": item}
            if not isinstance(item, dict) or not str(item.get("prompt", "")).strip():
                return {"ok": False, "error": f"tasks[{idx}].prompt is required"}
            payload = {
                "prompt": str(item.get("prompt", "")).strip(),
                "source": "claude_pm",
                "lane": str(item.get("lane", "")).strip()[:48],
                "new_session": bool(item.get("new_session", False)),
                "model": str(item.get("model", "")).strip(),
                "cwd": str(item.get("cwd", "")).strip(),
            }
            sent = api_call("POST", f"/api/v2/rooms/{urllib.parse.quote(code)}/send", payload)
            if not sent.get("ok"):
                return {"ok": False, "error": sent.get("error", "send failed"), "dispatched": dispatched}
            sent_ids.append(sent["task_id"])
            dispatched.append({"task_id": sent["task_id"], "lane": sent.get("lane", "")})

        if not wait:
            return {
                "ok": True,
                "pair_code": code,
                "task_ids": sent_ids,
                "dispatched": dispatched,
            }

        deadline = time.time() + timeout_sec
        last = None
        ids_q = urllib.parse.quote(",".join(sent_ids))
        while time.time() < deadline:
            step_wait = min(25, max(1, int(deadline - time.time())))
            last = api_call(
                "GET",
                f"/api/v2/rooms/{urllib.parse.quote(code)}/tasks?ids={ids_q}&mode=all&wait={step_wait}",
                timeout=step_wait + 15,
            )
            if not last.get("ok"):
                return last
            if last.get("all_done"):
                break
        tasks_out = []
        for t in (last or {}).get("tasks", []):
            tasks_out.append(
                {
                    "task_id": t.get("task_id"),
                    "lane": t.get("lane", ""),
                    "assigned_lane": t.get("assigned_lane", ""),
                    "status": t.get("status"),
                    "conversation_id": t.get("conversation_id", ""),
                    "response": t.get("response", ""),
                    "error": t.get("error", ""),
                    "redacted_count": t.get("redacted_count", 0),
                    "recent_events": (t.get("events") or [])[-6:],
                }
            )
        return {
            "ok": True,
            "pair_code": code,
            "task_ids": sent_ids,
            "all_done": bool((last or {}).get("all_done", False)),
            "timed_out_waiting": not bool((last or {}).get("all_done", False)),
            "done_count": (last or {}).get("done_count", 0),
            "running_count": (last or {}).get("running_count", 0),
            "pending_count": (last or {}).get("pending_count", 0),
            "worker_online": (last or {}).get("worker_online", False),
            "tasks": tasks_out,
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
                "lane": task.get("lane", ""),
                "assigned_lane": task.get("assigned_lane", ""),
                "status": task.get("status"),
                "worker_online": res.get("worker_online", False),
                "conversation_id": task.get("conversation_id", ""),
                "response": task.get("response", ""),
                "error": task.get("error", ""),
                "redacted_count": task.get("redacted_count", 0),
                "recent_events": (task.get("events") or [])[-12:],
            }
        return res

    if name == "pair_poll_many":
        code = resolve_pair_code(args)
        if not code:
            return {"ok": False, "error": "pair_code required (or bind a default room first)"}
        raw_ids = args.get("task_ids")
        ids = []
        if isinstance(raw_ids, list):
            ids = [str(x).strip() for x in raw_ids if str(x).strip()]
        elif isinstance(raw_ids, str) and raw_ids.strip():
            ids = [x.strip() for x in raw_ids.split(",") if x.strip()]
        wait_sec = safe_int(args.get("wait_sec", 20), 20, 0, 50)
        mode = str(args.get("mode", "all")).strip().lower()
        if mode not in ("any", "all"):
            mode = "all"
        q = {"wait": str(wait_sec), "mode": mode}
        if ids:
            q["ids"] = ",".join(ids)
        qs = urllib.parse.urlencode(q)
        res = api_call(
            "GET",
            f"/api/v2/rooms/{urllib.parse.quote(code)}/tasks?{qs}",
            timeout=wait_sec + 15,
        )
        if res.get("ok") and isinstance(res.get("tasks"), list):
            tasks_out = []
            for t in res["tasks"]:
                tasks_out.append(
                    {
                        "task_id": t.get("task_id"),
                        "lane": t.get("lane", ""),
                        "assigned_lane": t.get("assigned_lane", ""),
                        "status": t.get("status"),
                        "conversation_id": t.get("conversation_id", ""),
                        "response": t.get("response", ""),
                        "error": t.get("error", ""),
                        "redacted_count": t.get("redacted_count", 0),
                        "recent_events": (t.get("events") or [])[-8:],
                    }
                )
            res["tasks"] = tasks_out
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
        task_id = str(args.get("task_id", "")).strip()
        lane = str(args.get("lane", "")).strip()
        return api_call(
            "POST",
            f"/api/v2/rooms/{urllib.parse.quote(code)}/cancel",
            {"clear_queue": clear_queue, "task_id": task_id, "lane": lane},
        )

    if name == "pair_new_session":
        code = resolve_pair_code(args)
        if not code:
            return {"ok": False, "error": "pair_code required (or bind a default room first)"}
        lane = str(args.get("lane", "")).strip()[:48]
        return api_call("POST", f"/api/v2/rooms/{urllib.parse.quote(code)}/new_session", {"lane": lane})

    if name == "pair_close":
        code = resolve_pair_code(args)
        if not code:
            return {"ok": False, "error": "pair_code required (or bind a default room first)"}
        res = api_call("POST", f"/api/v2/rooms/{urllib.parse.quote(code)}/close", {})
        if res.get("ok") and DEFAULT_PAIR_CODE == code:
            DEFAULT_PAIR_CODE = ""
        return res

    # ------------------------------------------------------------------
    # ROS-Style Distributed Topic Bus Tools (v3)
    # ------------------------------------------------------------------

    if name == "bus_info":
        res = api_call("GET", "/api/v3/bus/info")
        if res.get("ok"):
            res["default_node_id"] = resolve_bus_node_id(args)
        return res

    if name == "bus_topic_create":
        topic = str(args.get("topic", "")).strip()
        if not topic:
            return {"ok": False, "error": "topic is required (e.g. /dryer/ble)"}
        nid = resolve_bus_node_id(args)
        DEFAULT_BUS_NODE_ID = nid
        # Ensure this Claude node is registered & subscribed to the topic
        api_call(
            "POST",
            "/api/v3/bus/nodes/register",
            {
                "node_id": nid,
                "agent_type": "claude",
                "mode": "live",
                "hostname": os.uname().nodename if hasattr(os, "uname") else "claude-host",
                "cwd": os.getcwd(),
                "capabilities": ["pm", "review", "architecture", "topic-host"],
                "topics": [{"topic": topic, "delivery": "wake", "queue_group": ""}],
                "merge_subscriptions": True,
                "replay_last": 0,
            },
        )
        res = api_call(
            "POST",
            "/api/v3/bus/topics",
            {
                "topic": topic,
                "description": str(args.get("description", "")).strip(),
                "created_by": nid,
                "retained_text": str(args.get("retained_text", "")).strip(),
                "subscribe_creator": True,
            },
        )
        if res.get("ok"):
            res["default_node_id"] = nid
        return res

    if name == "bus_join":
        nid = resolve_bus_node_id(args)
        DEFAULT_BUS_NODE_ID = nid
        raw_topics = args.get("topics") or []
        if isinstance(raw_topics, str):
            raw_topics = [x.strip() for x in raw_topics.split(",") if x.strip()]
        delivery = str(args.get("delivery", "wake")).strip().lower()
        qg = str(args.get("queue_group", "")).strip()
        subs = []
        for t in raw_topics:
            if isinstance(t, dict):
                subs.append(t)
            elif str(t).strip():
                subs.append({"topic": str(t).strip(), "delivery": delivery, "queue_group": qg})
        res = api_call(
            "POST",
            "/api/v3/bus/nodes/register",
            {
                "node_id": nid,
                "agent_type": str(args.get("agent_type", "claude")).strip().lower() or "claude",
                "mode": str(args.get("mode", "live")).strip().lower() or "live",
                "hostname": os.uname().nodename if hasattr(os, "uname") else "claude-host",
                "cwd": str(args.get("cwd") or os.getcwd()),
                "capabilities": args.get("capabilities") or ["pm", "review", "code"],
                "subscriptions": subs,
                "merge_subscriptions": bool(args.get("merge_subscriptions", True)),
                "replay_last": safe_int(args.get("replay_last", 5), 5, 0, 50),
            },
        )
        if res.get("ok"):
            res["default_node_id"] = nid
        return res

    if name == "bus_sub":
        nid = resolve_bus_node_id(args)
        raw_topics = args.get("topics") or []
        if isinstance(raw_topics, str):
            raw_topics = [x.strip() for x in raw_topics.split(",") if x.strip()]
        delivery = str(args.get("delivery", "wake")).strip().lower()
        qg = str(args.get("queue_group", "")).strip()
        add = [
            t if isinstance(t, dict) else {"topic": str(t).strip(), "delivery": delivery, "queue_group": qg}
            for t in raw_topics
            if (isinstance(t, dict) or str(t).strip())
        ]
        return api_call("POST", "/api/v3/bus/nodes/sub", {"node_id": nid, "add": add})

    if name == "bus_unsub":
        nid = resolve_bus_node_id(args)
        raw_topics = args.get("topics") or []
        if isinstance(raw_topics, str):
            raw_topics = [x.strip() for x in raw_topics.split(",") if x.strip()]
        return api_call("POST", "/api/v3/bus/nodes/sub", {"node_id": nid, "remove": raw_topics})

    if name == "bus_pub":
        nid = resolve_bus_node_id(args)
        topic = str(args.get("topic", "")).strip()
        to_node = str(args.get("to_node", "")).strip()
        text = str(args.get("text", "")).strip()
        if not text:
            return {"ok": False, "error": "text is required"}
        if not topic and not to_node:
            return {"ok": False, "error": "topic or to_node is required"}
        return api_call(
            "POST",
            "/api/v3/bus/pub",
            {
                "topic": topic,
                "to_node": to_node,
                "from_node": nid,
                "from_agent": "claude",
                "intent": str(args.get("intent", "notify")).strip().lower() or "notify",
                "reply_topic": str(args.get("reply_topic", "")).strip(),
                "correlation_id": str(args.get("correlation_id", "")).strip(),
                "lane": str(args.get("lane", "")).strip(),
                "hop_count": safe_int(args.get("hop_count", 0), 0, 0, 50),
                "retain": bool(args.get("retain", False)),
                "text": text,
                "data": args.get("data") if isinstance(args.get("data"), dict) else {},
            },
        )

    if name == "bus_request":
        nid = resolve_bus_node_id(args)
        topic = str(args.get("topic", "")).strip()
        to_node = str(args.get("to_node", "")).strip()
        text = str(args.get("text", "")).strip()
        if not text:
            return {"ok": False, "error": "text is required"}
        if not topic and not to_node:
            return {"ok": False, "error": "topic or to_node is required"}
        wait = bool(args.get("wait", True))
        timeout_sec = safe_int(args.get("timeout_sec", 180), 180, 5, 600)
        sent = api_call(
            "POST",
            "/api/v3/bus/pub",
            {
                "topic": topic,
                "to_node": to_node,
                "from_node": nid,
                "from_agent": "claude",
                "intent": "request",
                "lane": str(args.get("lane", "")).strip(),
                "hop_count": safe_int(args.get("hop_count", 0), 0, 0, 50),
                "text": text,
                "data": args.get("data") if isinstance(args.get("data"), dict) else {},
            },
        )
        if not sent.get("ok") or not wait:
            return sent
        mid = sent["msg_id"]
        deadline = time.time() + timeout_sec
        last = None
        while time.time() < deadline:
            step = min(25, max(1, int(deadline - time.time())))
            last = api_call(
                "GET",
                f"/api/v3/bus/request/{urllib.parse.quote(mid)}?wait={step}",
                timeout=step + 15,
            )
            if not last.get("ok"):
                return last
            req = last.get("request") or {}
            if req.get("replies") or req.get("status") in ("completed", "failed", "cancelled"):
                return {
                    "ok": True,
                    "msg_id": mid,
                    "topic": sent.get("topic"),
                    "status": req.get("status"),
                    "replies": req.get("replies", []),
                    "events": (req.get("events") or [])[-10:],
                }
        req = (last or {}).get("request") or {}
        return {
            "ok": True,
            "msg_id": mid,
            "topic": sent.get("topic"),
            "status": req.get("status", "pending"),
            "timed_out_waiting": True,
            "replies": req.get("replies", []),
            "events": (req.get("events") or [])[-10:],
            "hint": "Still running on subscriber node(s). Use bus_poll or background `pair-pm bus listen` to be woken automatically when replies arrive.",
        }

    if name == "bus_reply":
        nid = resolve_bus_node_id(args)
        text = str(args.get("text", "")).strip()
        if not text:
            return {"ok": False, "error": "text is required"}
        return api_call(
            "POST",
            "/api/v3/bus/reply",
            {
                "msg_id": str(args.get("msg_id", "")).strip(),
                "topic": str(args.get("topic", "")).strip(),
                "to_node": str(args.get("to_node", "")).strip(),
                "from_node": nid,
                "from_agent": "claude",
                "text": text,
                "status": str(args.get("status", "completed")).strip(),
                "echo_to_topic": bool(args.get("echo_to_topic", True)),
            },
        )

    if name == "bus_poll":
        nid = resolve_bus_node_id(args)
        wait_sec = safe_int(args.get("wait_sec", 15), 15, 0, 50)
        limit = safe_int(args.get("limit", 10), 10, 1, 20)
        inc_buf = "1" if args.get("include_buffered", True) else "0"
        q = urllib.parse.urlencode(
            {"node_id": nid, "wait": str(wait_sec), "limit": str(limit), "include_buffered": inc_buf}
        )
        return api_call("GET", f"/api/v3/bus/next?{q}", timeout=wait_sec + 15)

    if name == "bus_topics":
        return api_call("GET", "/api/v3/bus/topics")

    if name == "bus_nodes":
        return api_call("GET", "/api/v3/bus/nodes")

    if name == "bus_echo":
        topic = str(args.get("topic", "/**")).strip() or "/**"
        limit = safe_int(args.get("limit", 20), 20, 1, 100)
        q = urllib.parse.urlencode({"topic": topic, "limit": str(limit)})
        return api_call("GET", f"/api/v3/bus/echo?{q}")

    if name == "bus_halt":
        nid = resolve_bus_node_id(args)
        return api_call(
            "POST",
            "/api/v3/bus/halt",
            {"reason": str(args.get("reason", "Manual halt")).strip(), "from_node": nid},
        )

    if name == "bus_resume":
        nid = resolve_bus_node_id(args)
        return api_call("POST", "/api/v3/bus/resume", {"from_node": nid})

    return {"ok": False, "error": f"Unknown tool: {name}"}


TOOLS = [
    {
        "name": "pair_create",
        "description": "Create a new isolated pairing room & pair code so a local Gemini or Codex terminal can connect to this Claude terminal. Automatically binds the new pair_code as this terminal's default.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "description": "Short human label for this paired worker (e.g. 'sim-frontend', 'abot-codex')."},
                "expected_worker": {"type": "string", "enum": ["", "gemini", "codex"], "description": "Optional hint for expected worker type."},
                "set_default": {"type": "boolean", "description": "Bind as default pair_code for this Claude terminal (default true)."},
            },
        },
    },
    {
        "name": "pair_bind",
        "description": "Bind an existing pair_code as this Claude terminal's default target room (useful after restarting Claude or switching rooms).",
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
        "description": "Dispatch a task instruction to the paired Gemini or Codex worker terminal. Supports single-room parallelism when worker concurrency > 1 (set wait=false or use pair_send_batch). Outputs are redacted locally before returning.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Clear, actionable task instruction for Gemini or Codex."},
                "pair_code": {"type": "string", "description": "Optional pair_code; defaults to this terminal's bound room."},
                "lane": {"type": "string", "description": "Optional lane name (e.g. 'frontend', 'backend', 'docs'). Tasks in the same lane serialize and share one conversation context; different lanes run in parallel. If omitted, runs on 'default' when idle or auto-parallelizes in a fresh isolated session when busy."},
                "wait": {"type": "boolean", "description": "Wait for completion (default true). Set false to dispatch parallel tasks without blocking."},
                "timeout_sec": {"type": "integer", "description": "Max seconds to wait before returning task_id for polling (default 180, max 600)."},
                "new_session": {"type": "boolean", "description": "Start a fresh worker conversation instead of continuing the current one."},
                "model": {"type": "string", "description": "Optional model override for this turn."},
                "cwd": {"type": "string", "description": "Optional working directory override on the worker machine."},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "pair_send_batch",
        "description": "Dispatch multiple parallel tasks into a single paired room in one call (worker runs up to max_concurrency simultaneously with isolated sessions/lanes) and optionally wait for all to complete.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "description": "List of tasks to enqueue concurrently (1..12 items).",
                    "items": {
                        "type": "object",
                        "properties": {
                            "prompt": {"type": "string"},
                            "lane": {"type": "string"},
                            "new_session": {"type": "boolean"},
                            "model": {"type": "string"},
                            "cwd": {"type": "string"},
                        },
                        "required": ["prompt"],
                    },
                },
                "pair_code": {"type": "string", "description": "Optional pair_code; defaults to this terminal's bound room."},
                "wait": {"type": "boolean", "description": "Wait until all tasks in the batch finish (default true)."},
                "timeout_sec": {"type": "integer", "description": "Max seconds to wait for the full batch (default 240, max 600)."},
            },
            "required": ["tasks"],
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
        "name": "pair_poll_many",
        "description": "Poll multiple parallel tasks (or all running/queued tasks if task_ids omitted) in one room.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of task IDs to wait on; if omitted, returns all active/queued (or recent) tasks.",
                },
                "pair_code": {"type": "string", "description": "Optional pair_code; defaults to this terminal's bound room."},
                "wait_sec": {"type": "integer", "description": "Seconds to long-poll (default 20, max 50)."},
                "mode": {"type": "string", "enum": ["all", "any"], "description": "'all' waits until all listed tasks finish; 'any' returns as soon as any task finishes (default 'all')."},
            },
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
        "description": "Cancel a specific task_id, a lane, or all currently running tasks on the paired worker (and optionally clear its pending queue).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_code": {"type": "string", "description": "Optional pair_code; defaults to this terminal's bound room."},
                "task_id": {"type": "string", "description": "Optional specific task_id (running or queued) to cancel."},
                "lane": {"type": "string", "description": "Optional lane name to cancel active (and with clear_queue, queued) tasks in."},
                "clear_queue": {"type": "boolean", "description": "Also cancel queued pending tasks in this room."},
            },
        },
    },
    {
        "name": "pair_new_session",
        "description": "Reset the paired Gemini/Codex worker's conversation (all lanes, or one specific lane) so the next task starts with a clean context.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_code": {"type": "string", "description": "Optional pair_code; defaults to this terminal's bound room."},
                "lane": {"type": "string", "description": "Optional lane name to reset; omit to reset all lanes and primary session."},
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
    # ROS-Style Distributed Topic Bus Tools (v3)
    {
        "name": "bus_info",
        "description": "Get ROS-style Agent Bus Master info (Claude IP, SSH port, persistent bus_code, all active topics and online Claude/Gemini/Codex nodes).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "bus_topic_create",
        "description": "Create/define a shared ROS-style topic (e.g. '/dryer/ble') so Claude, Gemini, and Codex can all subscribe and communicate bidirectionally on that topic. Auto-registers and subscribes this Claude terminal and returns copyable join prompts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Topic name, e.g. '/dryer/ble' or '/project/frontend'."},
                "description": {"type": "string", "description": "Topic purpose / collaboration brief."},
                "retained_text": {"type": "string", "description": "Optional latched/retained initial brief that newly joining Gemini/Codex nodes receive immediately."},
                "node_id": {"type": "string", "description": "Optional Claude node name (default '/claude/pm')."},
            },
            "required": ["topic"],
        },
    },
    {
        "name": "bus_join",
        "description": "Register this Claude terminal as a Node on the ROS Agent Bus and subscribe to one or more topics (supports wildcards like '/dryer/*' and '/dryer/**').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {"type": "string", "description": "Node name, e.g. '/claude/pm' or '/claude/reviewer'."},
                "topics": {"type": "array", "items": {"type": "string"}, "description": "Topics or patterns to subscribe to."},
                "delivery": {"type": "string", "enum": ["wake", "buffer"], "description": "'wake' wakes on arrival (default), 'buffer' silently queues."},
                "queue_group": {"type": "string", "description": "Optional competing-consumer group name."},
                "replay_last": {"type": "integer", "description": "Replay last N recent messages from subscribed topics (default 5)."},
            },
        },
    },
    {
        "name": "bus_sub",
        "description": "Subscribe this Claude node to additional topics (supports wildcards like '/dryer/*').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topics": {"type": "array", "items": {"type": "string"}},
                "delivery": {"type": "string", "enum": ["wake", "buffer"]},
                "queue_group": {"type": "string"},
                "node_id": {"type": "string"},
            },
            "required": ["topics"],
        },
    },
    {
        "name": "bus_unsub",
        "description": "Unsubscribe this Claude node from topics.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topics": {"type": "array", "items": {"type": "string"}},
                "node_id": {"type": "string"},
            },
            "required": ["topics"],
        },
    },
    {
        "name": "bus_pub",
        "description": "Publish a message/notification onto a topic (or direct to a node via to_node). Everyone subscribed to the topic receives it; setting to_node wakes that target node and buffers peers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Target topic, e.g. '/dryer/ble'. Optional if to_node is provided."},
                "text": {"type": "string", "description": "Message body."},
                "intent": {"type": "string", "enum": ["notify", "request", "reply", "event"], "description": "'notify' (default, no reply forced), 'request' (expects reply), 'reply', or 'event'."},
                "to_node": {"type": "string", "description": "Optional @target node (e.g. '/gemini/ui' or '/codex/fw')."},
                "lane": {"type": "string", "description": "Optional concurrency lane for multi-agent workers."},
                "retain": {"type": "boolean", "description": "Latch/retain this message as the topic's latest brief."},
                "node_id": {"type": "string"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "bus_request",
        "description": "Publish a request/task onto a topic (or directly to a node) and optionally wait for reply(ies) from Gemini/Codex subscribers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Topic to dispatch on, e.g. '/dryer/ble'."},
                "to_node": {"type": "string", "description": "Optional specific target node, e.g. '/gemini/ui'."},
                "text": {"type": "string", "description": "Task or question text."},
                "lane": {"type": "string", "description": "Optional lane for multi-agent parallel execution."},
                "wait": {"type": "boolean", "description": "Wait for a reply (default true). Set false for async fan-out."},
                "timeout_sec": {"type": "integer", "description": "Wait timeout in seconds (default 180, max 600)."},
                "node_id": {"type": "string"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "bus_reply",
        "description": "Reply to a message/request received from Gemini or Codex (auto-routes to reply_topic, increments loop-guard hop_count, and optionally mirrors to the shared topic).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "msg_id": {"type": "string", "description": "Original message ID to reply to."},
                "text": {"type": "string", "description": "Reply text."},
                "topic": {"type": "string", "description": "Optional override reply topic."},
                "echo_to_topic": {"type": "boolean", "description": "Mirror completion summary to original shared topic (default true)."},
                "status": {"type": "string", "enum": ["completed", "failed"]},
                "node_id": {"type": "string"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "bus_poll",
        "description": "Long-poll incoming wake/buffered messages from Gemini/Codex for this Claude node. For zero-token persistent wakeup, prefer running `pair-pm bus listen --node <node_id> --timeout 0` as a background Bash task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "wait_sec": {"type": "integer", "description": "Long-poll seconds (0..50, default 15)."},
                "limit": {"type": "integer", "description": "Max wake messages to pull (default 10)."},
                "include_buffered": {"type": "boolean", "description": "Also drain buffered peer messages (default true)."},
                "node_id": {"type": "string"},
            },
        },
    },
    {
        "name": "bus_topics",
        "description": "List all ROS Bus topics with descriptions, message counts, and online subscribers (like `rostopic list`).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "bus_nodes",
        "description": "List all registered Claude/Gemini/Codex nodes, their online status, subscriptions, and concurrency slots (like `rosnode list`).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "bus_echo",
        "description": "Inspect recent messages on a topic or wildcard pattern (like `rostopic echo /dryer/*`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Topic or wildcard pattern (default '/**')."},
                "limit": {"type": "integer", "description": "Max messages to show (default 20, max 100)."},
            },
        },
    },
    {
        "name": "bus_halt",
        "description": "Emergency loop-breaker: immediately halt all wake deliveries across the entire Agent Bus.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "Reason for halting."},
            },
        },
    },
    {
        "name": "bus_resume",
        "description": "Resume Agent Bus message delivery after a halt.",
        "inputSchema": {"type": "object", "properties": {}},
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
                            "serverInfo": {"name": "agent-pair", "version": "3.0.0"},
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
