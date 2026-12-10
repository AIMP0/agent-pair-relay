#!/usr/bin/env python3
"""
CLI helper for Claude PM / ROS Agent Bus on remote Claude server:
  Legacy v2 Room commands:
    pair-pm create [--label NAME] [--worker gemini|codex]
    pair-pm bind <PAIR_CODE>
    pair-pm list | status | send | poll | wait | history | cancel | new | close

  ROS-Style Distributed Topic Bus (v3) commands:
    pair-pm bus info
    pair-pm bus topic <topic> [--desc TEXT] [--retain TEXT] [--node NODE]
    pair-pm bus join [--node NODE] [--topics /a,/b] [--delivery wake|buffer] [--queue-group G]
    pair-pm bus sub [--node NODE] [--delivery wake|buffer] [--queue-group G] <topic...>
    pair-pm bus unsub [--node NODE] <topic...>
    pair-pm bus pub [--node NODE] [--topic T] [--to NODE] [--intent notify|request|reply|event] [--lane L] [--retain] <text...>
    pair-pm bus request [--node NODE] [--topic T] [--to NODE] [--lane L] [--no-wait] [--timeout SEC] <text...>
    pair-pm bus reply [--node NODE] [--msg-id ID] [--topic T] [--no-echo] <text...>
    pair-pm bus listen [--node NODE] [--timeout SEC] [--include-buffered]   # --timeout 0 waits forever (zero idle tokens!)
    pair-pm bus topics | nodes | echo [topic] [limit]
    pair-pm bus halt [reason...] | resume

Each SSH/TTY terminal keeps its own bound default pair_code and bus node_id in ~/.cache/agent-pair/.
"""

import argparse
import hashlib
import json
import os
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, SCRIPT_DIR)
import pair_pm_mcp as mcp  # noqa: E402

CACHE_DIR = os.path.expanduser("~/.cache/agent-pair")


def _terminal_key():
    key = ""
    for fd in (0, 1, 2):
        try:
            key = os.ttyname(fd)
            break
        except Exception:
            pass
    if not key:
        key = os.environ.get("SSH_TTY") or os.environ.get("TMUX_PANE") or f"ppid-{os.getppid()}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def terminal_binding_file(ext="code"):
    os.makedirs(CACHE_DIR, exist_ok=True)
    return os.path.join(CACHE_DIR, f"term-{_terminal_key()}.{ext}")


def load_saved_code():
    if os.environ.get("PAIR_CODE"):
        return os.environ["PAIR_CODE"].strip().upper()
    path = terminal_binding_file("code")
    if os.path.exists(path):
        try:
            return open(path, "r", encoding="utf-8").read().strip().upper()
        except Exception:
            return ""
    return ""


def save_code(code):
    try:
        with open(terminal_binding_file("code"), "w", encoding="utf-8") as f:
            f.write(code.strip().upper())
    except Exception:
        pass


def load_saved_node():
    if os.environ.get("BUS_NODE_ID"):
        return os.environ["BUS_NODE_ID"].strip()
    path = terminal_binding_file("node")
    if os.path.exists(path):
        try:
            return open(path, "r", encoding="utf-8").read().strip()
        except Exception:
            return ""
    return ""


def save_node(nid):
    try:
        with open(terminal_binding_file("node"), "w", encoding="utf-8") as f:
            f.write(nid.strip())
    except Exception:
        pass


