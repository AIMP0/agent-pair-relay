#!/usr/bin/env python3
"""
Agent Pair Relay v3 — ROS-Style Distributed Topic Bus Engine (Pure Python 3 Stdlib)
- Master + Equal Nodes (Claude / Gemini / Codex) + Topics (Pub/Sub + Wildcards + Queue Groups)
- Built-in Request/Reply tracking, Retained messages, Loop Guard (hop_count + halt + dedupe)
- Zero external dependencies; atomic JSON snapshot persisted separately from v2 rooms.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.parse

NODE_ONLINE_TTL = 45.0
MAX_MESSAGES = 2000
MAX_TOPIC_RECENT = 200
MAX_REQUESTS = 500
MAX_QUEUE_PER_NODE = 200
DEFAULT_MAX_HOPS = 6

TOPIC_RE = re.compile(r"^/[A-Za-z0-9._/\-*+#]+$")
NODE_RE = re.compile(r"^/[A-Za-z0-9._/\-]+$")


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


def normalize_topic(raw):
    s = str(raw or "").strip()
    if not s:
        return ""
    s = s.replace("\\", "/")
    if not s.startswith("/"):
        s = "/" + s
    while "//" in s:
        s = s.replace("//", "/")
    if len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    if ".." in s or not TOPIC_RE.match(s):
        return ""
    return s[:128]


def normalize_node_id(raw):
    s = str(raw or "").strip()
    if not s:
        return ""
    s = s.replace("\\", "/")
    if not s.startswith("/"):
        s = "/" + s
    while "//" in s:
        s = s.replace("//", "/")
    if len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    if ".." in s or not NODE_RE.match(s):
        return ""
    return s[:96]


def inbox_topic_for_node(node_id):
    nid = normalize_node_id(node_id)
    if not nid:
        return ""
    return f"/inbox{nid}"


def topic_matches(pattern, topic):
    """
    ROS/MQTT-style topic matching:
    - exact: /dryer/ble == /dryer/ble
    - single-level wildcard: * or +  (e.g. /dryer/* matches /dryer/ble, not /dryer/ble/v2)
    - multi-level wildcard: ** or #  (e.g. /dryer/** matches /dryer, /dryer/ble, /dryer/ble/v2)
    - global wildcard: /** or /* does NOT match /sys/... unless pattern explicitly starts with /sys
    """
    pat = normalize_topic(pattern)
    top = normalize_topic(topic)
    if not pat or not top:
        return False
    if top.startswith("/sys/") or top == "/sys":
        if not (pat.startswith("/sys/") or pat == "/sys"):
            return False
    if pat == top:
        return True
    p_parts = [x for x in pat.split("/") if x]
    t_parts = [x for x in top.split("/") if x]

    def match_at(pi, ti):
        while pi < len(p_parts):
            p = p_parts[pi]
            if p in ("**", "#"):
                if pi == len(p_parts) - 1:
                    return True
                for k in range(ti, len(t_parts) + 1):
                    if match_at(pi + 1, k):
                        return True
                return False
            if ti >= len(t_parts):
                return False
            if p in ("*", "+") or p == t_parts[ti]:
                pi += 1
                ti += 1
            else:
                return False
        return ti == len(t_parts)

    return match_at(0, 0)


def parse_subscriptions(raw_subs, node_id):
    """
    Normalize subscription list into [{topic, delivery, queue_group}].
    Always includes personal inbox (/inbox<node_id>) with delivery='wake'.
    """
    out = {}
    inbox = inbox_topic_for_node(node_id)
    if inbox:
        out[(inbox, "")] = {"topic": inbox, "delivery": "wake", "queue_group": ""}

    if isinstance(raw_subs, str):
        raw_subs = [x.strip() for x in raw_subs.split(",") if x.strip()]
    if not isinstance(raw_subs, list):
        raw_subs = []

    for item in raw_subs:
        if isinstance(item, str):
            t = normalize_topic(item)
            if not t:
                continue
            key = (t, "")
            out[key] = {"topic": t, "delivery": "wake", "queue_group": ""}
        elif isinstance(item, dict):
            t = normalize_topic(item.get("topic") or item.get("pattern") or "")
            if not t:
                continue
            delivery = str(item.get("delivery", "wake")).strip().lower()
            if delivery not in ("wake", "buffer"):
                delivery = "wake"
            qg = str(item.get("queue_group", "")).strip()[:64]
            if t == inbox:
                delivery = "wake"
                qg = ""
            key = (t, qg)
            out[key] = {"topic": t, "delivery": delivery, "queue_group": qg}
    return list(out.values())


class AgentBusEngine:
    def __init__(self, state_path, cfg_provider, room_validator=None):
        self.state_path = state_path
        self.cfg_provider = cfg_provider
        self.room_validator = room_validator
        self.lock = threading.Lock()
        self.wake = threading.Condition(self.lock)

        self.seq = 0
        self.halted = False
        self.halt_reason = ""
        self.halted_at = 0
        self.topics = {}         # topic_name -> {name, description, created_by, created_at, updated_at, retained, recent_msg_ids}
        self.nodes = {}          # node_id -> node dict
        self.messages = []       # ring buffer of message dicts (sorted by seq)
        self.msg_index = {}      # msg_id -> msg dict
        self.group_queues = {}   # queue_group -> [msg_id, ...]
        self.requests = {}       # req_msg_id -> request tracking dict
        self._dedupe_window = {} # (from_node, topic, hash) -> [ts, ...]

        self._ensure_system_topics_locked()
        self.load_snapshot()

    def _ensure_system_topics_locked(self):
        now = int(time.time())
        for name, desc in (
            ("/sys/alerts", "System loop-guard and runtime alerts"),
            ("/sys/halt", "Emergency halt/resume control channel"),
            ("/events/done", "Default completion notification topic"),
        ):
            if name not in self.topics:
                self.topics[name] = {
                    "name": name,
                    "description": desc,
                    "created_by": "/sys/master",
                    "created_at": now,
                    "updated_at": now,
                    "retained": None,
                    "recent_msg_ids": [],
                }

    def get_bus_join_code(self):
        cfg = self.cfg_provider() or {}
        return str(cfg.get("bus_join_code", "")).strip().upper()

    def is_valid_bus_code(self, provided):
        norm = str(provided or "").strip().upper()
        if not norm:
            return False
        master_code = self.get_bus_join_code()
        if master_code and hmac.compare_digest(master_code, norm):
            return True
        if self.room_validator and self.room_validator(norm):
            return True
        return False

    def is_node_online_locked(self, node):
        if not node or not node.get("node_id"):
            return False
        return (time.time() - float(node.get("last_seen", 0.0))) < NODE_ONLINE_TTL

    def _sync_node_activity_locked(self, node):
        active = list(node.get("active_msg_ids") or [])
        lanes = node.get("active_lanes") if isinstance(node.get("active_lanes"), dict) else {}
        node["active_msg_ids"] = active
        node["active_lanes"] = {mid: lanes.get(mid, "default") for mid in active}
        node["active_count"] = len(active)
        node["busy"] = len(active) > 0

    def _node_summary_locked(self, node):
        self._sync_node_activity_locked(node)
        online = self.is_node_online_locked(node)
        return {
            "node_id": node["node_id"],
            "agent_type": node.get("agent_type", ""),
            "mode": node.get("mode", "live"),
            "hostname": node.get("hostname", ""),
            "cwd": node.get("cwd", ""),
            "model": node.get("model", ""),
            "capabilities": list(node.get("capabilities") or []),
            "inbox_topic": inbox_topic_for_node(node["node_id"]),
            "subscriptions": list(node.get("subscriptions") or []),
            "max_concurrency": safe_int(node.get("max_concurrency", 1), 1, 1, 8),
            "active_count": node["active_count"] if online else 0,
            "active_msg_ids": list(node["active_msg_ids"]) if online else [],
            "busy": node["busy"] if online else False,
            "online": online,
            "last_seen": node.get("last_seen", 0.0),
            "pending_wake": len(node.get("wake_queue") or []),
            "pending_buffered": len(node.get("buffer_queue") or []),
            "total_redacted": safe_int(node.get("total_redacted", 0), 0, 0),
        }

    def _topic_summary_locked(self, t):
        subs = []
        for n in self.nodes.values():
            online = self.is_node_online_locked(n)
            for s in n.get("subscriptions") or []:
                if topic_matches(s["topic"], t["name"]):
                    subs.append(
                        {
                            "node_id": n["node_id"],
                            "agent_type": n.get("agent_type", ""),
                            "online": online,
                            "delivery": s["delivery"],
                            "queue_group": s.get("queue_group", ""),
                            "pattern": s["topic"],
                        }
                    )
                    break
        return {
            "topic": t["name"],
            "description": t.get("description", ""),
            "created_by": t.get("created_by", ""),
            "created_at": t.get("created_at", 0),
            "updated_at": t.get("updated_at", 0),
            "message_count": len(t.get("recent_msg_ids") or []),
            "has_retained": bool(t.get("retained")),
            "retained": t.get("retained"),
            "subscribers": subs,
            "online_subscribers": sum(1 for x in subs if x["online"]),
        }

    def save_snapshot_locked(self):
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            nodes_out = {}
            for nid, n in self.nodes.items():
                nodes_out[nid] = {
                    "node_id": n["node_id"],
                    "agent_type": n.get("agent_type", ""),
                    "mode": n.get("mode", "live"),
                    "hostname": n.get("hostname", ""),
                    "cwd": n.get("cwd", ""),
                    "model": n.get("model", ""),
                    "capabilities": list(n.get("capabilities") or []),
                    "subscriptions": list(n.get("subscriptions") or []),
                    "max_concurrency": safe_int(n.get("max_concurrency", 1), 1, 1, 8),
                    "last_seen": n.get("last_seen", 0.0),
                    "wake_queue": list(n.get("wake_queue") or [])[-MAX_QUEUE_PER_NODE:],
                    "buffer_queue": list(n.get("buffer_queue") or [])[-MAX_QUEUE_PER_NODE:],
                    "total_redacted": safe_int(n.get("total_redacted", 0), 0, 0),
                }
            snap = {
                "version": 3,
                "saved_at": int(time.time()),
                "seq": self.seq,
                "halted": self.halted,
                "halt_reason": self.halt_reason,
                "halted_at": self.halted_at,
                "topics": self.topics,
                "nodes": nodes_out,
                "messages": self.messages[-MAX_MESSAGES:],
                "group_queues": {k: v[-MAX_QUEUE_PER_NODE:] for k, v in self.group_queues.items() if v},
                "requests": dict(list(self.requests.items())[-MAX_REQUESTS:]),
            }
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.state_path)
        except Exception:
            pass

    def load_snapshot(self):
        try:
            if not os.path.exists(self.state_path):
                return
            with open(self.state_path, "r", encoding="utf-8") as f:
                snap = json.load(f)
            if not isinstance(snap, dict):
                return
            self.seq = safe_int(snap.get("seq", 0), 0, 0)
            self.halted = bool(snap.get("halted", False))
            self.halt_reason = str(snap.get("halt_reason", ""))
            self.halted_at = safe_int(snap.get("halted_at", 0), 0, 0)
            if isinstance(snap.get("topics"), dict):
                for k, v in snap["topics"].items():
                    tk = normalize_topic(k)
                    if tk and isinstance(v, dict):
                        v["name"] = tk
                        v.setdefault("recent_msg_ids", [])
                        self.topics[tk] = v
            if isinstance(snap.get("messages"), list):
                self.messages = [m for m in snap["messages"][-MAX_MESSAGES:] if isinstance(m, dict) and m.get("msg_id")]
                self.msg_index = {m["msg_id"]: m for m in self.messages}
            if isinstance(snap.get("nodes"), dict):
                for nid, n in snap["nodes"].items():
                    nn = normalize_node_id(nid)
                    if not nn or not isinstance(n, dict):
                        continue
                    self.nodes[nn] = {
                        "node_id": nn,
                        "agent_type": str(n.get("agent_type", ""))[:32],
                        "mode": str(n.get("mode", "live"))[:32],
                        "hostname": str(n.get("hostname", ""))[:64],
                        "cwd": str(n.get("cwd", ""))[:260],
                        "model": str(n.get("model", ""))[:64],
                        "capabilities": list(n.get("capabilities") or []),
                        "subscriptions": parse_subscriptions(n.get("subscriptions"), nn),
                        "max_concurrency": safe_int(n.get("max_concurrency", 1), 1, 1, 8),
                        "active_msg_ids": [],
                        "active_lanes": {},
                        "active_count": 0,
                        "busy": False,
                        "last_seen": float(n.get("last_seen", 0.0)),
                        "wake_queue": [mid for mid in (n.get("wake_queue") or []) if mid in self.msg_index],
                        "buffer_queue": [mid for mid in (n.get("buffer_queue") or []) if mid in self.msg_index],
                        "total_redacted": safe_int(n.get("total_redacted", 0), 0, 0),
                        "_poll_seq": 0,
                    }
            if isinstance(snap.get("group_queues"), dict):
                for g, lst in snap["group_queues"].items():
                    if isinstance(lst, list):
                        self.group_queues[str(g)[:64]] = [mid for mid in lst if mid in self.msg_index]
            if isinstance(snap.get("requests"), dict):
                self.requests = dict(list(snap["requests"].items())[-MAX_REQUESTS:])
            self._ensure_system_topics_locked()
        except Exception:
            pass

    def stats(self):
        with self.lock:
            online_nodes = sum(1 for n in self.nodes.values() if self.is_node_online_locked(n))
            return {
                "bus_topics": len(self.topics),
                "bus_nodes": len(self.nodes),
                "bus_online_nodes": online_nodes,
                "bus_seq": self.seq,
                "bus_halted": self.halted,
            }

    # ------------------------------------------------------------------
    # Core Bus Operations
    # ------------------------------------------------------------------

    def get_info(self):
        cfg = self.cfg_provider() or {}
        host = cfg.get("public_host", "YOUR_CLAUDE_SERVER_IP")
        ssh_port = cfg.get("ssh_port", 22)
        bus_code = self.get_bus_join_code()
        with self.lock:
            topics = [
                self._topic_summary_locked(t)
                for t in sorted(self.topics.values(), key=lambda x: x.get("updated_at", 0), reverse=True)
            ]
            nodes = [
                self._node_summary_locked(n)
                for n in sorted(self.nodes.values(), key=lambda x: x.get("last_seen", 0.0), reverse=True)
            ]
            return {
                "ok": True,
                "bus_code": bus_code,
                "claude_ip": host,
                "ssh_port": ssh_port,
                "relay_port": cfg.get("relay_port", 18790),
                "seq": self.seq,
                "halted": self.halted,
                "halt_reason": self.halt_reason,
                "topics": topics,
                "nodes": nodes,
            }

    def create_topic(self, topic, description="", created_by="", retained_text="", subscribe_creator=True):
        tname = normalize_topic(topic)
        if not tname:
            return {"ok": False, "error": "Invalid topic name (use e.g. /dryer/ble)"}
        creator = normalize_node_id(created_by) if created_by else ""
        now = int(time.time())
        with self.lock:
            existed = tname in self.topics
            tobj = self.topics.get(tname) or {
                "name": tname,
                "description": "",
                "created_by": creator or "/claude/pm",
                "created_at": now,
                "updated_at": now,
                "retained": None,
                "recent_msg_ids": [],
            }
            if description:
                tobj["description"] = str(description).strip()[:500]
            tobj["updated_at"] = now
            self.topics[tname] = tobj

            if creator and subscribe_creator and creator in self.nodes:
                subs = list(self.nodes[creator].get("subscriptions") or [])
                if not any(s["topic"] == tname and not s.get("queue_group") for s in subs):
                    subs.append({"topic": tname, "delivery": "wake", "queue_group": ""})
                    self.nodes[creator]["subscriptions"] = parse_subscriptions(subs, creator)

            retained_msg = None
            if retained_text:
                retained_msg = self._publish_locked(
                    topic=tname,
                    text=str(retained_text),
                    from_node=creator or "/claude/pm",
                    from_agent="claude" if (creator.startswith("/claude") or not creator) else "",
                    intent="notify",
                    retain=True,
                )
            else:
                self.save_snapshot_locked()

            summary = self._topic_summary_locked(self.topics[tname])
        cfg = self.cfg_provider() or {}
        host = cfg.get("public_host", "YOUR_CLAUDE_SERVER_IP")
        bus_code = self.get_bus_join_code()
        return {
            "ok": True,
            "existed": existed,
            "topic": summary,
            "retained_message": retained_msg,
            "handoff": {
                "topic": tname,
                "bus_code": bus_code,
                "claude_ip": host,
                "ssh_port": cfg.get("ssh_port", 22),
                "join_live_prompt": f"加入话题 {tname}，IP {host}，接入码 {bus_code}",
                "join_worker_prompt": f"后台多Agent加入话题 {tname}，IP {host}，接入码 {bus_code}",
            },
        }

    def _suggest_free_node_id_locked(self, base_nid):
        stem = re.sub(r"-\d+$", "", base_nid)
        for idx in range(2, 100):
            cand = f"{stem}-{idx}"
            existing = self.nodes.get(cand)
            if not existing or not self.is_node_online_locked(existing):
                return cand
        return f"{stem}-{secrets.token_hex(2)}"

    def register_node(self, body):
        nid = normalize_node_id(body.get("node_id") or "")
        if not nid:
            agent = str(body.get("agent_type", "agent")).strip().lower() or "agent"
            nid = normalize_node_id(f"/{agent}/{secrets.token_hex(2)}")
        now = time.time()
        replay_last = safe_int(body.get("replay_last", 5), 5, 0, 50)
        req_session = str(body.get("session_id") or "").strip()[:128]
        force = bool(body.get("force", False))
        with self.lock:
            existing = self.nodes.get(nid)
            is_new = existing is None
            if (
                existing is not None
                and not force
                and req_session
                and existing.get("session_id")
                and existing.get("session_id") != req_session
                and self.is_node_online_locked(existing)
            ):
                suggested = self._suggest_free_node_id_locked(nid)
                return {
                    "ok": False,
                    "conflict": True,
                    "node_id": nid,
                    "suggested_node_id": suggested,
                    "error": (
                        f"Node {nid} is already online in another session. "
                        f"Use {suggested} or pass --force to take over."
                    ),
                }
            if is_new:
                node = {
                    "node_id": nid,
                    "session_id": req_session,
                    "agent_type": "",
                    "mode": "live",
                    "hostname": "",
                    "cwd": "",
                    "model": "",
                    "capabilities": [],
                    "subscriptions": parse_subscriptions([], nid),
                    "max_concurrency": 1,
                    "active_msg_ids": [],
                    "active_lanes": {},
                    "active_count": 0,
                    "busy": False,
                    "last_seen": now,
                    "wake_queue": [],
                    "buffer_queue": [],
                    "total_redacted": 0,
                    "_poll_seq": 0,
                }
                self.nodes[nid] = node
            else:
                node = existing
                if req_session:
                    node["session_id"] = req_session

            if body.get("agent_type"):
                node["agent_type"] = str(body["agent_type"]).strip().lower()[:32]
            if body.get("mode"):
                node["mode"] = str(body["mode"]).strip().lower()[:32]
            if body.get("hostname"):
                node["hostname"] = str(body["hostname"]).strip()[:64]
            if body.get("cwd") is not None:
                node["cwd"] = str(body["cwd"]).strip()[:260]
            if body.get("model") is not None:
                node["model"] = str(body["model"]).strip()[:64]
            if isinstance(body.get("capabilities"), list):
                node["capabilities"] = [str(c).strip()[:32] for c in body["capabilities"] if str(c).strip()][:16]
            if "max_concurrency" in body:
                node["max_concurrency"] = safe_int(body.get("max_concurrency"), 1, 1, 8)
            if "subscriptions" in body or "topics" in body:
                raw_s = body.get("subscriptions") if "subscriptions" in body else body.get("topics")
                merge = bool(body.get("merge_subscriptions", False))
                if merge and not is_new:
                    combined = list(node.get("subscriptions") or [])
                    if isinstance(raw_s, list):
                        combined.extend(raw_s)
                    elif isinstance(raw_s, str):
                        combined.extend([x.strip() for x in raw_s.split(",") if x.strip()])
                    node["subscriptions"] = parse_subscriptions(combined, nid)
                else:
                    node["subscriptions"] = parse_subscriptions(raw_s, nid)
            if bool(body.get("initial")):
                node["active_msg_ids"] = []
                node["active_lanes"] = {}
            if isinstance(body.get("active_msg_ids"), list):
                node["active_msg_ids"] = [str(x).strip()[:64] for x in body["active_msg_ids"] if str(x).strip()]
            self._sync_node_activity_locked(node)
            node["last_seen"] = now

            # Ensure explicit non-wildcard subscribed topics exist in topic registry
            now_i = int(now)
            topic_context = []
            for s in node["subscriptions"]:
                pat = s["topic"]
                if "*" not in pat and "+" not in pat and "#" not in pat and not pat.startswith("/inbox/"):
                    if pat not in self.topics:
                        self.topics[pat] = {
                            "name": pat,
                            "description": "",
                            "created_by": nid,
                            "created_at": now_i,
                            "updated_at": now_i,
                            "retained": None,
                            "recent_msg_ids": [],
                        }
                if not pat.startswith("/inbox/"):
                    for tname, tobj in self.topics.items():
                        if topic_matches(pat, tname):
                            rec = [
                                self.msg_index[mid]
                                for mid in (tobj.get("recent_msg_ids") or [])[-replay_last:]
                                if mid in self.msg_index
                                and not (
                                    self.msg_index[mid].get("intent") == "request"
                                    and self.msg_index[mid].get("to_node")
                                    and self.msg_index[mid].get("to_node") != nid
                                )
                            ] if replay_last > 0 else []
                            topic_context.append(
                                {
                                    "topic": tname,
                                    "description": tobj.get("description", ""),
                                    "retained": tobj.get("retained"),
                                    "recent_messages": rec,
                                }
                            )

            self.save_snapshot_locked()
            self.wake.notify_all()
            summary = self._node_summary_locked(node)
        return {
            "ok": True,
            "is_new": is_new,
            "node": summary,
            "halted": self.halted,
            "topic_context": topic_context,
        }

    def update_subscriptions(self, node_id, add=None, remove=None):
        nid = normalize_node_id(node_id)
        with self.lock:
            node = self.nodes.get(nid)
            if not node:
                return {"ok": False, "error": f"Node not registered: {nid}"}
            subs = list(node.get("subscriptions") or [])
            if remove:
                rem_set = {normalize_topic(x) for x in (remove if isinstance(remove, list) else [remove])}
                inbox = inbox_topic_for_node(nid)
                subs = [s for s in subs if s["topic"] == inbox or s["topic"] not in rem_set]
            if add:
                add_list = add if isinstance(add, list) else [add]
                subs.extend(add_list)
            node["subscriptions"] = parse_subscriptions(subs, nid)
            node["last_seen"] = time.time()
            now_i = int(time.time())
            for s in node["subscriptions"]:
                pat = s["topic"]
                if "*" not in pat and "+" not in pat and "#" not in pat and not pat.startswith("/inbox/"):
                    if pat not in self.topics:
                        self.topics[pat] = {
                            "name": pat,
                            "description": "",
                            "created_by": nid,
                            "created_at": now_i,
                            "updated_at": now_i,
                            "retained": None,
                            "recent_msg_ids": [],
                        }
            self.save_snapshot_locked()
            self.wake.notify_all()
            return {"ok": True, "node": self._node_summary_locked(node)}

    def unregister_node(self, node_id):
        nid = normalize_node_id(node_id)
        with self.lock:
            node = self.nodes.get(nid)
            if not node:
                return {"ok": True, "removed": False}
            node["last_seen"] = 0.0
            node["active_msg_ids"] = []
            node["active_lanes"] = {}
            self._sync_node_activity_locked(node)
            node["_poll_seq"] = int(node.get("_poll_seq", 0)) + 1
            self.save_snapshot_locked()
            self.wake.notify_all()
            return {"ok": True, "removed": True, "node_id": nid}

    def mark_node_done(self, node_id, msg_id):
        nid = normalize_node_id(node_id)
        mid = str(msg_id or "").strip()
        with self.lock:
            node = self.nodes.get(nid)
            if node and mid:
                if mid in node["active_msg_ids"]:
                    node["active_msg_ids"].remove(mid)
                node["active_lanes"].pop(mid, None)
                self._sync_node_activity_locked(node)
                node["last_seen"] = time.time()
                self.wake.notify_all()
                return {"ok": True, "node": self._node_summary_locked(node)}
            return {"ok": True}

    def _publish_locked(
        self,
        topic,
        text,
        from_node="",
        from_agent="",
        to_node="",
        intent="notify",
        reply_topic="",
        correlation_id="",
        lane="",
        hop_count=0,
        max_hops=DEFAULT_MAX_HOPS,
        data=None,
        retain=False,
        include_self=False,
        exclude_nodes=None,
        redacted_count=0,
        redacted_types=None,
        status="",
        error="",
    ):
        tname = normalize_topic(topic)
        if not tname:
            raise ValueError("Invalid topic")
        fn = normalize_node_id(from_node) if from_node else ""
        tn = normalize_node_id(to_node) if to_node else ""
        intent = str(intent or "notify").strip().lower()
        if intent not in ("notify", "request", "reply", "event", "control"):
            intent = "notify"

        hop_c = safe_int(hop_count, 0, 0, 50)
        max_h = safe_int(max_hops, DEFAULT_MAX_HOPS, 1, 20)

        # Loop guard: hop limit (control messages bypass so /sys/halt always works)
        if intent != "control" and hop_c > max_h:
            alert_text = f"Loop guard blocked message on {tname} from {fn or 'unknown'}: hop_count={hop_c} > max_hops={max_h}"
            self._emit_alert_locked(alert_text)
            raise PermissionError(f"loop_guard_triggered: hop_count {hop_c} exceeds max_hops {max_h}")

        # Duplicate burst guard (>3 identical payloads in 10s from same node on same topic)
        now_f = time.time()
        if intent != "control":
            h = hashlib.sha256(f"{intent}|{tn}|{text}".encode("utf-8", errors="replace")).hexdigest()[:16]
            dk = (fn, tname, h)
            recent_ts = [x for x in self._dedupe_window.get(dk, []) if now_f - x < 10.0]
            if len(recent_ts) >= 3:
                self._emit_alert_locked(f"Duplicate burst blocked on {tname} from {fn or 'unknown'}")
                raise PermissionError("loop_guard_duplicate_burst: identical message repeated >3 times in 10s")
            recent_ts.append(now_f)
            self._dedupe_window[dk] = recent_ts
            if len(self._dedupe_window) > 500:
                self._dedupe_window = {
                    k: [x for x in v if now_f - x < 10.0]
                    for k, v in self._dedupe_window.items()
                    if any(now_f - x < 10.0 for x in v)
                }

        if not reply_topic and intent == "request" and fn:
            reply_topic = inbox_topic_for_node(fn)
        elif reply_topic:
            reply_topic = normalize_topic(reply_topic)

        now_i = int(now_f)
        self.seq += 1
        mid = f"m_{now_i}_{self.seq}_{secrets.token_hex(2)}"
        msg = {
            "msg_id": mid,
            "seq": self.seq,
            "topic": tname,
            "from_node": fn,
            "from_agent": str(from_agent or "").strip().lower()[:32],
            "to_node": tn,
            "intent": intent,
            "reply_topic": reply_topic,
            "correlation_id": str(correlation_id or "").strip()[:64],
            "lane": str(lane or "").strip()[:48],
            "hop_count": hop_c,
            "max_hops": max_h,
            "text": str(text or ""),
            "data": data if isinstance(data, dict) else {},
            "status": str(status or "").strip()[:32],
            "error": str(error or "").strip()[:500],
            "redacted_count": safe_int(redacted_count, 0, 0),
            "redacted_types": redacted_types if isinstance(redacted_types, dict) else {},
            "ts": now_i,
        }

        # Handle /sys/halt and /sys/resume control topics
        if tname == "/sys/halt":
            self.halted = True
            self.halt_reason = msg["text"] or "Halted via /sys/halt"
            self.halted_at = now_i
        elif tname == "/sys/resume":
            self.halted = False
            self.halt_reason = ""

        # Store in global buffer & topic
        self.messages.append(msg)
        self.msg_index[mid] = msg
        if len(self.messages) > MAX_MESSAGES:
            dropped = self.messages[:-MAX_MESSAGES]
            self.messages = self.messages[-MAX_MESSAGES:]
            for dm in dropped:
                self.msg_index.pop(dm["msg_id"], None)

        tobj = self.topics.get(tname)
        if not tobj:
            tobj = {
                "name": tname,
                "description": "",
                "created_by": fn or "/sys/master",
                "created_at": now_i,
                "updated_at": now_i,
                "retained": None,
                "recent_msg_ids": [],
            }
            self.topics[tname] = tobj
        tobj["updated_at"] = now_i
        tobj["recent_msg_ids"].append(mid)
        if len(tobj["recent_msg_ids"]) > MAX_TOPIC_RECENT:
            tobj["recent_msg_ids"] = tobj["recent_msg_ids"][-MAX_TOPIC_RECENT:]
        if retain:
            tobj["retained"] = msg

        # Update sender node telemetry
        if fn and fn in self.nodes:
            self.nodes[fn]["last_seen"] = now_f
            self.nodes[fn]["total_redacted"] = safe_int(self.nodes[fn].get("total_redacted", 0), 0, 0) + msg["redacted_count"]

        # Track request/reply lifecycle
        if intent == "request":
            self.requests[mid] = {
                "msg_id": mid,
                "topic": tname,
                "from_node": fn,
                "to_node": tn,
                "lane": msg["lane"],
                "status": "pending",
                "replies": [],
                "events": [],
                "created_at": now_i,
                "updated_at": now_i,
            }
            if len(self.requests) > MAX_REQUESTS:
                old_keys = list(self.requests.keys())[:-MAX_REQUESTS]
                for ok in old_keys:
                    self.requests.pop(ok, None)
        elif intent == "reply" and msg["correlation_id"]:
            req = self.requests.get(msg["correlation_id"])
            if req:
                req["replies"].append(
                    {
                        "msg_id": mid,
                        "from_node": fn,
                        "from_agent": msg["from_agent"],
                        "status": msg["status"] or "completed",
                        "text": msg["text"],
                        "error": msg["error"],
                        "redacted_count": msg["redacted_count"],
                        "ts": now_i,
                    }
                )
                req["status"] = msg["status"] if msg["status"] in ("completed", "failed", "cancelled") else "completed"
                req["updated_at"] = now_i
        elif intent == "event" and msg["correlation_id"]:
            req = self.requests.get(msg["correlation_id"])
            if req:
                req["events"].append({"ts": now_i, "from_node": fn, "text": msg["text"][:1000], "status": msg["status"]})
                if len(req["events"]) > 100:
                    req["events"] = req["events"][-100:]
                if req["status"] == "pending":
                    req["status"] = "running"
                req["updated_at"] = now_i

        # Fan-out to matching subscribers & queue groups
        matched_groups = set()
        excl = {normalize_node_id(x) for x in (exclude_nodes or []) if x}
        for nid, node in self.nodes.items():
            if nid in excl:
                continue
            if not include_self and fn and nid == fn:
                continue
            best_direct_delivery = None  # "wake" takes priority over "buffer"
            for sub in node.get("subscriptions") or []:
                if not topic_matches(sub["topic"], tname):
                    continue
                qg = sub.get("queue_group", "")
                if qg:
                    # If targeted to a specific node, deliver directly to that node instead of random group member
                    if tn and tn == nid:
                        best_direct_delivery = "wake"
                    elif not tn:
                        matched_groups.add(qg)
                else:
                    deliv = sub["delivery"]
                    # Smart @mention scoping on shared topics:
                    # 1) Targeted requests (intent == "request" with explicit to_node) are strictly
                    #    scoped to the target node — NEVER buffer them onto peer nodes, preventing
                    #    peer LLMs from mistakenly claiming another agent's assignment.
                    # 2) Targeted notify/reply/event messages buffer passively on peers without waking them.
                    if tn and tn != nid:
                        if intent == "request":
                            continue
                        deliv = "buffer"
                    if deliv == "wake" or best_direct_delivery is None:
                        best_direct_delivery = deliv

            if best_direct_delivery == "wake":
                if mid not in node["wake_queue"]:
                    node["wake_queue"].append(mid)
                    if len(node["wake_queue"]) > MAX_QUEUE_PER_NODE:
                        node["wake_queue"] = node["wake_queue"][-MAX_QUEUE_PER_NODE:]
            elif best_direct_delivery == "buffer":
                if mid not in node["buffer_queue"]:
                    node["buffer_queue"].append(mid)
                    if len(node["buffer_queue"]) > MAX_QUEUE_PER_NODE:
                        node["buffer_queue"] = node["buffer_queue"][-MAX_QUEUE_PER_NODE:]

        for qg in matched_groups:
            gq = self.group_queues.setdefault(qg, [])
            if mid not in gq:
                gq.append(mid)
                if len(gq) > MAX_QUEUE_PER_NODE:
                    self.group_queues[qg] = gq[-MAX_QUEUE_PER_NODE:]

        self.save_snapshot_locked()
        self.wake.notify_all()
        return msg

    def _emit_alert_locked(self, text):
        now_i = int(time.time())
        self.seq += 1
        mid = f"m_{now_i}_{self.seq}_{secrets.token_hex(2)}"
        msg = {
            "msg_id": mid,
            "seq": self.seq,
            "topic": "/sys/alerts",
            "from_node": "/sys/master",
            "from_agent": "master",
            "to_node": "",
            "intent": "control",
            "reply_topic": "",
            "correlation_id": "",
            "lane": "",
            "hop_count": 0,
            "max_hops": 1,
            "text": str(text),
            "data": {},
            "status": "alert",
            "error": "",
            "redacted_count": 0,
            "redacted_types": {},
            "ts": now_i,
        }
        self.messages.append(msg)
        self.msg_index[mid] = msg
        tobj = self.topics.get("/sys/alerts")
        if tobj:
            tobj["recent_msg_ids"].append(mid)
            tobj["updated_at"] = now_i

    def publish(self, body):
        topic = normalize_topic(body.get("topic") or "")
        to_node = normalize_node_id(body.get("to_node") or "")
        if not topic and to_node:
            topic = inbox_topic_for_node(to_node)
        if not topic:
            return {"ok": False, "error": "topic (or to_node) is required"}, 400
        text = str(body.get("text", "")).strip()
        if not text and not body.get("data"):
            return {"ok": False, "error": "text or data is required"}, 400

        with self.lock:
            try:
                msg = self._publish_locked(
                    topic=topic,
                    text=text,
                    from_node=body.get("from_node", ""),
                    from_agent=body.get("from_agent", ""),
                    to_node=to_node,
                    intent=body.get("intent", "notify"),
                    reply_topic=body.get("reply_topic", ""),
                    correlation_id=body.get("correlation_id", ""),
                    lane=body.get("lane", ""),
                    hop_count=body.get("hop_count", 0),
                    max_hops=body.get("max_hops", DEFAULT_MAX_HOPS),
                    data=body.get("data"),
                    retain=bool(body.get("retain", False)),
                    include_self=bool(body.get("include_self", False)),
                    redacted_count=body.get("redacted_count", 0),
                    redacted_types=body.get("redacted_types"),
                    status=body.get("status", ""),
                    error=body.get("error", ""),
                )
            except PermissionError as pe:
                return {"ok": False, "error": str(pe), "loop_guard": True}, 429
            except ValueError as ve:
                return {"ok": False, "error": str(ve)}, 400

            # Compute how many subscribers matched (helpful feedback for caller)
            online_targets = 0
            for nid, n in self.nodes.items():
                if nid == msg["from_node"] and not body.get("include_self"):
                    continue
                if any(topic_matches(s["topic"], topic) for s in (n.get("subscriptions") or [])):
                    if self.is_node_online_locked(n):
                        online_targets += 1

        return {
            "ok": True,
            "msg_id": msg["msg_id"],
            "seq": msg["seq"],
            "topic": msg["topic"],
            "intent": msg["intent"],
            "reply_topic": msg["reply_topic"],
            "online_subscribers": online_targets,
            "halted": self.halted,
        }, 200

    def reply(self, body):
        """
        Reply to an existing msg_id:
        - Automatically increments hop_count from the original message
        - Routes to original.reply_topic (or /inbox<original.from_node>)
        - Optionally echoes onto the original shared topic (with to_node=original.from_node so peers buffer it)
        """
        orig_id = str(body.get("msg_id") or body.get("correlation_id") or "").strip()
        text = str(body.get("text", "")).strip()
        if not text and not body.get("error"):
            return {"ok": False, "error": "text is required"}, 400

        with self.lock:
            orig = self.msg_index.get(orig_id) if orig_id else None
            from_node = normalize_node_id(body.get("from_node") or "")
            if from_node and from_node in self.nodes and orig_id:
                if orig_id in self.nodes[from_node]["active_msg_ids"]:
                    self.nodes[from_node]["active_msg_ids"].remove(orig_id)
                self.nodes[from_node]["active_lanes"].pop(orig_id, None)
                self._sync_node_activity_locked(self.nodes[from_node])

            target_topic = normalize_topic(body.get("topic") or "")
            to_node = normalize_node_id(body.get("to_node") or "")
            hop_c = safe_int(body.get("hop_count", 0), 0, 0, 50)
            max_h = safe_int(body.get("max_hops", DEFAULT_MAX_HOPS), DEFAULT_MAX_HOPS, 1, 20)
            orig_topic = ""

            if orig:
                orig_topic = orig.get("topic", "")
                if not to_node and orig.get("from_node"):
                    to_node = orig["from_node"]
                if not target_topic:
                    target_topic = orig.get("reply_topic") or (inbox_topic_for_node(to_node) if to_node else orig_topic)
                hop_c = max(hop_c, safe_int(orig.get("hop_count", 0), 0, 0) + 1)
                max_h = safe_int(orig.get("max_hops", DEFAULT_MAX_HOPS), DEFAULT_MAX_HOPS, 1, 20)
            if not target_topic:
                return {"ok": False, "error": "Cannot resolve reply topic (provide msg_id or topic)"}, 400

            try:
                msg = self._publish_locked(
                    topic=target_topic,
                    text=text,
                    from_node=from_node,
                    from_agent=body.get("from_agent", ""),
                    to_node=to_node,
                    intent="reply",
                    correlation_id=orig_id,
                    lane=body.get("lane", orig.get("lane", "") if orig else ""),
                    hop_count=hop_c,
                    max_hops=max_h,
                    data=body.get("data"),
                    redacted_count=body.get("redacted_count", 0),
                    redacted_types=body.get("redacted_types"),
                    status=body.get("status", "completed"),
                    error=body.get("error", ""),
                )
                echo_msg = None
                echo_to_topic = body.get("echo_to_topic", True)
                if (
                    echo_to_topic
                    and orig_topic
                    and orig_topic != target_topic
                    and not orig_topic.startswith("/inbox/")
                    and not orig_topic.startswith("/sys/")
                ):
                    # Mirror reply onto original shared topic so peers observe it without double-waking to_node
                    echo_msg = self._publish_locked(
                        topic=orig_topic,
                        text=text,
                        from_node=from_node,
                        from_agent=body.get("from_agent", ""),
                        to_node=to_node,
                        intent="notify",
                        correlation_id=orig_id,
                        lane=msg["lane"],
                        hop_count=hop_c,
                        max_hops=max_h,
                        exclude_nodes=[to_node] if to_node else None,
                        redacted_count=0,
                        status=msg["status"],
                        error=msg["error"],
                    )
            except PermissionError as pe:
                return {"ok": False, "error": str(pe), "loop_guard": True}, 429
            except ValueError as ve:
                return {"ok": False, "error": str(ve)}, 400

        return {
            "ok": True,
            "msg_id": msg["msg_id"],
            "topic": msg["topic"],
            "correlation_id": orig_id,
            "echo_msg_id": echo_msg["msg_id"] if echo_msg else "",
            "hop_count": msg["hop_count"],
        }, 200

    def poll_next(self, node_id, wait_sec=25.0, limit=1, include_buffered=False, capacity=None, claim_active=False, send_fn=None):
        """
        Long-poll next wake messages (and optionally buffered messages) for a node.
        Also atomically claims eligible messages from any queue_groups this node belongs to.
        Uses poll_seq superseding and rollback on send failure so dead sockets never steal messages.
        """
        nid = normalize_node_id(node_id)
        wait_val = safe_float(wait_sec, 25.0, 0.0, 55.0)
        non_blocking = wait_val <= 0.0
        deadline = time.time() + wait_val
        lim = safe_int(limit, 1, 1, 20)

        with self.lock:
            node = self.nodes.get(nid)
            if not node:
                res = {"ok": False, "error": f"Node not registered: {nid}"}
                if send_fn:
                    send_fn(res, status=404)
                return res, 404

            node["_poll_seq"] = int(node.get("_poll_seq", 0)) + 1
            my_seq = node["_poll_seq"]
            self.wake.notify_all()

            while True:
                if my_seq != node.get("_poll_seq"):
                    res = {"ok": True, "superseded": True, "messages": [], "buffered": []}
                    if send_fn:
                        send_fn(res, status=200)
                    return res, 200

                now = time.time()
                node["last_seen"] = now
                self._sync_node_activity_locked(node)

                if self.halted:
                    remaining = deadline - now
                    if remaining <= 0:
                        res = {
                            "ok": True,
                            "halted": True,
                            "halt_reason": self.halt_reason,
                            "messages": [],
                            "buffered": [],
                        }
                        if send_fn:
                            send_fn(res, status=200)
                        return res, 200
                    self.wake.wait(timeout=min(remaining, 10.0))
                    continue

                max_c = safe_int(node.get("max_concurrency", 1), 1, 1, 8)
                free_slots = max(0, max_c - len(node["active_msg_ids"])) if claim_active else lim
                avail = min(free_slots, capacity) if (claim_active and capacity is not None) else free_slots
                take_max = min(lim, avail) if claim_active else lim

                picked = []
                if take_max > 0:
                    busy_lanes = set(node["active_lanes"].values()) if claim_active else set()

                    # 1. Direct wake queue (lane-aware when claim_active=True)
                    wq = node["wake_queue"]
                    i = 0
                    while i < len(wq) and len(picked) < take_max:
                        mid = wq[i]
                        m = self.msg_index.get(mid)
                        if not m:
                            wq.pop(i)
                            continue
                        req_lane = str(m.get("lane", "")).strip()
                        if claim_active and req_lane and req_lane in busy_lanes:
                            i += 1
                            continue
                        wq.pop(i)
                        picked.append((m, None))
                        if claim_active:
                            assigned_lane = req_lane or ("default" if "default" not in busy_lanes else f"auto:{mid}")
                            busy_lanes.add(assigned_lane)
                            node["active_msg_ids"].append(mid)
                            node["active_lanes"][mid] = assigned_lane

                    # 2. Competing-consumer queue groups this node subscribes to
                    my_groups = [s["queue_group"] for s in (node.get("subscriptions") or []) if s.get("queue_group")]
                    for qg in my_groups:
                        if len(picked) >= take_max:
                            break
                        gq = self.group_queues.get(qg) or []
                        j = 0
                        while j < len(gq) and len(picked) < take_max:
                            mid = gq[j]
                            m = self.msg_index.get(mid)
                            if not m:
                                gq.pop(j)
                                continue
                            if m.get("from_node") == nid:
                                j += 1
                                continue
                            req_lane = str(m.get("lane", "")).strip()
                            if claim_active and req_lane and req_lane in busy_lanes:
                                j += 1
                                continue
                            gq.pop(j)
                            picked.append((m, qg))
                            if claim_active:
                                assigned_lane = req_lane or ("default" if "default" not in busy_lanes else f"auto:{mid}")
                                busy_lanes.add(assigned_lane)
                                node["active_msg_ids"].append(mid)
                                node["active_lanes"][mid] = assigned_lane

                # Buffered messages are passive peer context only:
                # NEVER wake a long-polling listener when picked (wake messages) is empty!
                # Only attach buffered items when genuinely woken by `picked`, or on an explicit
                # non-blocking peek (wait=0&include_buffered=1).
                buffered_out = []
                popped_b_ids = []
                should_drain_buffered = bool(picked) or (non_blocking and include_buffered)
                if should_drain_buffered and node["buffer_queue"]:
                    popped_b_ids = node["buffer_queue"][:50]
                    node["buffer_queue"] = node["buffer_queue"][len(popped_b_ids):]
                    for bmid in popped_b_ids:
                        bm = self.msg_index.get(bmid)
                        if bm:
                            buffered_out.append(dict(bm))

                if picked or (non_blocking and include_buffered and buffered_out):
                    self._sync_node_activity_locked(node)
                    msgs_out = []
                    for m, qg in picked:
                        mc = dict(m)
                        if qg:
                            mc["claimed_queue_group"] = qg
                        if claim_active and m["msg_id"] in node["active_lanes"]:
                            mc["assigned_lane"] = node["active_lanes"][m["msg_id"]]
                        msgs_out.append(mc)
                    res = {
                        "ok": True,
                        "node_id": nid,
                        "halted": False,
                        "messages": msgs_out,
                        "buffered": buffered_out,
                    }
                    if send_fn:
                        sent_ok = send_fn(res, status=200)
                        if not sent_ok:
                            # Roll back popped messages so live listener receives them
                            for m, qg in reversed(picked):
                                mid = m["msg_id"]
                                if claim_active:
                                    if mid in node["active_msg_ids"]:
                                        node["active_msg_ids"].remove(mid)
                                    node["active_lanes"].pop(mid, None)
                                if qg:
                                    self.group_queues.setdefault(qg, []).insert(0, mid)
                                else:
                                    node["wake_queue"].insert(0, mid)
                            if popped_b_ids:
                                node["buffer_queue"] = popped_b_ids + node["buffer_queue"]
                            self._sync_node_activity_locked(node)
                            self.wake.notify_all()
                            return res, 200
                    self.save_snapshot_locked()
                    return res, 200

                remaining = deadline - time.time()
                if remaining <= 0:
                    res = {
                        "ok": True,
                        "node_id": nid,
                        "halted": False,
                        "messages": [],
                        "buffered": [],
                    }
                    if send_fn:
                        send_fn(res, status=200)
                    return res, 200
                self.wake.wait(timeout=min(remaining, 10.0))

    def wait_request(self, msg_id, wait_sec=20.0):
        mid = str(msg_id or "").strip()
        deadline = time.time() + safe_float(wait_sec, 20.0, 0.0, 55.0)
        with self.lock:
            while True:
                req = self.requests.get(mid)
                if not req:
                    return {"ok": False, "error": f"Request not found: {mid}"}, 404
                if req["status"] in ("completed", "failed", "cancelled") or req["replies"]:
                    return {"ok": True, "request": dict(req)}, 200
                remaining = deadline - time.time()
                if remaining <= 0:
                    return {"ok": True, "request": dict(req)}, 200
                self.wake.wait(timeout=min(remaining, 10.0))

    def echo_topic(self, topic, limit=20):
        pat = normalize_topic(topic)
        if not pat:
            return {"ok": False, "error": "Invalid topic"}, 400
        lim = safe_int(limit, 20, 1, 200)
        with self.lock:
            matched = [m for m in self.messages if topic_matches(pat, m["topic"])][-lim:]
            return {
                "ok": True,
                "topic": pat,
                "count": len(matched),
                "messages": matched,
                "halted": self.halted,
            }, 200

    def list_topics(self):
        with self.lock:
            topics = [
                self._topic_summary_locked(t)
                for t in sorted(self.topics.values(), key=lambda x: x.get("updated_at", 0), reverse=True)
            ]
            return {"ok": True, "topics": topics, "halted": self.halted}, 200

    def list_nodes(self):
        with self.lock:
            nodes = [
                self._node_summary_locked(n)
                for n in sorted(self.nodes.values(), key=lambda x: x.get("last_seen", 0.0), reverse=True)
            ]
            return {"ok": True, "nodes": nodes, "halted": self.halted}, 200

    def set_halt(self, halted, reason="", by_node=""):
        with self.lock:
            self.halted = bool(halted)
            self.halt_reason = str(reason or "").strip()[:240] if halted else ""
            self.halted_at = int(time.time()) if halted else 0
            self.save_snapshot_locked()
            self.wake.notify_all()
            return {
                "ok": True,
                "halted": self.halted,
                "halt_reason": self.halt_reason,
                "by_node": by_node,
            }, 200

    # ------------------------------------------------------------------
    # HTTP Route Dispatcher (called from RelayHandler for /api/v3/bus/*)
    # ------------------------------------------------------------------

    def _is_authorized(self, handler, body=None, admin_only=False):
        auth = handler.headers.get("Authorization", "")
        cfg = self.cfg_provider() or {}
        admin_tok = os.environ.get("PAIR_ADMIN_TOKEN") or str(cfg.get("admin_token", "")).strip()
        if auth.startswith("Bearer ") and admin_tok and hmac.compare_digest(auth[7:].strip(), admin_tok):
            return True
        if admin_only:
            return False
        code = ""
        if auth.startswith("Bus "):
            code = auth[4:].strip()
        elif auth.startswith("Pair "):
            code = auth[5:].strip()
        elif handler.headers.get("X-Bus-Code"):
            code = handler.headers.get("X-Bus-Code", "").strip()
        elif handler.headers.get("X-Pair-Code"):
            code = handler.headers.get("X-Pair-Code", "").strip()
        elif isinstance(body, dict):
            code = str(body.get("bus_code") or body.get("pair_code") or "").strip()
        return self.is_valid_bus_code(code)

    def handle_get(self, handler, path, qs):
        if not self._is_authorized(handler):
            handler._send_json({"ok": False, "error": "Unauthorized (valid bus_code or admin token required)"}, status=401)
            return True

        if path == "/api/v3/bus/info":
            handler._send_json(self.get_info(), status=200)
            return True

        if path == "/api/v3/bus/topics":
            res, st = self.list_topics()
            handler._send_json(res, status=st)
            return True

        if path == "/api/v3/bus/nodes":
            res, st = self.list_nodes()
            handler._send_json(res, status=st)
            return True

        if path == "/api/v3/bus/echo":
            topic = (qs.get("topic") or ["/**"])[0]
            limit = safe_int((qs.get("limit") or ["20"])[0], 20, 1, 200)
            res, st = self.echo_topic(topic, limit=limit)
            handler._send_json(res, status=st)
            return True

        if path == "/api/v3/bus/next":
            node_id = (qs.get("node_id") or [""])[0]
            wait_sec = safe_float((qs.get("wait") or ["25"])[0], 25.0, 0.0, 55.0)
            limit = safe_int((qs.get("limit") or ["1"])[0], 1, 1, 20)
            include_buffered = (qs.get("include_buffered") or ["0"])[0] in ("1", "true", "yes")
            claim_active = (qs.get("claim_active") or ["0"])[0] in ("1", "true", "yes")
            cap = safe_int((qs.get("capacity") or ["0"])[0], 0, 0, 16) if "capacity" in qs else None
            self.poll_next(
                node_id,
                wait_sec=wait_sec,
                limit=limit,
                include_buffered=include_buffered,
                capacity=cap,
                claim_active=claim_active,
                send_fn=handler._send_json,
            )
            return True

        parts = [p for p in path.split("/") if p]
        if len(parts) == 5 and parts[:4] == ["api", "v3", "bus", "request"]:
            mid = urllib.parse.unquote(parts[4])
            wait_sec = safe_float((qs.get("wait") or ["20"])[0], 20.0, 0.0, 55.0)
            res, st = self.wait_request(mid, wait_sec=wait_sec)
            handler._send_json(res, status=st)
            return True

        handler._send_json({"ok": False, "error": "Unknown bus GET route"}, status=404)
        return True

    def handle_post(self, handler, path, body):
        if not self._is_authorized(handler, body=body):
            handler._send_json({"ok": False, "error": "Unauthorized (valid bus_code or admin token required)"}, status=401)
            return True

        if path == "/api/v3/bus/topics":
            res = self.create_topic(
                topic=body.get("topic", ""),
                description=body.get("description", ""),
                created_by=body.get("created_by", ""),
                retained_text=body.get("retained_text", ""),
                subscribe_creator=bool(body.get("subscribe_creator", True)),
            )
            handler._send_json(res, status=200 if res.get("ok") else 400)
            return True

        if path == "/api/v3/bus/nodes/register":
            res = self.register_node(body)
            status = 409 if res.get("conflict") else (200 if res.get("ok") else 400)
            handler._send_json(res, status=status)
            return True

        if path == "/api/v3/bus/nodes/sub":
            res = self.update_subscriptions(
                body.get("node_id", ""),
                add=body.get("add") or body.get("topics"),
                remove=body.get("remove"),
            )
            handler._send_json(res, status=200 if res.get("ok") else 400)
            return True

        if path == "/api/v3/bus/nodes/leave":
            res = self.unregister_node(body.get("node_id", ""))
            handler._send_json(res, status=200)
            return True

        if path == "/api/v3/bus/nodes/done":
            res = self.mark_node_done(body.get("node_id", ""), body.get("msg_id", ""))
            handler._send_json(res, status=200)
            return True

        if path == "/api/v3/bus/pub":
            res, st = self.publish(body)
            handler._send_json(res, status=st)
            return True

        if path == "/api/v3/bus/reply":
            res, st = self.reply(body)
            handler._send_json(res, status=st)
            return True

        if path == "/api/v3/bus/halt":
            res, st = self.set_halt(True, reason=body.get("reason", ""), by_node=body.get("from_node", ""))
            handler._send_json(res, status=st)
            return True

        if path == "/api/v3/bus/resume":
            res, st = self.set_halt(False, reason="", by_node=body.get("from_node", ""))
            handler._send_json(res, status=st)
            return True

        handler._send_json({"ok": False, "error": "Unknown bus POST route"}, status=404)
        return True
