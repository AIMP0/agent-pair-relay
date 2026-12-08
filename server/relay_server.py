#!/usr/bin/env python3
"""
Agent Pair Relay Hub v2 (Multi-Room, Pure Python 3 Stdlib)
- Binds strictly to 127.0.0.1:18790 (exposed externally ONLY via outbound SSH tunnel)
- Supports N Claude PM terminals <-> M Gemini/Codex Worker terminals via Pair Codes
- Each pair_code isolates its own room (worker state, task queue, history, controls)
"""

import hmac
import http.server
import json
import os
import secrets
import signal
import socketserver
import sys
import threading
import time
import urllib.parse

HOST = os.environ.get("PAIR_RELAY_HOST", "127.0.0.1")
PORT = int(os.environ.get("PAIR_RELAY_PORT", "18790"))
DATA_DIR = os.environ.get(
    "PAIR_RELAY_DIR",
    os.path.expanduser("~/.local/share/agent-pair-relay"),
)
CONFIG_PATH = os.environ.get("PAIR_RELAY_CONFIG", os.path.join(DATA_DIR, "config.json"))
STATE_PATH = os.environ.get("PAIR_RELAY_STATE", os.path.join(DATA_DIR, "state.json"))

PUBLIC_HOST = os.environ.get("PAIR_PUBLIC_HOST", "YOUR_CLAUDE_SERVER_IP")
SSH_PORT = int(os.environ.get("PAIR_SSH_PORT", "22"))
SSH_USER = os.environ.get("PAIR_SSH_USER", os.environ.get("USER", "ubuntu"))

WORKER_ONLINE_TTL = 40
DEFAULT_ROOM_TTL_HOURS = 72
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

LOCK = threading.Lock()
WAKE_WORKER = threading.Condition(LOCK)
WAKE_TASK = threading.Condition(LOCK)


def ensure_config():
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    else:
        cfg = {
            "admin_token": secrets.token_hex(24),
            "public_host": PUBLIC_HOST,
            "ssh_port": SSH_PORT,
            "ssh_user": SSH_USER,
            "relay_port": PORT,
            "created_at": int(time.time()),
        }
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONFIG_PATH)
    if not cfg.get("admin_token"):
        cfg["admin_token"] = secrets.token_hex(24)
    return cfg


CFG = ensure_config()
ADMIN_TOKEN = os.environ.get("PAIR_ADMIN_TOKEN") or CFG["admin_token"]

ROOMS = {}


def generate_pair_code():
    def chunk(n):
        return "".join(secrets.choice(ALPHABET) for _ in range(n))

    for _ in range(32):
        code = f"PAIR-{chunk(4)}-{chunk(4)}-{chunk(4)}"
        if code not in ROOMS:
            return code
    return f"PAIR-{secrets.token_hex(6).upper()}"


def normalize_pair_code(raw):
    return str(raw or "").strip().upper()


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


def safe_float(val, default, lo=None, hi=None):
    try:
        v = float(val)
    except (TypeError, ValueError):
        v = default
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def new_room_dict(pair_code, label="", expected_worker="", ttl_hours=DEFAULT_ROOM_TTL_HOURS):
    now = int(time.time())
    return {
        "pair_code": pair_code,
        "label": str(label or "").strip()[:80],
        "expected_worker": str(expected_worker or "").strip().lower()[:32],
        "created_at": now,
        "updated_at": now,
        "expires_at": now + int(ttl_hours * 3600),
        "closed": False,
        "worker": {
            "worker_id": "",
            "worker_type": "",
            "worker_mode": "",
            "hostname": "",
            "cwd": "",
            "model": "",
            "online": False,
            "busy": False,
            "current_task_id": "",
            "conversation_id": "",
            "last_seen": 0.0,
            "total_redacted": 0,
        },
        "tasks": {},
        "queue": [],
        "history": [],
        "control": {
            "cancel_task_id": "",
            "reset_session_nonce": 0,
        },
    }


def is_room_worker_online(room):
    w = room.get("worker", {})
    if not w.get("worker_id"):
        return False
    return (time.time() - float(w.get("last_seen", 0.0))) < WORKER_ONLINE_TTL


def prune_expired_rooms_locked():
    now = int(time.time())
    to_remove = []
    for code, room in ROOMS.items():
        if room.get("closed") and (now - room.get("updated_at", now)) > 3600:
            to_remove.append(code)
        elif not is_room_worker_online(room) and now > room.get("expires_at", now + 1):
            to_remove.append(code)
    for code in to_remove:
        ROOMS.pop(code, None)