def handle_bus_cmd(args):
    bcmd = args.bus_cmd
    node_id = getattr(args, "node", "") or load_saved_node() or "/claude/pm"
    mcp.DEFAULT_BUS_NODE_ID = node_id

    if bcmd == "info":
        return mcp.handle_tool_call("bus_info", {"node_id": node_id})

    if bcmd == "topic":
        res = mcp.handle_tool_call(
            "bus_topic_create",
            {
                "topic": args.topic,
                "description": args.desc,
                "retained_text": args.retain,
                "node_id": node_id,
            },
        )
        if res.get("ok"):
            save_node(res.get("default_node_id") or node_id)
        return res

    if bcmd == "join":
        topics = [x.strip() for x in (args.topics or "").split(",") if x.strip()]
        res = mcp.handle_tool_call(
            "bus_join",
            {
                "node_id": node_id,
                "topics": topics,
                "delivery": args.delivery,
                "queue_group": args.queue_group,
                "replay_last": args.replay,
            },
        )
        if res.get("ok"):
            save_node(res.get("default_node_id") or node_id)
        return res

    if bcmd == "sub":
        return mcp.handle_tool_call(
            "bus_sub",
            {
                "node_id": node_id,
                "topics": args.topics,
                "delivery": args.delivery,
                "queue_group": args.queue_group,
            },
        )

    if bcmd == "unsub":
        return mcp.handle_tool_call("bus_unsub", {"node_id": node_id, "topics": args.topics})

    if bcmd == "pub":
        text = " ".join(args.text).strip()
        if args.file:
            text = open(args.file, "r", encoding="utf-8").read().strip()
        return mcp.handle_tool_call(
            "bus_pub",
            {
                "node_id": node_id,
                "topic": args.topic,
                "to_node": args.to,
                "intent": args.intent,
                "lane": args.lane,
                "retain": args.retain,
                "text": text,
            },
        )

    if bcmd == "request":
        text = " ".join(args.text).strip()
        if args.file:
            text = open(args.file, "r", encoding="utf-8").read().strip()
        return mcp.handle_tool_call(
            "bus_request",
            {
                "node_id": node_id,
                "topic": args.topic,
                "to_node": args.to,
                "lane": args.lane,
                "wait": not args.no_wait,
                "timeout_sec": args.timeout,
                "text": text,
            },
        )

    if bcmd == "reply":
        text = " ".join(args.text).strip()
        if args.file:
            text = open(args.file, "r", encoding="utf-8").read().strip()
        return mcp.handle_tool_call(
            "bus_reply",
            {
                "node_id": node_id,
                "msg_id": args.msg_id,
                "topic": args.topic,
                "to_node": args.to,
                "echo_to_topic": not args.no_echo,
                "text": text,
            },
        )

    if bcmd == "listen":
        timeout = int(args.timeout)
        infinite = timeout <= 0
        deadline = float("inf") if infinite else (time.time() + max(1, timeout))
        while infinite or time.time() < deadline:
            step = 25 if infinite else min(25, max(1, int(deadline - time.time())))
            res = mcp.handle_tool_call(
                "bus_poll",
                {
                    "node_id": node_id,
                    "wait_sec": step,
                    "limit": args.limit,
                    "include_buffered": args.include_buffered,
                },
            )
            if not res.get("ok"):
                return res
            if res.get("superseded"):
                return {"ok": True, "status": "superseded", "node_id": node_id}
            if res.get("messages") or (args.include_buffered and res.get("buffered")):
                return {
                    "ok": True,
                    "status": "messages",
                    "node_id": node_id,
                    "messages": res.get("messages", []),
                    "buffered": res.get("buffered", []),
                }
        return {"ok": True, "status": "timeout", "node_id": node_id, "messages": [], "buffered": []}

    if bcmd == "topics":
        return mcp.handle_tool_call("bus_topics", {})

    if bcmd == "nodes":
        return mcp.handle_tool_call("bus_nodes", {})

    if bcmd == "echo":
        return mcp.handle_tool_call("bus_echo", {"topic": args.topic, "limit": args.limit})

    if bcmd == "halt":
        return mcp.handle_tool_call("bus_halt", {"node_id": node_id, "reason": " ".join(args.reason)})

    if bcmd == "resume":
        return mcp.handle_tool_call("bus_resume", {"node_id": node_id})

    return {"ok": False, "error": f"Unknown bus subcommand: {bcmd}"}


