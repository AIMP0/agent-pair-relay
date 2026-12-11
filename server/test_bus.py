#!/usr/bin/env python3
"""Automated end-to-end tests for Agent Pair Relay v3 ROS-Style Distributed Topic Bus."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

SERVER_DIR = os.path.dirname(os.path.realpath(__file__))
WORKER_SCRIPT = os.path.abspath(os.path.join(SERVER_DIR, "..", "worker", "pair_worker.mjs"))
sys.path.insert(0, SERVER_DIR)
import pair_pm_mcp as mcp  # noqa: E402


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def bus_req(base_url, bus_code, method, path, body=None, timeout=15):
    headers = {"Authorization": f"Bus {bus_code}", "X-Bus-Code": bus_code}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


class RosAgentBusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.port = free_port()
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.admin_token = "test-admin-token-v3-bus"
        env = dict(os.environ)
        env.update(
            PAIR_RELAY_HOST="127.0.0.1",
            PAIR_RELAY_PORT=str(cls.port),
            PAIR_RELAY_DIR=cls.tmpdir.name,
            PAIR_ADMIN_TOKEN=cls.admin_token,
        )
        cls.proc = subprocess.Popen(
            [sys.executable, os.path.join(SERVER_DIR, "relay_server.py")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(cls.base_url + "/health", timeout=1) as r:
                    data = json.loads(r.read().decode("utf-8"))
                    if data.get("ok") and data.get("version") == 3:
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("relay_server v3 failed to start")

        cls._orig_url = mcp.RELAY_URL
        cls._orig_env_tok = os.environ.get("PAIR_ADMIN_TOKEN")
        mcp.RELAY_URL = cls.base_url
        os.environ["PAIR_ADMIN_TOKEN"] = cls.admin_token

        info = mcp.handle_tool_call("bus_info", {})
        assert info.get("ok") and info.get("bus_code", "").startswith("BUS-"), info
        cls.bus_code = info["bus_code"]

    @classmethod
    def tearDownClass(cls):
        mcp.RELAY_URL = cls._orig_url
        if cls._orig_env_tok is None:
            os.environ.pop("PAIR_ADMIN_TOKEN", None)
        else:
            os.environ["PAIR_ADMIN_TOKEN"] = cls._orig_env_tok
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except Exception:
            cls.proc.kill()
        cls.tmpdir.cleanup()

    def test_01_claude_creates_topic_gemini_codex_bidirectional_talk(self):
        # 1. Claude defines shared topic /dryer/ble with a retained brief
        created = mcp.handle_tool_call(
            "bus_topic_create",
            {
                "topic": "/dryer/ble",
                "description": "BLE protocol collaboration",
                "retained_text": "Goal: align GATT notify packet format",
                "node_id": "/claude/pm",
            },
        )
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["topic"]["topic"], "/dryer/ble")

        # 2. Gemini and Codex join the topic and immediately receive topic_context (retained brief!)
        st, g_reg = bus_req(
            self.base_url,
            self.bus_code,
            "POST",
            "/api/v3/bus/nodes/register",
            {"node_id": "/gemini/ui", "agent_type": "gemini", "topics": ["/dryer/ble"], "replay_last": 5},
        )
        self.assertEqual(st, 200, g_reg)
        self.assertTrue(any(tc["topic"] == "/dryer/ble" and tc["retained"] for tc in g_reg["topic_context"]))

        st, x_reg = bus_req(
            self.base_url,
            self.bus_code,
            "POST",
            "/api/v3/bus/nodes/register",
            {"node_id": "/codex/fw", "agent_type": "codex", "topics": ["/dryer/ble"], "replay_last": 5},
        )
        self.assertEqual(st, 200, x_reg)

        # 3. Gemini finishes work and proactively notifies /dryer/ble -> BOTH Claude AND Codex wake up!
        st, g_pub = bus_req(
            self.base_url,
            self.bus_code,
            "POST",
            "/api/v3/bus/pub",
            {
                "topic": "/dryer/ble",
                "from_node": "/gemini/ui",
                "from_agent": "gemini",
                "intent": "notify",
                "text": "UI BLE parser finished and verified!",
            },
        )
        self.assertEqual(st, 200, g_pub)

        # Claude receives Gemini's completion notification
        c_poll = mcp.handle_tool_call("bus_poll", {"node_id": "/claude/pm", "wait_sec": 1})
        self.assertTrue(c_poll["ok"])
        self.assertEqual(len(c_poll["messages"]), 1)
        self.assertEqual(c_poll["messages"][0]["from_node"], "/gemini/ui")
        self.assertIn("UI BLE parser finished", c_poll["messages"][0]["text"])

        # Codex ALSO receives Gemini's message directly on /dryer/ble!
        st, x_poll = bus_req(self.base_url, self.bus_code, "GET", "/api/v3/bus/next?node_id=/codex/fw&wait=1&limit=5")
        self.assertEqual(st, 200)
        self.assertEqual(len(x_poll["messages"]), 1)
        self.assertEqual(x_poll["messages"][0]["from_node"], "/gemini/ui")

        # Gemini does NOT receive its own echo
        st, g_poll = bus_req(self.base_url, self.bus_code, "GET", "/api/v3/bus/next?node_id=/gemini/ui&wait=0&limit=5")
        self.assertEqual(len(g_poll["messages"]), 0)

    def test_02_bidirectional_request_reply_and_no_double_wake(self):
        # Gemini sends a reverse request to Claude on /dryer/ble (targeted to /claude/pm)
        st, req_pub = bus_req(
            self.base_url,
            self.bus_code,
            "POST",
            "/api/v3/bus/pub",
            {
                "topic": "/dryer/ble",
                "from_node": "/gemini/ui",
                "from_agent": "gemini",
                "to_node": "/claude/pm",
                "intent": "request",
                "text": "Please review my BLE parser diff",
            },
        )
        self.assertEqual(st, 200, req_pub)
        req_id = req_pub["msg_id"]

        # Targeted request to /claude/pm -> Claude wakes; Codex NEVER receives someone else's request!
        c_poll = mcp.handle_tool_call("bus_poll", {"node_id": "/claude/pm", "wait_sec": 1})
        self.assertEqual(len(c_poll["messages"]), 1)
        self.assertEqual(c_poll["messages"][0]["msg_id"], req_id)

        st, x_wake = bus_req(self.base_url, self.bus_code, "GET", "/api/v3/bus/next?node_id=/codex/fw&wait=0&include_buffered=0")
        self.assertEqual(len(x_wake["messages"]), 0)
        st, x_buf = bus_req(self.base_url, self.bus_code, "GET", "/api/v3/bus/next?node_id=/codex/fw&wait=0&include_buffered=1")
        self.assertEqual(len(x_buf["buffered"]), 0)

        # Claude replies via bus_reply (with echo_to_topic=True) -> Gemini wakes ONCE, not twice!
        rep = mcp.handle_tool_call(
            "bus_reply",
            {"node_id": "/claude/pm", "msg_id": req_id, "text": "LGTM! Ship it.", "echo_to_topic": True},
        )
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(rep["hop_count"], 1)

        # Request tracker shows completed reply
        st, w_req = bus_req(self.base_url, self.bus_code, "GET", f"/api/v3/bus/request/{req_id}?wait=1")
        self.assertEqual(st, 200)
        self.assertEqual(w_req["request"]["status"], "completed")
        self.assertEqual(w_req["request"]["replies"][0]["text"], "LGTM! Ship it.")

        # Gemini receives exactly ONE wake message (not duplicated by echo_to_topic!)
        st, g_poll = bus_req(self.base_url, self.bus_code, "GET", "/api/v3/bus/next?node_id=/gemini/ui&wait=1&limit=10")
        self.assertEqual(len(g_poll["messages"]), 1, g_poll["messages"])
        self.assertEqual(g_poll["messages"][0]["text"], "LGTM! Ship it.")

    def test_03_multi_agent_queue_group_and_multi_lane_concurrency(self):
        # Register TWO Gemini worker nodes in the same competing-consumer queue group "gemini-pool"
        for nid in ("/gemini/pool-1", "/gemini/pool-2"):
            st, r = bus_req(
                self.base_url,
                self.bus_code,
                "POST",
                "/api/v3/bus/nodes/register",
                {
                    "node_id": nid,
                    "agent_type": "gemini",
                    "mode": "worker",
                    "max_concurrency": 3,
                    "subscriptions": [{"topic": "/work/tasks", "delivery": "wake", "queue_group": "gemini-pool"}],
                },
            )
            self.assertEqual(st, 200, r)

        # Claude publishes 3 parallel tasks onto /work/tasks
        mids = []
        for i in range(3):
            res = mcp.handle_tool_call(
                "bus_request",
                {"topic": "/work/tasks", "text": f"parallel job {i+1}", "wait": False},
            )
            self.assertTrue(res["ok"], res)
            mids.append(res["msg_id"])

        # pool-1 claims 2 with capacity=2; pool-2 claims the remaining 1 -> NO duplicates!
        st, p1 = bus_req(
            self.base_url, self.bus_code, "GET",
            "/api/v3/bus/next?node_id=/gemini/pool-1&wait=1&limit=2&capacity=2&claim_active=1",
        )
        st2, p2 = bus_req(
            self.base_url, self.bus_code, "GET",
            "/api/v3/bus/next?node_id=/gemini/pool-2&wait=1&limit=2&capacity=2&claim_active=1",
        )
        self.assertEqual(st, 200)
        self.assertEqual(st2, 200)
        claimed = [m["msg_id"] for m in p1["messages"]] + [m["msg_id"] for m in p2["messages"]]
        self.assertEqual(len(claimed), 3)
        self.assertEqual(set(claimed), set(mids))

    def test_04_wildcard_subscriptions_and_loop_guard_and_halt(self):
        # Register a monitor node subscribed to /proj/**
        st, _ = bus_req(
            self.base_url,
            self.bus_code,
            "POST",
            "/api/v3/bus/nodes/register",
            {"node_id": "/claude/watch", "agent_type": "claude", "topics": ["/proj/**"]},
        )
        self.assertEqual(st, 200)

        mcp.handle_tool_call("bus_pub", {"node_id": "/claude/pm", "topic": "/proj/a/b", "text": "deep event"})
        st, wp = bus_req(self.base_url, self.bus_code, "GET", "/api/v3/bus/next?node_id=/claude/watch&wait=1")
        self.assertEqual(len(wp["messages"]), 1)
        self.assertEqual(wp["messages"][0]["topic"], "/proj/a/b")

        # Loop Guard: hop_count > max_hops must be rejected with HTTP 429
        st, blocked = bus_req(
            self.base_url,
            self.bus_code,
            "POST",
            "/api/v3/bus/pub",
            {"topic": "/proj/a/b", "from_node": "/gemini/ui", "text": "infinite loop!", "hop_count": 7, "max_hops": 6},
        )
        self.assertEqual(st, 429, blocked)
        self.assertTrue(blocked.get("loop_guard"))

        # Halt / Resume
        h = mcp.handle_tool_call("bus_halt", {"reason": "test halt"})
        self.assertTrue(h["ok"] and h["halted"])
        mcp.handle_tool_call("bus_pub", {"node_id": "/claude/pm", "topic": "/proj/a/b", "text": "queued during halt"})
        st, while_halted = bus_req(self.base_url, self.bus_code, "GET", "/api/v3/bus/next?node_id=/claude/watch&wait=0.2")
        self.assertTrue(while_halted.get("halted"))
        self.assertEqual(len(while_halted["messages"]), 0)

        r = mcp.handle_tool_call("bus_resume", {})
        self.assertTrue(r["ok"] and not r["halted"])
        st, after_resume = bus_req(self.base_url, self.bus_code, "GET", "/api/v3/bus/next?node_id=/claude/watch&wait=1")
        self.assertEqual(len(after_resume["messages"]), 1)
        self.assertEqual(after_resume["messages"][0]["text"], "queued during halt")

    def test_05_node_cli_local_redaction_on_bus_pub(self):
        # Invoke real Node.js pair_worker.mjs bus-pub against local test server with sensitive strings
        cmd = [
            "node",
            WORKER_SCRIPT,
            "bus-pub",
            "--relay-url",
            self.base_url,
            "--code",
            self.bus_code,
            "--node",
            "/gemini/cli-test",
            "--agent",
            "gemini",
            "--topic",
            "/dryer/redaction",
            "--text",
            "Done! proxy http://127.0.0.1:7897 ip 8.8.8.8 api_key=sk-proj-1234567890abcdef12345678",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        out = json.loads(proc.stdout)
        self.assertTrue(out["ok"], out)
        self.assertGreaterEqual(out["redacted_count"], 3)

        echo = mcp.handle_tool_call("bus_echo", {"topic": "/dryer/redaction", "limit": 5})
        self.assertTrue(echo["ok"])
        txt = echo["messages"][-1]["text"]
        self.assertNotIn("7897", txt)
        self.assertNotIn("8.8.8.8", txt)
        self.assertNotIn("sk-proj-1234567890", txt)
        self.assertIn("[REDACTED", txt)

    def test_06_targeted_request_isolation_buffered_no_wake_and_node_conflict(self):
        # 1. Two Gemini nodes join the same shared topic with distinct session_ids
        st, r_a = bus_req(
            self.base_url, self.bus_code, "POST", "/api/v3/bus/nodes/register",
            {"node_id": "/gemini/iso-a", "session_id": "sess-a1", "agent_type": "gemini", "topics": ["/iso/work"]},
        )
        self.assertEqual(st, 200, r_a)
        st, r_b = bus_req(
            self.base_url, self.bus_code, "POST", "/api/v3/bus/nodes/register",
            {"node_id": "/gemini/iso-b", "session_id": "sess-b1", "agent_type": "gemini", "topics": ["/iso/work"]},
        )
        self.assertEqual(st, 200, r_b)

        # 2. Claude publishes a targeted request ONLY for /gemini/iso-a on /iso/work
        st, req = bus_req(
            self.base_url, self.bus_code, "POST", "/api/v3/bus/pub",
            {
                "topic": "/iso/work",
                "from_node": "/claude/pm",
                "to_node": "/gemini/iso-a",
                "intent": "request",
                "text": "ONLY iso-a: edit backend task",
            },
        )
        self.assertEqual(st, 200, req)

        # /gemini/iso-b MUST NOT wake AND MUST NOT receive it in buffered!
        st, b_poll = bus_req(
            self.base_url, self.bus_code, "GET",
            "/api/v3/bus/next?node_id=/gemini/iso-b&wait=0.3&include_buffered=1",
        )
        self.assertEqual(st, 200)
        self.assertEqual(b_poll["messages"], [])
        self.assertEqual(b_poll["buffered"], [])

        # Newly joined /gemini/iso-c MUST NOT see iso-a's private request in topic_context replay
        st, r_c = bus_req(
            self.base_url, self.bus_code, "POST", "/api/v3/bus/nodes/register",
            {"node_id": "/gemini/iso-c", "session_id": "sess-c1", "agent_type": "gemini", "topics": ["/iso/work"], "replay_last": 10},
        )
        self.assertEqual(st, 200, r_c)
        replayed_texts = [m["text"] for tc in r_c["topic_context"] for m in tc.get("recent_messages", [])]
        self.assertFalse(any("ONLY iso-a" in t for t in replayed_texts), replayed_texts)

        # 3. Targeted notify to /gemini/iso-a buffers on /gemini/iso-b WITHOUT waking long-poll!
        st, ntf = bus_req(
            self.base_url, self.bus_code, "POST", "/api/v3/bus/pub",
            {
                "topic": "/iso/work",
                "from_node": "/claude/pm",
                "to_node": "/gemini/iso-a",
                "intent": "notify",
                "text": "FYI status update for iso-a",
            },
        )
        self.assertEqual(st, 200, ntf)
        t0 = time.time()
        st, b_long = bus_req(
            self.base_url, self.bus_code, "GET",
            "/api/v3/bus/next?node_id=/gemini/iso-b&wait=0.4&include_buffered=1",
        )
        elapsed = time.time() - t0
        self.assertEqual(st, 200)
        self.assertGreaterEqual(elapsed, 0.35, "Long-poll must not wake early for buffered-only peer notify")
        self.assertEqual(b_long["messages"], [])
        self.assertEqual(b_long["buffered"], [])

        # When /gemini/iso-b DOES get its own wake message, buffered context rides along!
        st, b_req = bus_req(
            self.base_url, self.bus_code, "POST", "/api/v3/bus/pub",
            {
                "topic": "/iso/work",
                "from_node": "/claude/pm",
                "to_node": "/gemini/iso-b",
                "intent": "request",
                "text": "ONLY iso-b: run task B",
            },
        )
        self.assertEqual(st, 200, b_req)
        st, b_woken = bus_req(
            self.base_url, self.bus_code, "GET",
            "/api/v3/bus/next?node_id=/gemini/iso-b&wait=1&include_buffered=1",
        )
        self.assertEqual(st, 200)
        self.assertEqual(len(b_woken["messages"]), 1)
        self.assertIn("ONLY iso-b", b_woken["messages"][0]["text"])
        self.assertEqual(len(b_woken["buffered"]), 1)
        self.assertIn("FYI status update", b_woken["buffered"][0]["text"])

        # 4. Duplicate online node name from another session -> HTTP 409 + suggested_node_id
        st, conflict = bus_req(
            self.base_url, self.bus_code, "POST", "/api/v3/bus/nodes/register",
            {"node_id": "/gemini/iso-a", "session_id": "sess-intruder", "agent_type": "gemini", "topics": ["/iso/work"]},
        )
        self.assertEqual(st, 409, conflict)
        self.assertTrue(conflict.get("conflict"))
        self.assertEqual(conflict.get("suggested_node_id"), "/gemini/iso-a-2")

        # Same session re-register -> 200 OK
        st, same_ok = bus_req(
            self.base_url, self.bus_code, "POST", "/api/v3/bus/nodes/register",
            {"node_id": "/gemini/iso-a", "session_id": "sess-a1", "agent_type": "gemini", "topics": ["/iso/work"]},
        )
        self.assertEqual(st, 200, same_ok)

        # Explicit force=True takeover -> 200 OK
        st, forced = bus_req(
            self.base_url, self.bus_code, "POST", "/api/v3/bus/nodes/register",
            {"node_id": "/gemini/iso-a", "session_id": "sess-intruder", "force": True, "agent_type": "gemini", "topics": ["/iso/work"]},
        )
        self.assertEqual(st, 200, forced)


if __name__ == "__main__":
    unittest.main(verbosity=2)