def save_state_snapshot():
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        rooms_out = {}
        for code, room in ROOMS.items():
            if room.get("closed"):
                continue
            all_tids = sorted(room["tasks"].keys())
            keep_ids = set(all_tids[-50:]) | set(room["queue"])
            kept_tasks = {tid: room["tasks"][tid] for tid in all_tids if tid in keep_ids}
            rooms_out[code] = {
                "pair_code": room["pair_code"],
                "label": room["label"],
                "expected_worker": room["expected_worker"],
                "created_at": room["created_at"],
                "updated_at": room["updated_at"],
                "expires_at": room["expires_at"],
                "closed": False,
                "worker": {
                    "worker_id": room["worker"].get("worker_id", ""),
                    "worker_type": room["worker"].get("worker_type", ""),
                    "worker_mode": room["worker"].get("worker_mode", ""),
                    "hostname": room["worker"].get("hostname", ""),
                    "cwd": room["worker"].get("cwd", ""),
                    "model": room["worker"].get("model", ""),
                    "online": False,
                    "busy": False,
                    "current_task_id": "",
                    "conversation_id": room["worker"].get("conversation_id", ""),
                    "last_seen": room["worker"].get("last_seen", 0.0),
                    "total_redacted": room["worker"].get("total_redacted", 0),
                },
                "tasks": kept_tasks,
                "queue": list(room["queue"]),
                "history": room["history"][-100:],
                "control": dict(room["control"]),
            }
        snap = {"version": 2, "saved_at": int(time.time()), "rooms": rooms_out}
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, STATE_PATH)
    except Exception:
        pass


def load_state_snapshot():
    try:
        if not os.path.exists(STATE_PATH):
            return
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            snap = json.load(f)
        raw_rooms = snap.get("rooms", {})
        if not isinstance(raw_rooms, dict):
            return
        now = int(time.time())
        for code, r in raw_rooms.items():
            if not isinstance(r, dict) or r.get("closed"):
                continue
            room = new_room_dict(code, r.get("label", ""), r.get("expected_worker", ""))
            room["created_at"] = safe_int(r.get("created_at"), now)
            room["updated_at"] = safe_int(r.get("updated_at"), now)
            room["expires_at"] = safe_int(r.get("expires_at"), now + DEFAULT_ROOM_TTL_HOURS * 3600)
            if isinstance(r.get("worker"), dict):
                room["worker"].update(r["worker"])
                room["worker"]["online"] = False
                room["worker"]["busy"] = False
                room["worker"]["current_task_id"] = ""
            if isinstance(r.get("tasks"), dict):
                for tid, t in r["tasks"].items():
                    if isinstance(t, dict):
                        if t.get("status") == "running":
                            t["status"] = "failed"
                            t["error"] = "Relay server restarted while task was running"
                            t["updated_at"] = now
                        room["tasks"][tid] = t
            if isinstance(r.get("queue"), list):
                room["queue"] = [
                    tid
                    for tid in r["queue"]
                    if tid in room["tasks"] and room["tasks"][tid].get("status") == "pending"
                ]
            if isinstance(r.get("history"), list):
                room["history"] = r["history"][-100:]
            if isinstance(r.get("control"), dict):
                room["control"]["reset_session_nonce"] = safe_int(
                    r["control"].get("reset_session_nonce"), 0, 0
                )
            ROOMS[code] = room
    except Exception:
        pass


load_state_snapshot()


def room_summary(room):
    w = dict(room["worker"])
    w["online"] = is_room_worker_online(room)
    if not w["online"]:
        w["busy"] = False
    return {
        "pair_code": room["pair_code"],
        "label": room["label"],
        "expected_worker": room["expected_worker"],
        "created_at": room["created_at"],
        "updated_at": room["updated_at"],
        "expires_at": room["expires_at"],
        "closed": room["closed"],
        "relay_host": CFG.get("public_host", PUBLIC_HOST),
        "ssh_port": CFG.get("ssh_port", SSH_PORT),
        "ssh_user": CFG.get("ssh_user", SSH_USER),
        "relay_port": CFG.get("relay_port", PORT),
        "worker": w,
        "queue_length": len(room["queue"]),
        "history_count": len(room["history"]),
    }


