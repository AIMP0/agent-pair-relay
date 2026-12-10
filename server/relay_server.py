#!/usr/bin/env python3
"""
Agent Pair Relay Hub v2 (Multi-Room, Pure Python 3 Stdlib)
- Binds strictly to 127.0.0.1:18790 (exposed externally ONLY via SSH tunnel)
- Supports N Claude PM terminals <-> M Gemini/Codex Worker terminals via Pair Codes
- Each pair_code isolates its own room (worker state, task queue, history, controls)
- Zero external dependencies; supports v2 rooms + v3 ROS Topic Bus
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

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
from bus_engine import AgentBusEngine  # noqa: E402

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


def _generate_code_with_prefix(prefix):
    def chunk(n):
        return "".join(secrets.choice(ALPHABET) for _ in range(n))
    return f"{prefix}-{chunk(4)}-{chunk(4)}-{chunk(4)}"


def ensure_config():
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    dirty = False
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    else:
        cfg = {
            "admin_token": secrets.token_hex(24),
            "bus_join_code": _generate_code_with_prefix("BUS"),
            "public_host": PUBLIC_HOST,
            "ssh_port": SSH_PORT,
            "ssh_user": SSH_USER,
            "relay_port": PORT,
            "created_at": int(time.time()),
        }
        dirty = True
    if not cfg.get("admin_token"):
        cfg["admin_token"] = secrets.token_hex(24)
        dirty = True
    if not cfg.get("bus_join_code"):
        cfg["bus_join_code"] = _generate_code_with_prefix("BUS")
        dirty = True
    if dirty:
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, CONFIG_PATH)
    return cfg


CFG = ensure_config()
ADMIN_TOKEN = os.environ.get("PAIR_ADMIN_TOKEN") or CFG["admin_token"]
BUS_STATE_PATH = os.environ.get("PAIR_BUS_STATE", os.path.join(DATA_DIR, "bus_state.json"))

ROOMS = {}  # pair_code -> room dict


def is_active_room_code(provided_code):
    with LOCK:
        r = find_room_by_pair_code_locked(provided_code)
        return bool(r and not r.get("closed"))


BUS = AgentBusEngine(BUS_STATE_PATH, lambda: CFG, room_validator=is_active_room_code)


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
            "worker_type": "",   # gemini | codex
            "worker_mode": "",   # worker | live
            "hostname": "",
            "cwd": "",
            "model": "",
            "online": False,
            "busy": False,
            "max_concurrency": 1,
            "active_count": 0,
            "active_task_ids": [],
            "active_lanes": {},
            "current_task_id": "",
            "conversation_id": "",
            "lane_conversations": {},
            "last_seen": 0.0,
            "total_redacted": 0,
        },
        "tasks": {},
        "queue": [],
        "history": [],
        "control": {
            "cancel_task_id": "",
            "cancel_task_ids": [],
            "reset_session_nonce": 0,
            "reset_lanes": {},
        },
        "_poll_seq": 0,
    }


def _sync_worker_activity(room):
    w = room["worker"]
    active = [
        tid
        for tid in w.get("active_task_ids", [])
        if tid in room["tasks"] and room["tasks"][tid].get("status") == "running"
    ]
    w["active_task_ids"] = active
    lanes = w.get("active_lanes") if isinstance(w.get("active_lanes"), dict) else {}
    w["active_lanes"] = {tid: lanes.get(tid, room["tasks"][tid].get("assigned_lane") or "default") for tid in active}
    w["active_count"] = len(active)
    w["busy"] = len(active) > 0
    w["current_task_id"] = active[-1] if active else ""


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
                    "max_concurrency": safe_int(room["worker"].get("max_concurrency", 1), 1, 1, 8),
                    "active_count": 0,
                    "active_task_ids": [],
                    "active_lanes": {},
                    "current_task_id": "",
                    "conversation_id": room["worker"].get("conversation_id", ""),
                    "lane_conversations": dict(room["worker"].get("lane_conversations") or {}),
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
                room["worker"]["max_concurrency"] = safe_int(room["worker"].get("max_concurrency", 1), 1, 1, 8)
                room["worker"]["active_count"] = 0
                room["worker"]["active_task_ids"] = []
                room["worker"]["active_lanes"] = {}
                room["worker"]["current_task_id"] = ""
                if not isinstance(room["worker"].get("lane_conversations"), dict):
                    room["worker"]["lane_conversations"] = {}
            if isinstance(r.get("tasks"), dict):
                for tid, t in r["tasks"].items():
                    if isinstance(t, dict):
                        if t.get("status") == "running":
                            t["status"] = "failed"
                            t["error"] = "Relay server restarted while task was running"
                            t["updated_at"] = now
                        t.setdefault("lane", "")
                        t.setdefault("assigned_lane", "")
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
                if isinstance(r["control"].get("reset_lanes"), dict):
                    room["control"]["reset_lanes"] = {
                        str(k): safe_int(v, 0, 0) for k, v in r["control"]["reset_lanes"].items()
                    }
            ROOMS[code] = room
    except Exception:
        pass


load_state_snapshot()


def room_summary(room):
    _sync_worker_activity(room)
    w = dict(room["worker"])
    w["active_task_ids"] = list(room["worker"].get("active_task_ids", []))
    w["active_lanes"] = dict(room["worker"].get("active_lanes", {}))
    w["lane_conversations"] = dict(room["worker"].get("lane_conversations", {}))
    w["online"] = is_room_worker_online(room)
    if not w["online"]:
        w["busy"] = False
        w["active_count"] = 0
        w["active_task_ids"] = []
        w["active_lanes"] = {}
        w["current_task_id"] = ""
    running_tasks = []
    for tid in w["active_task_ids"]:
        t = room["tasks"].get(tid)
        if t:
            running_tasks.append(
                {
                    "task_id": tid,
                    "lane": t.get("lane", ""),
                    "assigned_lane": t.get("assigned_lane", ""),
                    "updated_at": t.get("updated_at", 0),
                }
            )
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
        "running_tasks": running_tasks,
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
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return True
        except OSError:
            return False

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
            health = {
                "ok": True,
                "service": "agent-pair-relay",
                "version": 3,
                "features": [
                    "single_room_concurrency",
                    "lanes",
                    "batch_poll",
                    "ros_topic_bus",
                    "bidirectional",
                    "queue_groups",
                    "loop_guard",
                ],
                "active_rooms": active,
                "online_workers": online,
            }
            health.update(BUS.stats())
            self._send_json(health)
            return

        if path.startswith("/api/v3/bus/"):
            BUS.handle_get(self, path, qs)
            return

        # Worker long-poll endpoint
        if path == "/api/v2/worker/next":
            code = self._extract_pair_code()
            wait_sec = safe_float((qs.get("wait") or ["25"])[0], 25.0, 0.0, 55.0)
            worker_id = (qs.get("worker_id") or [""])[0].strip()
            has_capacity_param = "capacity" in qs
            requested_capacity = safe_int((qs.get("capacity") or ["0"])[0], 0, 0, 16) if has_capacity_param else None
            deadline = time.time() + wait_sec

            with LOCK:
                room = find_room_by_pair_code_locked(code)
                if not room:
                    self._send_json({"ok": False, "error": "Invalid pair_code"}, status=401)
                    return

                # Supersede any stale/aborted long-poll from this worker so a dead socket can never steal tasks or cancels
                room["_poll_seq"] = int(room.get("_poll_seq", 0)) + 1
                my_poll_seq = room["_poll_seq"]
                WAKE_WORKER.notify_all()

                while True:
                    if my_poll_seq != room.get("_poll_seq"):
                        self._send_json({"ok": True, "superseded": True, "task": None})
                        return

                    now = time.time()
                    w = room["worker"]
                    if worker_id and (not w["worker_id"] or w["worker_id"] == worker_id):
                        w["last_seen"] = now
                        w["online"] = True

                    if room["closed"]:
                        self._send_json({"ok": True, "room_closed": True, "task": None})
                        return

                    # Check cancel signals (supports both single legacy and multi-task cancel)
                    pending_cancels = list(room["control"].get("cancel_task_ids") or [])
                    if room["control"].get("cancel_task_id"):
                        cid0 = room["control"]["cancel_task_id"]
                        if cid0 not in pending_cancels:
                            pending_cancels.insert(0, cid0)
                    if pending_cancels:
                        room["control"]["cancel_task_id"] = ""
                        room["control"]["cancel_task_ids"] = []
                        sent_ok = self._send_json(
                            {
                                "ok": True,
                                "control": {
                                    "cancel_task_id": pending_cancels[0],
                                    "cancel_task_ids": pending_cancels,
                                },
                                "task": None,
                                "reset_session_nonce": room["control"]["reset_session_nonce"],
                                "reset_lanes": dict(room["control"].get("reset_lanes") or {}),
                            }
                        )
                        if not sent_ok:
                            # Put back unsent cancels so the live poller receives them
                            for cid in pending_cancels:
                                if cid not in room["control"]["cancel_task_ids"]:
                                    room["control"]["cancel_task_ids"].append(cid)
                            room["control"]["cancel_task_id"] = pending_cancels[0]
                            WAKE_WORKER.notify_all()
                        return

                    _sync_worker_activity(room)
                    max_c = safe_int(w.get("max_concurrency", 1), 1, 1, 8)
                    server_free = max(0, max_c - len(w["active_task_ids"]))
                    avail = min(server_free, requested_capacity) if has_capacity_param else server_free

                    # Dispatch next eligible queued task respecting per-lane serialization
                    if avail > 0 and room["queue"]:
                        busy_lanes = set(w["active_lanes"].values())
                        chosen_idx = None
                        chosen_lane = ""
                        i = 0
                        while i < len(room["queue"]):
                            tid = room["queue"][i]
                            task = room["tasks"].get(tid)
                            if not task or task.get("status") != "pending":
                                room["queue"].pop(i)
                                continue
                            req_lane = str(task.get("lane", "")).strip()
                            if req_lane:
                                if req_lane in busy_lanes:
                                    i += 1
                                    continue
                                chosen_idx = i
                                chosen_lane = req_lane
                                break
                            # Auto lane: reuse "default" if idle and not forced new_session; else run in parallel slot
                            if "default" not in busy_lanes and not task.get("new_session"):
                                chosen_lane = "default"
                            else:
                                chosen_lane = f"auto:{tid}"
                            chosen_idx = i
                            break

                        if chosen_idx is not None:
                            tid = room["queue"].pop(chosen_idx)
                            task = room["tasks"][tid]
                            task["status"] = "running"
                            task["assigned_lane"] = chosen_lane
                            task["updated_at"] = int(now)
                            if tid not in w["active_task_ids"]:
                                w["active_task_ids"].append(tid)
                            w["active_lanes"][tid] = chosen_lane
                            _sync_worker_activity(room)
                            room["updated_at"] = int(now)
                            save_state_snapshot()
                            WAKE_TASK.notify_all()
                            sent_ok = self._send_json(
                                {
                                    "ok": True,
                                    "task": task,
                                    "reset_session_nonce": room["control"]["reset_session_nonce"],
                                    "reset_lanes": dict(room["control"].get("reset_lanes") or {}),
                                }
                            )
                            if not sent_ok:
                                task["status"] = "pending"
                                task["assigned_lane"] = ""
                                if tid in w["active_task_ids"]:
                                    w["active_task_ids"].remove(tid)
                                w["active_lanes"].pop(tid, None)
                                _sync_worker_activity(room)
                                room["queue"].insert(0, tid)
                                save_state_snapshot()
                                WAKE_WORKER.notify_all()
                            return

                    remaining = deadline - time.time()
                    if remaining <= 0:
                        self._send_json(
                            {
                                "ok": True,
                                "task": None,
                                "reset_session_nonce": room["control"]["reset_session_nonce"],
                                "reset_lanes": dict(room["control"].get("reset_lanes") or {}),
                            }
                        )
                        return
                    WAKE_WORKER.wait(timeout=min(remaining, 10.0))

        # PM endpoints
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
        # /api/v2/rooms/<pair_code>/status|history|task/<task_id>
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

            if action == "tasks":
                raw_ids = (qs.get("ids") or [""])[0].strip()
                target_ids = [x.strip() for x in raw_ids.split(",") if x.strip()] if raw_ids else []
                wait_sec = safe_float((qs.get("wait") or ["0"])[0], 0.0, 0.0, 55.0)
                mode = (qs.get("mode") or ["all"])[0].strip().lower()
                if mode not in ("any", "all"):
                    mode = "all"
                deadline = time.time() + wait_sec
                with LOCK:
                    room = find_room_by_pair_code_locked(code)
                    if not room:
                        self._send_json({"ok": False, "error": "Room not found"}, status=404)
                        return
                    while True:
                        _sync_worker_activity(room)
                        if target_ids:
                            ids_to_check = target_ids
                        else:
                            # Default: all active + queued tasks (or last 10 tasks if none running/pending)
                            in_flight = list(room["worker"]["active_task_ids"]) + [
                                qid for qid in room["queue"] if qid not in room["worker"]["active_task_ids"]
                            ]
                            ids_to_check = in_flight if in_flight else sorted(room["tasks"].keys())[-10:]

                        found = []
                        missing = []
                        for tid in ids_to_check:
                            t = room["tasks"].get(tid)
                            if t:
                                found.append(dict(t))
                            else:
                                missing.append(tid)

                        terminal = {"completed", "failed", "cancelled"}
                        done_count = sum(1 for t in found if t.get("status") in terminal)
                        running_count = sum(1 for t in found if t.get("status") == "running")
                        pending_count = sum(1 for t in found if t.get("status") == "pending")
                        all_done = len(found) > 0 and done_count == len(found) and len(missing) == 0
                        any_done = done_count > 0

                        ready = (
                            not target_ids
                            or (mode == "all" and all_done)
                            or (mode == "any" and any_done)
                            or (len(found) == 0)
                        )
                        if ready or (deadline - time.time()) <= 0:
                            self._send_json(
                                {
                                    "ok": True,
                                    "pair_code": code,
                                    "worker_online": is_room_worker_online(room),
                                    "all_done": all_done,
                                    "done_count": done_count,
                                    "running_count": running_count,
                                    "pending_count": pending_count,
                                    "missing_task_ids": missing,
                                    "tasks": found,
                                }
                            )
                            return
                        WAKE_TASK.wait(timeout=min(deadline - time.time(), 10.0))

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

        if path.startswith("/api/v3/bus/"):
            BUS.handle_post(self, path, body)
            return

        # Worker endpoints (Pair Code scoped)
        if path == "/api/v2/worker/register":
            code = self._extract_pair_code(body)
            with LOCK:
                room = find_room_by_pair_code_locked(code)
                if not room or room["closed"]:
                    self._send_json({"ok": False, "error": "Invalid or closed pair_code"}, status=401)
                    return
                now = time.time()
                w = room["worker"]
                prev_worker_id = w.get("worker_id", "")
                new_worker_id = str(body.get("worker_id") or prev_worker_id or f"w_{secrets.token_hex(3)}")[:64]
                is_new_session_reg = bool(body.get("initial")) or (bool(prev_worker_id) and new_worker_id != prev_worker_id)
                w["worker_id"] = new_worker_id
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
                if "max_concurrency" in body:
                    w["max_concurrency"] = safe_int(body.get("max_concurrency"), 1, 1, 8)
                elif is_new_session_reg:
                    w["max_concurrency"] = 1
                if isinstance(body.get("lane_conversations"), dict):
                    w["lane_conversations"] = {
                        str(k)[:48]: str(v)[:128]
                        for k, v in body["lane_conversations"].items()
                        if str(k).strip() and str(v).strip()
                    }
                if is_new_session_reg:
                    # Previous worker process restarted or changed; fail any dangling running tasks from it
                    for old_tid in list(w.get("active_task_ids") or []):
                        ot = room["tasks"].get(old_tid)
                        if ot and ot.get("status") == "running":
                            ot["status"] = "failed"
                            ot["error"] = "Worker process restarted before task completed"
                            ot["updated_at"] = int(now)
                    w["active_task_ids"] = []
                    w["active_lanes"] = {}
                if isinstance(body.get("active_task_ids"), list):
                    reported = [str(x).strip()[:64] for x in body["active_task_ids"] if str(x).strip()]
                    w["active_task_ids"] = [
                        tid for tid in reported if tid in room["tasks"] and room["tasks"][tid].get("status") == "running"
                    ]
                    _sync_worker_activity(room)
                else:
                    _sync_worker_activity(room)
                    if "busy" in body and safe_int(w.get("max_concurrency", 1), 1, 1, 8) <= 1 and not w["active_task_ids"]:
                        w["busy"] = bool(body["busy"])
                    if "current_task_id" in body and safe_int(w.get("max_concurrency", 1), 1, 1, 8) <= 1 and not w["active_task_ids"]:
                        w["current_task_id"] = str(body["current_task_id"]).strip()[:64]
                w["online"] = True
                w["last_seen"] = now
                room["updated_at"] = int(now)
                room["expires_at"] = max(room["expires_at"], int(now) + DEFAULT_ROOM_TTL_HOURS * 3600)
                save_state_snapshot()
                WAKE_TASK.notify_all()
                WAKE_WORKER.notify_all()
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
                room["worker"]["active_count"] = 0
                room["worker"]["active_task_ids"] = []
                room["worker"]["active_lanes"] = {}
                room["worker"]["current_task_id"] = ""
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
                assigned_lane = str(t.get("assigned_lane") or t.get("lane") or "default").strip()
                if body.get("conversation_id"):
                    t["conversation_id"] = str(body["conversation_id"])[:128]
                    if assigned_lane in ("", "default"):
                        room["worker"]["conversation_id"] = t["conversation_id"]
                    if assigned_lane and not assigned_lane.startswith("auto:"):
                        room["worker"].setdefault("lane_conversations", {})[assigned_lane] = t["conversation_id"]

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
                    if task_id in room["worker"].get("active_task_ids", []):
                        room["worker"]["active_task_ids"].remove(task_id)
                    room["worker"].get("active_lanes", {}).pop(task_id, None)
                    _sync_worker_activity(room)
                    room["worker"]["total_redacted"] += t["redacted_count"]
                    append_room_history(
                        room,
                        {
                            "ts": now,
                            "source": t["source"],
                            "task_id": task_id,
                            "lane": t.get("lane", ""),
                            "assigned_lane": assigned_lane,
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
                    WAKE_WORKER.notify_all()
                    # Mirror v2 completion to ROS Bus topic /rooms/<pair_code>/events (best-effort)
                    mirror_payload = {
                        "topic": f"/rooms/{room['pair_code']}/events",
                        "from_node": f"/{room['worker'].get('worker_type') or 'worker'}/{room['pair_code'].lower()}",
                        "from_agent": room["worker"].get("worker_type", ""),
                        "intent": "notify",
                        "status": t["status"],
                        "text": f"[v2 task {task_id} {t['status']}] {(t['response'] or t['error'])[:800]}",
                        "data": {"pair_code": room["pair_code"], "task_id": task_id, "lane": assigned_lane},
                    }
                else:
                    mirror_payload = None
                WAKE_TASK.notify_all()
            if mirror_payload:
                try:
                    BUS.publish(mirror_payload)
                except Exception:
                    pass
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

        # PM endpoints (Admin token required)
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
                        "lane": str(body.get("lane", "")).strip()[:48],
                        "assigned_lane": "",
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
                    if len(room["tasks"]) > 200:
                        old_ids = sorted(room["tasks"].keys())[:-100]
                        for oid in old_ids:
                            if room["tasks"][oid]["status"] in ("completed", "failed", "cancelled"):
                                room["tasks"].pop(oid, None)
                    save_state_snapshot()
                    WAKE_WORKER.notify_all()
                self._send_json(
                    {
                        "ok": True,
                        "pair_code": code,
                        "task_id": tid,
                        "lane": t["lane"],
                        "worker_online": online,
                        "worker_max_concurrency": safe_int(room["worker"].get("max_concurrency", 1), 1, 1, 8),
                    }
                )
                return

            if action == "cancel":
                target_tid = str(body.get("task_id", "")).strip()
                target_lane = str(body.get("lane", "")).strip()
                with LOCK:
                    room = find_room_by_pair_code_locked(code)
                    if not room:
                        self._send_json({"ok": False, "error": "Room not found"}, status=404)
                        return
                    _sync_worker_activity(room)
                    cancelling = []
                    cancelled_queued = []
                    active_ids = list(room["worker"].get("active_task_ids") or [])
                    if not active_ids and room["worker"].get("current_task_id"):
                        active_ids = [room["worker"]["current_task_id"]]

                    if target_tid:
                        if target_tid in room["queue"]:
                            room["queue"].remove(target_tid)
                            if target_tid in room["tasks"]:
                                room["tasks"][target_tid]["status"] = "cancelled"
                                room["tasks"][target_tid]["updated_at"] = int(time.time())
                            cancelled_queued.append(target_tid)
                        elif target_tid in active_ids:
                            cancelling.append(target_tid)
                    elif target_lane:
                        for tid in active_ids:
                            al = room["worker"].get("active_lanes", {}).get(tid, "")
                            tl = room["tasks"].get(tid, {}).get("lane", "")
                            if al == target_lane or tl == target_lane:
                                cancelling.append(tid)
                        if body.get("clear_queue"):
                            keep = []
                            for tid in room["queue"]:
                                if room["tasks"].get(tid, {}).get("lane", "") == target_lane:
                                    room["tasks"][tid]["status"] = "cancelled"
                                    room["tasks"][tid]["updated_at"] = int(time.time())
                                    cancelled_queued.append(tid)
                                else:
                                    keep.append(tid)
                            room["queue"] = keep
                    else:
                        cancelling.extend(active_ids)
                        if body.get("clear_queue"):
                            for tid in room["queue"]:
                                if tid in room["tasks"]:
                                    room["tasks"][tid]["status"] = "cancelled"
                                    room["tasks"][tid]["updated_at"] = int(time.time())
                                    cancelled_queued.append(tid)
                            room["queue"].clear()

                    if cancelling:
                        c_list = room["control"].setdefault("cancel_task_ids", [])
                        for cid in cancelling:
                            if cid not in c_list:
                                c_list.append(cid)
                        room["control"]["cancel_task_id"] = cancelling[0]
                        WAKE_WORKER.notify_all()
                    if cancelled_queued or cancelling:
                        save_state_snapshot()
                        WAKE_TASK.notify_all()
                self._send_json(
                    {
                        "ok": True,
                        "pair_code": code,
                        "cancelling_task_id": cancelling[0] if cancelling else "",
                        "cancelling_task_ids": cancelling,
                        "cancelled_queued_task_ids": cancelled_queued,
                    }
                )
                return

            if action == "new_session":
                target_lane = str(body.get("lane", "")).strip()[:48]
                with LOCK:
                    room = find_room_by_pair_code_locked(code)
                    if not room:
                        self._send_json({"ok": False, "error": "Room not found"}, status=404)
                        return
                    if target_lane:
                        rl = room["control"].setdefault("reset_lanes", {})
                        rl[target_lane] = safe_int(rl.get(target_lane, 0), 0, 0) + 1
                        room["worker"].setdefault("lane_conversations", {}).pop(target_lane, None)
                        if target_lane == "default":
                            room["worker"]["conversation_id"] = ""
                        nonce = room["control"]["reset_session_nonce"]
                        lane_nonce = rl[target_lane]
                    else:
                        room["control"]["reset_session_nonce"] += 1
                        room["worker"]["conversation_id"] = ""
                        room["worker"]["lane_conversations"] = {}
                        nonce = room["control"]["reset_session_nonce"]
                        lane_nonce = 0
                    save_state_snapshot()
                    WAKE_WORKER.notify_all()
                self._send_json(
                    {
                        "ok": True,
                        "pair_code": code,
                        "lane": target_lane,
                        "reset_session_nonce": nonce,
                        "lane_reset_nonce": lane_nonce,
                    }
                )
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
    try:
        with BUS.lock:
            BUS.save_snapshot_locked()
    except Exception:
        pass
    sys.exit(0)


def main():
    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)
    server = ThreadedHTTPServer((HOST, PORT), RelayHandler)
    print(f"[agent-pair-relay v3 / ROS Agent Bus] listening on http://{HOST}:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
