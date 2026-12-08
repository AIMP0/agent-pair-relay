#!/usr/bin/env python3
"""
CLI helper for Claude PM / terminal usage on your Claude server:
  pair-pm create [--label NAME] [--worker gemini|codex]
  pair-pm bind <PAIR_CODE>
  pair-pm list
  pair-pm status [--code CODE]
  pair-pm send [--code CODE] [--no-wait] [--timeout SEC] [--new-session] [--model M] [--cwd DIR] <prompt...>
  pair-pm poll [--code CODE] <task_id> [wait_sec]
  pair-pm history [--code CODE] [limit]
  pair-pm cancel [--code CODE] [--all]
  pair-pm new [--code CODE]
  pair-pm close [--code CODE]

Each SSH/TTY terminal automatically keeps its own bound default pair_code in ~/.cache/agent-pair/term-*.code,
so multiple Claude terminals never overwrite each other's pairing.
"""

import argparse
import hashlib
import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, SCRIPT_DIR)
import pair_pm_mcp as mcp  # noqa: E402

CACHE_DIR = os.path.expanduser("~/.cache/agent-pair")


def terminal_binding_file():
    os.makedirs(CACHE_DIR, exist_ok=True)
    key = ""
    for fd in (0, 1, 2):
        try:
            key = os.ttyname(fd)
            break
        except Exception:
            pass
    if not key:
        key = os.environ.get("SSH_TTY") or os.environ.get("TMUX_PANE") or f"ppid-{os.getppid()}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return os.path.join(CACHE_DIR, f"term-{digest}.code")


def load_saved_code():
    if os.environ.get("PAIR_CODE"):
        return os.environ["PAIR_CODE"].strip().upper()
    path = terminal_binding_file()
    if os.path.exists(path):
        try:
            return open(path, "r", encoding="utf-8").read().strip().upper()
        except Exception:
            return ""
    return ""


def save_code(code):
    path = terminal_binding_file()
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(code.strip().upper())
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser(prog="pair-pm", description="Multi-terminal Claude PM -> Gemini/Codex Worker CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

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

    p_hist = sub.add_parser("history", help="View room shared history")
    p_hist.add_argument("--code", default="")
    p_hist.add_argument("limit", nargs="?", type=int, default=10)

    p_cancel = sub.add_parser("cancel", help="Cancel running task")
    p_cancel.add_argument("--code", default="")
    p_cancel.add_argument("--all", action="store_true")

    p_new = sub.add_parser("new", help="Start a fresh worker session")
    p_new.add_argument("--code", default="")

    p_close = sub.add_parser("close", help="Close and unpair a room")
    p_close.add_argument("--code", default="")

    args = parser.parse_args()
    saved = load_saved_code()
    if saved:
        mcp.DEFAULT_PAIR_CODE = saved

    if args.cmd == "create":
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
    elif args.cmd == "history":
        res = mcp.handle_tool_call("pair_history", {"pair_code": args.code, "limit": args.limit})
    elif args.cmd == "cancel":
        res = mcp.handle_tool_call("pair_cancel", {"pair_code": args.code, "clear_queue": args.all})
    elif args.cmd == "new":
        res = mcp.handle_tool_call("pair_new_session", {"pair_code": args.code})
    elif args.cmd == "close":
        res = mcp.handle_tool_call("pair_close", {"pair_code": args.code})
    else:
        res = {"ok": False, "error": f"Unknown command: {args.cmd}"}

    print(json.dumps(res, ensure_ascii=False, indent=2))
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