def append_room_history(room, entry):
    room["history"].append(entry)
    if len(room["history"]) > 100:
        room["history"] = room["history"][-100:]
    room["updated_at"] = int(time.time())
    save_state_snapshot()


def find_room_by_pair_code_locked(provided_code):
    norm = normalize_pair_code(provided_code)
    if not norm:
        return None
    for code, room in ROOMS.items():
        if hmac.compare_digest(code, norm):
            return room
    return None


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class RelayHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass

    def _read_json(self):
        length = safe_int(self.headers.get("Content-Length", "0"), 0, 0, 8 * 1024 * 1024)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _require_admin(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), ADMIN_TOKEN):
            return True
        self._send_json({"ok": False, "error": "Unauthorized (admin token required)"}, status=401)
        return False

    def _extract_pair_code(self, body=None):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Pair "):
            return normalize_pair_code(auth[5:])
        hdr = self.headers.get("X-Pair-Code", "")
        if hdr:
            return normalize_pair_code(hdr)
        if isinstance(body, dict) and body.get("pair_code"):
            return normalize_pair_code(body.get("pair_code"))
        return ""

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/health":
            with LOCK:
                prune_expired_rooms_locked()
                active = sum(1 for r in ROOMS.values() if not r["closed"])
                online = sum(1 for r in ROOMS.values() if not r["closed"] and is_room_worker_online(r))
            self._send_json(
                {
                    "ok": True,
                    "service": "agent-pair-relay",
                    "version": 2,
                    "active_rooms": active,
                    "online_workers": online,
                }
            )
            return

        if path == "/api/v2/worker/next":
            code = self._extract_pair_code()
            wait_sec = safe_float((qs.get("wait") or ["25"])[0], 25.0, 0.0, 55.0)
            worker_id = (qs.get("worker_id") or [""])[0].strip()
            deadline = time.time() + wait_sec

            with LOCK:
                room = find_room_by_pair_code_locked(code)
                if not room:
                    self._send_json({"ok": False, "error": "Invalid pair_code"}, status=401)
                    return

                while True:
                    now = time.time()
                    if worker_id and (
                        not room["worker"]["worker_id"]
                        or room["worker"]["worker_id"] == worker_id
                    ):
                        room["worker"]["last_seen"] = now
                        room["worker"]["online"] = True

                    if room["closed"]:
                        self._send_json({"ok": True, "room_closed": True, "task": None})
                        return

                    if room["control"]["cancel_task_id"]:
                        cid = room["control"]["cancel_task_id"]
                        room["control"]["cancel_task_id"] = ""
                        self._send_json({"ok": True, "control": {"cancel_task_id": cid}, "task": None})
                        return

                    if room["queue"]:
                        tid = room["queue"].pop(0)
                        task = room["tasks"].get(tid)
                        if task and task.get("status") == "pending":
                            task["status"] = "running"
                            task["updated_at"] = int(now)
                            room["worker"]["busy"] = True
                            room["worker"]["current_task_id"] = tid
                            room["updated_at"] = int(now)
                            save_state_snapshot()
                            WAKE_TASK.notify_all()
                            self._send_json(
                                {
                                    "ok": True,
                                    "task": task,
                                    "reset_session_nonce": room["control"]["reset_session_nonce"],
                                }
                            )
                            return

                    remaining = deadline - time.time()
                    if remaining <= 0:
                        self._send_json(
                            {
                                "ok": True,
                                "task": None,
                                "reset_session_nonce": room["control"]["reset_session_nonce"],
                            }
                        )
                        return
                    WAKE_WORKER.wait(timeout=min(remaining, 10.0))

        if path == "/api/v2/rooms":
            if not self._require_admin():
                return
            with LOCK:
                prune_expired_rooms_locked()
                rooms_list = [
                    room_summary(r)
                    for r in sorted(ROOMS.values(), key=lambda x: x["updated_at"], reverse=True)
                    if not r["closed"]
                ]
            self._send_json({"ok": True, "rooms": rooms_list})
            return

        parts = [p for p in path.split("/") if p]
        if len(parts) >= 4 and parts[0] == "api" and parts[1] == "v2" and parts[2] == "rooms":
            if not self._require_admin():
                return
            code = normalize_pair_code(urllib.parse.unquote(parts[3]))
            action = parts[4] if len(parts) >= 5 else "status"

            if action == "status":
                with LOCK:
                    room = find_room_by_pair_code_locked(code)
                    if not room:
                        self._send_json({"ok": False, "error": "Room not found"}, status=404)
                        return
                    summary = room_summary(room)
                self._send_json({"ok": True, "room": summary})
                return

            if action == "history":
                limit = safe_int((qs.get("limit") or ["15"])[0], 15, 1, 100)
                with LOCK:
                    room = find_room_by_pair_code_locked(code)
                    if not room:
                        self._send_json({"ok": False, "error": "Room not found"}, status=404)
                        return
                    hist = list(room["history"][-limit:])
                self._send_json({"ok": True, "pair_code": code, "history": hist})
                return

            if action == "task" and len(parts) >= 6:
                tid = parts[5]
                wait_sec = safe_float((qs.get("wait") or ["0"])[0], 0.0, 0.0, 55.0)
                deadline = time.time() + wait_sec
                with LOCK:
                    room = find_room_by_pair_code_locked(code)
                    if not room:
                        self._send_json({"ok": False, "error": "Room not found"}, status=404)
                        return
                    while True:
                        task = room["tasks"].get(tid)
                        if not task:
                            self._send_json({"ok": False, "error": "Task not found"}, status=404)
                            return
                        if task["status"] in ("completed", "failed", "cancelled"):
                            self._send_json({"ok": True, "task": dict(task), "worker_online": is_room_worker_online(room)})
                            return
                        remaining = deadline - time.time()
                        if remaining <= 0:
                            self._send_json({"ok": True, "task": dict(task), "worker_online": is_room_worker_online(room)})
                            return
                        WAKE_TASK.wait(timeout=min(remaining, 10.0))

        self._send_json({"ok": False, "error": "Not found"}, status=404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        body = self._read_json()

        if path == "/api/v2/worker/register":
            code = self._extract_pair_code(body)
            with LOCK:
                room = find_room_by_pair_code_locked(code)
                if not room or room["closed"]:
                    self._send_json({"ok": False, "error": "Invalid or closed pair_code"}, status=401)
                    return
                now = time.time()
                w = room["worker"]
                w["worker_id"] = str(body.get("worker_id") or w["worker_id"] or f"w_{secrets.token_hex(3)}")[:64]
                if body.get("worker_type"):
                    w["worker_type"] = str(body["worker_type"]).strip().lower()[:32]
                if body.get("worker_mode"):
                    w["worker_mode"] = str(body["worker_mode"]).strip().lower()[:32]
                if body.get("hostname"):
                    w["hostname"] = str(body["hostname"]).strip()[:64]
                if body.get("cwd") is not None:
                    w["cwd"] = str(body["cwd"]).strip()[:260]
                if body.get("model") is not None:
                    w["model"] = str(body["model"]).strip()[:64]
                if body.get("conversation_id") is not None:
                    w["conversation_id"] = str(body["conversation_id"]).strip()[:128]
                if "busy" in body:
                    w["busy"] = bool(body["busy"])
                if "current_task_id" in body:
                    w["current_task_id"] = str(body["current_task_id"]).strip()[:64]
                w["online"] = True
                w["last_seen"] = now
                room["updated_at"] = int(now)
                room["expires_at"] = max(room["expires_at"], int(now) + DEFAULT_ROOM_TTL_HOURS * 3600)
                save_state_snapshot()
                WAKE_TASK.notify_all()
                summary = room_summary(room)
            self._send_json({"ok": True, "room": summary})
            return

        if path == "/api/v2/worker/disconnect":
            code = self._extract_pair_code(body)
            with LOCK:
                room = find_room_by_pair_code_locked(code)
                if not room:
                    self._send_json({"ok": False, "error": "Invalid pair_code"}, status=401)
                    return
                room["worker"]["online"] = False
                room["worker"]["busy"] = False
                room["worker"]["last_seen"] = 0.0
                room["updated_at"] = int(time.time())
                save_state_snapshot()
                WAKE_TASK.notify_all()
            self._send_json({"ok": True})
            return

        if path == "/api/v2/worker/event":
            code = self._extract_pair_code(body)
            task_id = str(body.get("task_id", "")).strip()
            ev_type = str(body.get("type", "")).strip().lower()
            with LOCK:
                room = find_room_by_pair_code_locked(code)
                if not room:
                    self._send_json({"ok": False, "error": "Invalid pair_code"}, status=401)
                    return
                t = room["tasks"].get(task_id)
                if not t:
                    self._send_json({"ok": False, "error": "Task not found"}, status=404)
                    return
                now = int(time.time())
                room["worker"]["last_seen"] = time.time()
                room["worker"]["online"] = True
                t["updated_at"] = now
                if body.get("conversation_id"):
                    t["conversation_id"] = str(body["conversation_id"])[:128]
                    room["worker"]["conversation_id"] = t["conversation_id"]

                if ev_type in ("started", "delta", "tool", "info"):
                    t["events"].append(
                        {"ts": now, "type": ev_type, "text": str(body.get("text", ""))[:4000]}
                    )
                    if len(t["events"]) > 300:
                        t["events"] = t["events"][-300:]
                elif ev_type in ("completed", "failed", "cancelled"):
                    t["status"] = ev_type
                    t["response"] = str(body.get("response", t["response"]))
                    t["error"] = str(body.get("error", ""))
                    t["redacted_count"] = safe_int(body.get("redacted_count", 0), 0, 0)
                    t["redacted_types"] = (
                        body.get("redacted_types", {})
                        if isinstance(body.get("redacted_types"), dict)
                        else {}
                    )
                    room["worker"]["busy"] = False
                    room["worker"]["current_task_id"] = ""
                    room["worker"]["total_redacted"] += t["redacted_count"]
                    append_room_history(
                        room,
                        {
                            "ts": now,
                            "source": t["source"],
                            "task_id": task_id,
                            "worker_type": room["worker"].get("worker_type", ""),
                            "conversation_id": t["conversation_id"],
                            "prompt": t["prompt"],
                            "response": t["response"],
                            "status": t["status"],
                            "error": t["error"],
                            "redacted_count": t["redacted_count"],
                            "redacted_types": t["redacted_types"],
                        },
                    )
                WAKE_TASK.notify_all()
            self._send_json({"ok": True})
            return

        if path == "/api/v2/worker/local_turn":
            code = self._extract_pair_code(body)
            with LOCK:
                room = find_room_by_pair_code_locked(code)
                if not room or room["closed"]:
                    self._send_json({"ok": False, "error": "Invalid or closed pair_code"}, status=401)
                    return
                now = int(time.time())
                room["worker"]["last_seen"] = time.time()
                if body.get("conversation_id"):
                    room["worker"]["conversation_id"] = str(body["conversation_id"])[:128]
                redacted_count = safe_int(body.get("redacted_count", 0), 0, 0)
                room["worker"]["total_redacted"] += redacted_count
                append_room_history(
                    room,
                    {
                        "ts": now,
                        "source": "local_user",
                        "task_id": f"local_{now}",
                        "worker_type": room["worker"].get("worker_type", ""),
                        "conversation_id": str(body.get("conversation_id", ""))[:128],
                        "prompt": str(body.get("prompt", "")),
                        "response": str(body.get("response", "")),
                        "status": str(body.get("status", "completed")),
                        "error": str(body.get("error", "")),
                        "redacted_count": redacted_count,
                        "redacted_types": body.get("redacted_types", {})
                        if isinstance(body.get("redacted_types"), dict)
                        else {},
                    },
                )
            self._send_json({"ok": True})
            return

        if path == "/api/v2/rooms":
            if not self._require_admin():
                return
            label = str(body.get("label", "")).strip()
            expected_worker = str(body.get("expected_worker", "")).strip().lower()
            ttl_hours = safe_int(body.get("ttl_hours", DEFAULT_ROOM_TTL_HOURS), DEFAULT_ROOM_TTL_HOURS, 1, 720)
            with LOCK:
                prune_expired_rooms_locked()
                code = generate_pair_code()
                room = new_room_dict(code, label=label, expected_worker=expected_worker, ttl_hours=ttl_hours)
                ROOMS[code] = room
                save_state_snapshot()
                summary = room_summary(room)
            self._send_json({"ok": True, "room": summary})
            return

        parts = [p for p in path.split("/") if p]
        if len(parts) >= 5 and parts[0] == "api" and parts[1] == "v2" and parts[2] == "rooms":
            if not self._require_admin():
                return
            code = normalize_pair_code(urllib.parse.unquote(parts[3]))
            action = parts[4]

            if action == "send":
                prompt = str(body.get("prompt", "")).strip()
                if not prompt:
                    self._send_json({"ok": False, "error": "prompt required"}, status=400)
                    return
                with LOCK:
                    room = find_room_by_pair_code_locked(code)
                    if not room or room["closed"]:
                        self._send_json({"ok": False, "error": "Room not found or closed"}, status=404)
                        return
                    online = is_room_worker_online(room)
                    now = int(time.time())
                    tid = f"t_{now}_{secrets.token_hex(3)}"
                    t = {
                        "task_id": tid,
                        "pair_code": room["pair_code"],
                        "source": str(body.get("source", "claude_pm"))[:32],
                        "prompt": prompt,
                        "new_session": bool(body.get("new_session", False)),
                        "model": str(body.get("model", "")).strip()[:64],
                        "cwd": str(body.get("cwd", "")).strip()[:260],
                        "status": "pending",
                        "conversation_id": "",
                        "response": "",
                        "error": "",
                        "events": [],
                        "redacted_count": 0,
                        "redacted_types": {},
                        "created_at": now,
                        "updated_at": now,
                    }
                    room["tasks"][tid] = t
                    room["queue"].append(tid)
                    room["updated_at"] = now
                    if len(room["tasks"]) > 150:
                        old_ids = sorted(room["tasks"].keys())[:-80]
                        for oid in old_ids:
                            if room["tasks"][oid]["status"] in ("completed", "failed", "cancelled"):
                                room["tasks"].pop(oid, None)
                    save_state_snapshot()
                    WAKE_WORKER.notify_all()
                self._send_json({"ok": True, "pair_code": code, "task_id": tid, "worker_online": online})
                return

            if action == "cancel":
                with LOCK:
                    room = find_room_by_pair_code_locked(code)
                    if not room:
                        self._send_json({"ok": False, "error": "Room not found"}, status=404)
                        return
                    cur = room["worker"]["current_task_id"]
                    if cur:
                        room["control"]["cancel_task_id"] = cur
                        WAKE_WORKER.notify_all()
                    if body.get("clear_queue"):
                        for tid in room["queue"]:
                            if tid in room["tasks"]:
                                room["tasks"][tid]["status"] = "cancelled"
                        room["queue"].clear()
                        save_state_snapshot()
                        WAKE_TASK.notify_all()
                self._send_json({"ok": True, "pair_code": code, "cancelling_task_id": cur})
                return

            if action == "new_session":
                with LOCK:
                    room = find_room_by_pair_code_locked(code)
                    if not room:
                        self._send_json({"ok": False, "error": "Room not found"}, status=404)
                        return
                    room["control"]["reset_session_nonce"] += 1
                    room["worker"]["conversation_id"] = ""
                    nonce = room["control"]["reset_session_nonce"]
                    save_state_snapshot()
                    WAKE_WORKER.notify_all()
                self._send_json({"ok": True, "pair_code": code, "reset_session_nonce": nonce})
                return

            if action == "close":
                with LOCK:
                    room = find_room_by_pair_code_locked(code)
                    if not room:
                        self._send_json({"ok": False, "error": "Room not found"}, status=404)
                        return
                    room["closed"] = True
                    room["updated_at"] = int(time.time())
                    save_state_snapshot()
                    WAKE_WORKER.notify_all()
                    WAKE_TASK.notify_all()
                self._send_json({"ok": True, "pair_code": code, "closed": True})
                return

        self._send_json({"ok": False, "error": "Not found"}, status=404)

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        parts = [p for p in path.split("/") if p]
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "v2" and parts[2] == "rooms":
            if not self._require_admin():
                return
            code = normalize_pair_code(urllib.parse.unquote(parts[3]))
            with LOCK:
                room = find_room_by_pair_code_locked(code)
                if not room:
                    self._send_json({"ok": False, "error": "Room not found"}, status=404)
                    return
                room["closed"] = True
                room["updated_at"] = int(time.time())
                save_state_snapshot()
                WAKE_WORKER.notify_all()
                WAKE_TASK.notify_all()
            self._send_json({"ok": True, "pair_code": code, "closed": True})
            return
        self._send_json({"ok": False, "error": "Not found"}, status=404)


def handle_sig(signum, frame):
    save_state_snapshot()
    sys.exit(0)


def main():
    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)
    server = ThreadedHTTPServer((HOST, PORT), RelayHandler)
    print(f"[agent-pair-relay v2] listening on http://{HOST}:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