def main():
    parser = argparse.ArgumentParser(prog="pair-pm", description="Claude PM & ROS Agent Bus CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # v2 legacy room commands
    p_create = sub.add_parser("create", help="Create a new pair room & generate pair code")
    p_create.add_argument("--label", default="", help="Label for this worker pair")
    p_create.add_argument("--worker", default="", choices=["", "gemini", "codex"], help="Expected worker type")

    p_bind = sub.add_parser("bind", help="Bind an existing pair code to this terminal")
    p_bind.add_argument("code")

    sub.add_parser("list", help="List all active paired rooms")

    p_status = sub.add_parser("status", help="Show room status")
    p_status.add_argument("--code", default="")

    p_send = sub.add_parser("send", help="Send a task to the paired worker")
    p_send.add_argument("--code", default="")
    p_send.add_argument("--lane", default="")
    p_send.add_argument("--no-wait", action="store_true")
    p_send.add_argument("--timeout", type=int, default=240)
    p_send.add_argument("--new-session", action="store_true")
    p_send.add_argument("--model", default="")
    p_send.add_argument("--cwd", default="")
    p_send.add_argument("prompt", nargs="+")

    p_poll = sub.add_parser("poll", help="Poll a running task")
    p_poll.add_argument("--code", default="")
    p_poll.add_argument("task_id")
    p_poll.add_argument("wait_sec", nargs="?", type=int, default=15)

    p_wait = sub.add_parser("wait", help="Wait for multiple parallel tasks")
    p_wait.add_argument("--code", default="")
    p_wait.add_argument("--any", action="store_true")
    p_wait.add_argument("--timeout", type=int, default=240)
    p_wait.add_argument("task_ids", nargs="*")

    p_hist = sub.add_parser("history", help="View room shared history")
    p_hist.add_argument("--code", default="")
    p_hist.add_argument("limit", nargs="?", type=int, default=10)

    p_cancel = sub.add_parser("cancel", help="Cancel running task(s)")
    p_cancel.add_argument("--code", default="")
    p_cancel.add_argument("--task-id", default="")
    p_cancel.add_argument("--lane", default="")
    p_cancel.add_argument("--all", action="store_true")

    p_new = sub.add_parser("new", help="Start a fresh worker session")
    p_new.add_argument("--code", default="")
    p_new.add_argument("--lane", default="")

    p_close = sub.add_parser("close", help="Close and unpair a room")
    p_close.add_argument("--code", default="")

    # v3 ROS Agent Bus subcommands
    p_bus = sub.add_parser("bus", help="ROS-style distributed topic bus commands")
    bsub = p_bus.add_subparsers(dest="bus_cmd", required=True)

    bsub.add_parser("info", help="Show bus info, join code, topics, and nodes")

    pb_topic = bsub.add_parser("topic", help="Create/define a shared topic")
    pb_topic.add_argument("topic")
    pb_topic.add_argument("--desc", default="")
    pb_topic.add_argument("--retain", default="")
    pb_topic.add_argument("--node", default="")

    pb_join = bsub.add_parser("join", help="Register node and subscribe to topics")
    pb_join.add_argument("--node", default="")
    pb_join.add_argument("--topics", default="", help="Comma-separated topics")
    pb_join.add_argument("--delivery", default="wake", choices=["wake", "buffer"])
    pb_join.add_argument("--queue-group", default="")
    pb_join.add_argument("--replay", type=int, default=5)

    pb_sub = bsub.add_parser("sub", help="Subscribe to topics")
    pb_sub.add_argument("--node", default="")
    pb_sub.add_argument("--delivery", default="wake", choices=["wake", "buffer"])
    pb_sub.add_argument("--queue-group", default="")
    pb_sub.add_argument("topics", nargs="+")

    pb_unsub = bsub.add_parser("unsub", help="Unsubscribe from topics")
    pb_unsub.add_argument("--node", default="")
    pb_unsub.add_argument("topics", nargs="+")

    pb_pub = bsub.add_parser("pub", help="Publish a message to a topic")
    pb_pub.add_argument("--node", default="")
    pb_pub.add_argument("--topic", default="")
    pb_pub.add_argument("--to", default="")
    pb_pub.add_argument("--intent", default="notify", choices=["notify", "request", "reply", "event"])
    pb_pub.add_argument("--lane", default="")
    pb_pub.add_argument("--retain", action="store_true")
    pb_pub.add_argument("--file", default="")
    pb_pub.add_argument("text", nargs="*")

    pb_req = bsub.add_parser("request", help="Send a request on a topic and optionally wait for reply")
    pb_req.add_argument("--node", default="")
    pb_req.add_argument("--topic", default="")
    pb_req.add_argument("--to", default="")
    pb_req.add_argument("--lane", default="")
    pb_req.add_argument("--no-wait", action="store_true")
    pb_req.add_argument("--timeout", type=int, default=180)
    pb_req.add_argument("--file", default="")
    pb_req.add_argument("text", nargs="*")

    pb_rep = bsub.add_parser("reply", help="Reply to a message")
    pb_rep.add_argument("--node", default="")
    pb_rep.add_argument("--msg-id", default="")
    pb_rep.add_argument("--topic", default="")
    pb_rep.add_argument("--to", default="")
    pb_rep.add_argument("--no-echo", action="store_true")
    pb_rep.add_argument("--file", default="")
    pb_rep.add_argument("text", nargs="*")

    pb_listen = bsub.add_parser("listen", help="Long-poll for incoming messages (--timeout 0 waits forever)")
    pb_listen.add_argument("--node", default="")
    pb_listen.add_argument("--timeout", type=int, default=0)
    pb_listen.add_argument("--limit", type=int, default=10)
    pb_listen.add_argument("--include-buffered", action="store_true")

    bsub.add_parser("topics", help="List all topics")
    bsub.add_parser("nodes", help="List all nodes")

    pb_echo = bsub.add_parser("echo", help="Inspect recent messages on a topic or wildcard")
    pb_echo.add_argument("topic", nargs="?", default="/**")
    pb_echo.add_argument("limit", nargs="?", type=int, default=20)

    pb_halt = bsub.add_parser("halt", help="Emergency halt all wake deliveries")
    pb_halt.add_argument("--node", default="")
    pb_halt.add_argument("reason", nargs="*")

    pb_resume = bsub.add_parser("resume", help="Resume bus after halt")
    pb_resume.add_argument("--node", default="")

    args = parser.parse_args()
    saved = load_saved_code()
    if saved:
        mcp.DEFAULT_PAIR_CODE = saved

    if args.cmd == "bus":
        res = handle_bus_cmd(args)
    elif args.cmd == "create":
        res = mcp.handle_tool_call("pair_create", {"label": args.label, "expected_worker": args.worker})
        if res.get("ok") and res.get("room", {}).get("pair_code"):
            save_code(res["room"]["pair_code"])
    elif args.cmd == "bind":
        res = mcp.handle_tool_call("pair_bind", {"pair_code": args.code})
        if res.get("ok"):
            save_code(args.code)
    elif args.cmd == "list":
        res = mcp.handle_tool_call("pair_list", {})
    elif args.cmd == "status":
        res = mcp.handle_tool_call("pair_status", {"pair_code": args.code})
    elif args.cmd == "send":
        res = mcp.handle_tool_call(
            "pair_send",
            {
                "pair_code": args.code,
                "prompt": " ".join(args.prompt),
                "lane": args.lane,
                "wait": not args.no_wait,
                "timeout_sec": args.timeout,
                "new_session": args.new_session,
                "model": args.model,
                "cwd": args.cwd,
            },
        )
    elif args.cmd == "poll":
        res = mcp.handle_tool_call(
            "pair_poll",
            {"pair_code": args.code, "task_id": args.task_id, "wait_sec": args.wait_sec},
        )
    elif args.cmd == "wait":
        mode = "any" if args.any else "all"
        deadline = time.time() + max(1, int(args.timeout or 240))
        res = {"ok": False, "error": "timed out"}
        while True:
            rem = max(0, int(deadline - time.time()))
            step = min(30, rem) if args.task_ids else 0
            res = mcp.handle_tool_call(
                "pair_poll_many",
                {"pair_code": args.code, "task_ids": args.task_ids, "wait_sec": step, "mode": mode},
            )
            if not res.get("ok") or not args.task_ids:
                break
            if mode == "all" and res.get("all_done"):
                break
            if mode == "any" and int(res.get("done_count", 0)) > 0:
                break
            if time.time() >= deadline:
                res["timed_out_waiting"] = True
                break
    elif args.cmd == "history":
        res = mcp.handle_tool_call("pair_history", {"pair_code": args.code, "limit": args.limit})
    elif args.cmd == "cancel":
        res = mcp.handle_tool_call(
            "pair_cancel",
            {
                "pair_code": args.code,
                "task_id": args.task_id,
                "lane": args.lane,
                "clear_queue": args.all,
            },
        )
    elif args.cmd == "new":
        res = mcp.handle_tool_call("pair_new_session", {"pair_code": args.code, "lane": args.lane})
    elif args.cmd == "close":
        res = mcp.handle_tool_call("pair_close", {"pair_code": args.code})
    else:
        res = {"ok": False, "error": f"Unknown command: {args.cmd}"}

    print(json.dumps(res, ensure_ascii=False, indent=2))
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
