#!/usr/bin/env python3
"""
Autonomous Claude Bus Worker (ROS-Style Node running on remote Claude server)
- Connects to local Relay Master (http://127.0.0.1:18790) using admin token.
- Uses ONLY this Claude server's own network (strict anti-ban isolation).
- Subscribes to one or more ROS Bus topics (with optional --queue-group) and runs
  concurrent `claude -p --output-format json --resume <session_id>` lanes.
- Loop-safe by default: automatically replies to `intent == "request"` or direct
  `to_node == self` messages; pure peer broadcasts (`intent == "notify"` without
  to_node) are logged/context-buffered unless `--react-notify` is explicitly set.
"""

import argparse
import concurrent.futures
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, SCRIPT_DIR)
import pair_pm_mcp as mcp  # noqa: E402

STOP_EVENT = threading.Event()


def find_claude_bin():
    for cand in (
        os.environ.get("CLAUDE_BIN", ""),
        os.path.expanduser("~/.local/bin/claude"),
        shutil.which("claude") or "",
        "/usr/local/bin/claude",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return "claude"


class ClaudeBusWorker:
    def __init__(self, args):
        self.node_id = args.node if args.node.startswith("/") else "/" + args.node
        self.topics = [t.strip() for t in args.topics.split(",") if t.strip()]
        self.queue_group = args.queue_group.strip()
        self.cwd = os.path.abspath(args.cwd or os.getcwd())
        self.model = args.model.strip()
        self.concurrency = max(1, min(4, int(args.concurrency)))
        self.react_notify = bool(args.react_notify)
        self.permission_mode = args.permission_mode.strip()
        self.claude_bin = find_claude_bin()

        self.lock = threading.Lock()
        self.lane_sessions = {}  # lane -> claude session_id
        self.active_count = 0
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=self.concurrency)

    def register(self, initial=False):
        subs = [{"topic": t, "delivery": "wake", "queue_group": self.queue_group} for t in self.topics]
        return mcp.api_call(
            "POST",
            "/api/v3/bus/nodes/register",
            {
                "node_id": self.node_id,
                "agent_type": "claude",
                "mode": "worker",
                "hostname": os.uname().nodename if hasattr(os, "uname") else "claude-host",
                "cwd": self.cwd,
                "model": self.model,
                "capabilities": ["claude", "review", "architecture", "code", "multi-lane"],
                "subscriptions": subs,
                "max_concurrency": self.concurrency,
                "initial": initial,
                "replay_last": 0,
            },
        )

    def _run_claude_turn(self, prompt, lane):
        with self.lock:
            sid = self.lane_sessions.get(lane, "") if not lane.startswith("auto:") else ""

        cmd = [self.claude_bin, "-p", "--output-format", "json"]
        if sid:
            cmd.extend(["--resume", sid])
        if self.model:
            cmd.extend(["--model", self.model])
        if self.permission_mode:
            cmd.extend(["--permission-mode", self.permission_mode])
        cmd.append(prompt)

        proc = subprocess.run(
            cmd,
            cwd=self.cwd,
            capture_output=True,
            text=True,
            timeout=600,
        )
        raw_out = (proc.stdout or "").strip()
        raw_err = (proc.stderr or "").strip()
        result_text = raw_out
        new_sid = sid
        if raw_out:
            try:
                parsed = json.loads(raw_out)
                if isinstance(parsed, dict):
                    result_text = str(parsed.get("result") or parsed.get("text") or raw_out).strip()
                    if parsed.get("session_id"):
                        new_sid = str(parsed["session_id"]).strip()
            except Exception:
                pass
        if new_sid and not lane.startswith("auto:"):
            with self.lock:
                self.lane_sessions[lane] = new_sid

        if proc.returncode != 0 and not result_text:
            raise RuntimeError(raw_err or f"claude exited with code {proc.returncode}")
        return result_text or "(empty response)"

    def _handle_message(self, msg, buffered):
        mid = msg.get("msg_id", "")
        topic = msg.get("topic", "")
        sender = msg.get("from_node", "unknown")
        intent = msg.get("intent", "notify")
        to_node = msg.get("to_node", "")
        lane = msg.get("assigned_lane") or msg.get("lane") or "default"
        hop = int(msg.get("hop_count", 0))
        max_hops = int(msg.get("max_hops", 6))

        try:
            # Loop-safe filter: only auto-execute on request, direct @mention, or explicit --react-notify
            is_direct = (to_node == self.node_id) or topic.startswith(f"/inbox{self.node_id}")
            should_run = (intent == "request") or is_direct or self.react_notify
            if not should_run:
                print(f"[ClaudeBus {self.node_id}] Observed notify on {topic} from {sender} (skipped auto-reply)", flush=True)
                return

            if hop >= max_hops:
                print(f"[ClaudeBus {self.node_id}] Hop limit reached ({hop}/{max_hops}) for {mid}, skipping.", flush=True)
                return

            ctx_lines = []
            if buffered:
                ctx_lines.append("Recent peer messages on subscribed topics:")
                for bm in buffered[-8:]:
                    ctx_lines.append(f"- [{bm.get('topic')}] {bm.get('from_node')}: {str(bm.get('text',''))[:400]}")
            ctx_block = ("\n".join(ctx_lines) + "\n\n") if ctx_lines else ""

            full_prompt = (
                f"{ctx_block}"
                f"[ROS Agent Bus Message]\n"
                f"Topic: {topic}\n"
                f"From: {sender} ({msg.get('from_agent') or 'agent'})\n"
                f"Intent: {intent}\n"
                f"Message ID: {mid}\n\n"
                f"{msg.get('text', '')}\n\n"
                f"Provide a concise, actionable technical response."
            )

            print(f"[ClaudeBus {self.node_id}] Processing {mid} (lane={lane}, from={sender}, topic={topic})", flush=True)
            reply_text = self._run_claude_turn(full_prompt, lane)

            # Reply if request or direct message (preventing reply loops on pure notifications)
            if intent == "request" or is_direct or self.react_notify:
                res = mcp.api_call(
                    "POST",
                    "/api/v3/bus/reply",
                    {
                        "msg_id": mid,
                        "from_node": self.node_id,
                        "from_agent": "claude",
                        "text": reply_text,
                        "status": "completed",
                        "echo_to_topic": True,
                    },
                )
                print(f"[ClaudeBus {self.node_id}] Replied to {mid}: ok={res.get('ok')}", flush=True)
        except Exception as e:
            print(f"[ClaudeBus {self.node_id}] Error handling {mid}: {e}", flush=True)
            if intent == "request":
                mcp.api_call(
                    "POST",
                    "/api/v3/bus/reply",
                    {
                        "msg_id": mid,
                        "from_node": self.node_id,
                        "from_agent": "claude",
                        "text": f"Claude worker error: {e}",
                        "status": "failed",
                        "error": str(e),
                        "echo_to_topic": False,
                    },
                )
        finally:
            mcp.api_call("POST", "/api/v3/bus/nodes/done", {"node_id": self.node_id, "msg_id": mid})
            with self.lock:
                self.active_count = max(0, self.active_count - 1)

    def run(self):
        reg = self.register(initial=True)
        if not reg.get("ok"):
            print(f"[ClaudeBus] Register failed: {reg}", file=sys.stderr, flush=True)
            sys.exit(1)
        print(
            f"[ClaudeBus] Online as {self.node_id} (concurrency={self.concurrency}, topics={self.topics}, group={self.queue_group or '-'})",
            flush=True,
        )

        hb_last = time.time()
        try:
            while not STOP_EVENT.is_set():
                if time.time() - hb_last > 18:
                    self.register(initial=False)
                    hb_last = time.time()

                with self.lock:
                    free = max(0, self.concurrency - self.active_count)
                if free <= 0:
                    time.sleep(0.5)
                    continue

                q = urllib.parse.urlencode(
                    {
                        "node_id": self.node_id,
                        "wait": "25",
                        "limit": str(free),
                        "capacity": str(free),
                        "claim_active": "1",
                    }
                )
                res = mcp.api_call("GET", f"/api/v3/bus/next?{q}", timeout=40)
                if not res.get("ok"):
                    time.sleep(2.0)
                    continue
                msgs = res.get("messages") or []
                buffered = res.get("buffered") or []
                for idx, m in enumerate(msgs):
                    with self.lock:
                        self.active_count += 1
                    self.executor.submit(self._handle_message, m, buffered if idx == 0 else [])
        finally:
            mcp.api_call("POST", "/api/v3/bus/nodes/leave", {"node_id": self.node_id})
            self.executor.shutdown(wait=False)
            print(f"[ClaudeBus] Node {self.node_id} left cleanly.", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Autonomous Claude ROS Bus Worker on remote Claude server")
    parser.add_argument("--node", default="/claude/worker", help="ROS node ID (e.g. /claude/reviewer)")
    parser.add_argument("--topics", required=True, help="Comma-separated topics to subscribe (e.g. /dryer/ble,/review/*)")
    parser.add_argument("--queue-group", default="", help="Optional competing-consumer queue group")
    parser.add_argument("--cwd", default="", help="Working directory for Claude CLI")
    parser.add_argument("--model", default="", help="Optional Claude model override")
    parser.add_argument("--concurrency", type=int, default=2, help="Parallel Claude lanes (1..4, default 2)")
    parser.add_argument("--permission-mode", default="", help="Optional Claude CLI --permission-mode")
    parser.add_argument("--react-notify", action="store_true", help="Also reply to broadcast notify messages")
    args = parser.parse_args()

    def _sig(_s, _f):
        STOP_EVENT.set()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    ClaudeBusWorker(args).run()


if __name__ == "__main__":
    main()
