#!/usr/bin/env python3
"""Automated tests for Agent Pair Relay v2 single-room concurrency, lanes, batching, and legacy compat."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request

SERVER_DIR = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, SERVER_DIR)
import pair_pm_mcp as mcp  # noqa: E402


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def worker_req(base_url, code, method, path, body=None, timeout=15):
    headers = {"Authorization": f"Pair {code}", "X-Pair-Code": code}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class SingleRoomConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.port = free_port()
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.admin_token = "test-admin-token-1234567890"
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
                    if data.get("ok"):
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("relay_server failed to start")

        cls._orig_url = mcp.RELAY_URL
        cls._orig_env_tok = os.environ.get("PAIR_ADMIN_TOKEN")
        mcp.RELAY_URL = cls.base_url
        os.environ["PAIR_ADMIN_TOKEN"] = cls.admin_token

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

    def _create_room(self, label="test", concurrency=3, legacy=False):
        r = mcp.handle_tool_call("pair_create", {"label": label, "expected_worker": "gemini"})
        self.assertTrue(r["ok"], r)
        code = r["room"]["pair_code"]
        reg_body = {
            "worker_id": f"w-{label}",
            "worker_type": "gemini",
            "worker_mode": "worker",
            "hostname": "test-host",
            "cwd": "~/work",
        }
        if not legacy:
            reg_body["max_concurrency"] = concurrency
            reg_body["initial"] = True
        reg = worker_req(self.base_url, code, "POST", "/api/v2/worker/register", reg_body)
        self.assertTrue(reg["ok"], reg)
        return code, reg_body["worker_id"]

    def test_01_auto_parallel_batch_and_default_reuse(self):
        code, wid = self._create_room("batch", concurrency=3)

        # Dispatch 3 tasks in one batch without waiting
        batch = mcp.handle_tool_call(
            "pair_send_batch",
            {
                "pair_code": code,
                "wait": False,
                "tasks": [{"prompt": "task 1"}, {"prompt": "task 2"}, {"prompt": "task 3"}],
            },
        )
        self.assertTrue(batch["ok"], batch)
        tids = batch["task_ids"]
        self.assertEqual(len(tids), 3)

        # Worker claims all 3 immediately in parallel!
        c1 = worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=1&worker_id={wid}&capacity=3")
        c2 = worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=1&worker_id={wid}&capacity=2")
        c3 = worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=1&worker_id={wid}&capacity=1")
        self.assertEqual(c1["task"]["task_id"], tids[0])
        self.assertEqual(c2["task"]["task_id"], tids[1])
        self.assertEqual(c3["task"]["task_id"], tids[2])
        # First task takes 'default'; parallel siblings get isolated auto:<tid> lanes
        self.assertEqual(c1["task"]["assigned_lane"], "default")
        self.assertTrue(c2["task"]["assigned_lane"].startswith("auto:"))
        self.assertTrue(c3["task"]["assigned_lane"].startswith("auto:"))

        st = mcp.handle_tool_call("pair_status", {"pair_code": code})
        self.assertEqual(st["room"]["worker"]["active_count"], 3)
        self.assertEqual(st["room"]["worker"]["max_concurrency"], 3)
        self.assertEqual(len(st["room"]["running_tasks"]), 3)

        # Complete auto tasks first with their own conv IDs -> must NOT overwrite default conversation_id
        worker_req(self.base_url, code, "POST", "/api/v2/worker/event", {
            "task_id": tids[1], "type": "completed", "response": "resp-2", "conversation_id": "conv-auto-2",
        })
        worker_req(self.base_url, code, "POST", "/api/v2/worker/event", {
            "task_id": tids[0], "type": "completed", "response": "resp-1", "conversation_id": "conv-main-1",
        })
        worker_req(self.base_url, code, "POST", "/api/v2/worker/event", {
            "task_id": tids[2], "type": "completed", "response": "resp-3", "conversation_id": "conv-auto-3",
        })

        pm = mcp.handle_tool_call("pair_poll_many", {"pair_code": code, "task_ids": tids, "wait_sec": 2, "mode": "all"})
        self.assertTrue(pm["ok"] and pm["all_done"], pm)
        self.assertEqual({t["response"] for t in pm["tasks"]}, {"resp-1", "resp-2", "resp-3"})

        st2 = mcp.handle_tool_call("pair_status", {"pair_code": code})
        self.assertEqual(st2["room"]["worker"]["active_count"], 0)
        self.assertFalse(st2["room"]["worker"]["busy"])
        self.assertEqual(st2["room"]["worker"]["conversation_id"], "conv-main-1")

        # Next sequential task should reuse 'default' lane
        s4 = mcp.handle_tool_call("pair_send", {"pair_code": code, "prompt": "follow-up", "wait": False})
        c4 = worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=1&worker_id={wid}&capacity=3")
        self.assertEqual(c4["task"]["task_id"], s4["task_id"])
        self.assertEqual(c4["task"]["assigned_lane"], "default")

    def test_02_lane_serialization_without_hol_blocking(self):
        code, wid = self._create_room("lanes", concurrency=3)
        s1 = mcp.handle_tool_call("pair_send", {"pair_code": code, "prompt": "ui-1", "lane": "ui", "wait": False})
        s2 = mcp.handle_tool_call("pair_send", {"pair_code": code, "prompt": "ui-2", "lane": "ui", "wait": False})
        s3 = mcp.handle_tool_call("pair_send", {"pair_code": code, "prompt": "api-1", "lane": "api", "wait": False})

        # Claim 1 -> ui-1
        c1 = worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=1&worker_id={wid}&capacity=3")
        self.assertEqual(c1["task"]["task_id"], s1["task_id"])
        self.assertEqual(c1["task"]["assigned_lane"], "ui")

        # Claim 2 -> must SKIP ui-2 (lane 'ui' is busy!) and immediately dispatch api-1 (no HOL blocking!)
        c2 = worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=1&worker_id={wid}&capacity=2")
        self.assertEqual(c2["task"]["task_id"], s3["task_id"])
        self.assertEqual(c2["task"]["assigned_lane"], "api")

        # Claim 3 while ui-1 is still running -> nothing eligible (ui-2 blocked)
        c3 = worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=0.2&worker_id={wid}&capacity=1")
        self.assertIsNone(c3["task"])

        # Complete ui-1 in background while long-poll waits -> ui-2 wakes up immediately!
        def finish_ui1():
            time.sleep(0.25)
            worker_req(self.base_url, code, "POST", "/api/v2/worker/event", {
                "task_id": s1["task_id"], "type": "completed", "response": "ui-1-done", "conversation_id": "conv-ui",
            })

        t = threading.Thread(target=finish_ui1)
        t.start()
        t0 = time.time()
        c4 = worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=5&worker_id={wid}&capacity=1")
        elapsed = time.time() - t0
        t.join()
        self.assertIsNotNone(c4["task"])
        self.assertEqual(c4["task"]["task_id"], s2["task_id"])
        self.assertEqual(c4["task"]["assigned_lane"], "ui")
        self.assertLess(elapsed, 2.5)

        # Complete remaining and verify per-lane reset
        worker_req(self.base_url, code, "POST", "/api/v2/worker/event", {
            "task_id": s3["task_id"], "type": "completed", "response": "api-1-done", "conversation_id": "conv-api",
        })
        worker_req(self.base_url, code, "POST", "/api/v2/worker/event", {
            "task_id": s2["task_id"], "type": "completed", "response": "ui-2-done", "conversation_id": "conv-ui",
        })
        rst = mcp.handle_tool_call("pair_new_session", {"pair_code": code, "lane": "ui"})
        self.assertTrue(rst["ok"] and rst["lane"] == "ui" and rst["lane_reset_nonce"] == 1)
        st = mcp.handle_tool_call("pair_status", {"pair_code": code})
        self.assertNotIn("ui", st["room"]["worker"]["lane_conversations"])
        self.assertEqual(st["room"]["worker"]["lane_conversations"].get("api"), "conv-api")

    def test_03_targeted_cancel_during_parallel(self):
        code, wid = self._create_room("cancel", concurrency=3)
        s1 = mcp.handle_tool_call("pair_send", {"pair_code": code, "prompt": "p1", "lane": "l1", "wait": False})
        s2 = mcp.handle_tool_call("pair_send", {"pair_code": code, "prompt": "p2", "lane": "l2", "wait": False})
        s3 = mcp.handle_tool_call("pair_send", {"pair_code": code, "prompt": "p3-queued", "lane": "l1", "wait": False})

        worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=1&worker_id={wid}&capacity=3")
        worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=1&worker_id={wid}&capacity=2")

        # Cancel queued task s3 directly
        c_q = mcp.handle_tool_call("pair_cancel", {"pair_code": code, "task_id": s3["task_id"]})
        self.assertTrue(c_q["ok"])
        self.assertIn(s3["task_id"], c_q["cancelled_queued_task_ids"])

        # Cancel only running task s1
        c_r = mcp.handle_tool_call("pair_cancel", {"pair_code": code, "task_id": s1["task_id"]})
        self.assertTrue(c_r["ok"])
        self.assertEqual(c_r["cancelling_task_ids"], [s1["task_id"]])

        # Worker polling with capacity=0 still receives the cancel signal immediately!
        nxt = worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=2&worker_id={wid}&capacity=0")
        self.assertEqual(nxt["control"]["cancel_task_ids"], [s1["task_id"]])
        self.assertIsNone(nxt["task"])

    def test_04_legacy_worker_compat_no_task_steal(self):
        code, wid = self._create_room("legacy", legacy=True)
        s1 = mcp.handle_tool_call("pair_send", {"pair_code": code, "prompt": "leg-1", "wait": False})
        s2 = mcp.handle_tool_call("pair_send", {"pair_code": code, "prompt": "leg-2", "wait": False})

        # Legacy worker claims task 1 without capacity param
        c1 = worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=1&worker_id={wid}")
        self.assertEqual(c1["task"]["task_id"], s1["task_id"])

        # Legacy cancelWatcher polls /next without capacity param while task 1 is active -> MUST NOT steal task 2!
        c_watch = worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=0.2&worker_id={wid}")
        self.assertIsNone(c_watch["task"])

        # Complete task 1 -> now legacy worker gets task 2 cleanly
        worker_req(self.base_url, code, "POST", "/api/v2/worker/event", {
            "task_id": s1["task_id"], "type": "completed", "response": "done-1",
        })
        c2 = worker_req(self.base_url, code, "GET", f"/api/v2/worker/next?wait=1&worker_id={wid}")
        self.assertEqual(c2["task"]["task_id"], s2["task_id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
