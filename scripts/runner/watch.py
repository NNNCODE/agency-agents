#!/usr/bin/env python3
"""Watch the agents work, in OpenCode's own web screen.

    watch.py [PORT]     print the running task's port on this machine, and a link to it that works once. PORT is the
                        port on your own computer, if you reach this machine through a tunnel
    watch.py --follow   for console.mjs: print where to look, as a line of JSON, whenever that changes. This is the
                        running task or, when there is none, the tasks done before. Ends when its input ends
    watch.py --chat FOLDER   for console.mjs: talk with an agent yourself, in this copy of a project. It may change
                        everything in there and run any command, and no spending limit of run.py counts

Run it as the account that runs run.py. Linux only.
"""
from __future__ import annotations

import base64
import contextlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote

import run

LISTENING = "0A"
QUIET = 20  # seconds without a task before the history is shown: a task has pauses between its stages


def words(file: Path) -> list[str]:
    return file.read_bytes().decode("utf-8", "replace").split("\0")


def running() -> tuple[int, str] | None:
    """The port and password of the private server behind `opencode run`, which run.py starts for each stage."""
    for process in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError, StopIteration, TypeError):  # ended meanwhile, or belongs to someone else
            if not {"serve", "--stdio"} <= set(words(process / "cmdline")):
                continue
            parent = re.search(r"^PPid:\s*(\d+)", (process / "status").read_text(), re.M)[1]
            if "run" not in words(Path("/proc") / parent / "cmdline"):
                continue
            password = next(w.split("=", 1)[1] for w in words(process / "environ") if w.startswith("OPENCODE_PASSWORD="))
            sockets = {os.readlink(fd) for fd in (process / "fd").iterdir()}
            for line in (process / "net/tcp").read_text().splitlines()[1:]:
                field = line.split()
                if field[3] == LISTENING and f"socket:[{field[9]}]" in sockets:
                    return int(field[1].rsplit(":", 1)[1], 16), password
    return None


def serve(folder: Path, env: dict) -> tuple[int, str]:
    """Start a server that ends together with this process."""
    binary = shutil.which(os.environ.get("OPENCODE_BIN", "opencode"))
    if not binary:
        raise run.Problem("没有找到 opencode，请先安装（见 README.md）")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    password = secrets.token_urlsafe(32)
    subprocess.Popen([binary, "serve", "--hostname", "127.0.0.1", "--port", str(port)], cwd=folder, env={**env, "OPENCODE_PASSWORD": password},
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=run.die_with_parent)
    return port, password


def chat_env(root: Path, folder: Path) -> dict:
    """Settings for a conversation of your own: any tool, but only in the folder it was started in, and with no secrets."""
    own = root / "chat" / folder.name
    home = {name: own / name.lower() for name in ("DATA", "STATE", "CONFIG", "CACHE")}
    refused = ["external_directory:*", *(f"{action}:{name}" for action in ("read", "edit") for name in ("*.env", "*.env.*", "*.envrc"))]
    permissions = [{"action": "*", "resource": "*", "effect": "allow"}] + [
        dict(zip(("action", "resource"), rule.split(":", 1)), effect="deny") for rule in refused]
    config = json.loads((root / "config.json").read_text(encoding="utf-8")) if (root / "config.json").exists() else {}
    provider = {"apiKey": f"{{env:{run.KEY}}}"} | ({"baseURL": config["base_url"]} if config.get("base_url") else {})
    settings = home["CONFIG"] / "opencode/opencode.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"permissions": permissions, "providers": {"anthropic": {"settings": provider}},
                                    "policies": [{"action": a, "resource": "*", "effect": "deny"} for a in ("mcp.use", "plugin.use")]}), encoding="utf-8")
    shutil.copy(Path(__file__).with_name("chat-rules.md"), settings.with_name("AGENTS.md"))
    shell = own / "bash"  # the commands it runs do not get the key
    shell.write_text(f'#!/bin/sh\nunset {run.KEY}\nexec {shutil.which("bash") or "/bin/sh"} "$@"\n')
    shell.chmod(0o700)
    return {**run.history_env(root), **{f"XDG_{name}_HOME": str(path) for name, path in home.items()},
            run.KEY: os.environ[run.KEY], "SHELL": str(shell)}


def ask(port: int, method: str, path: str, password: str = "", patience: float = 20) -> tuple[http.client.HTTPResponse, bytes]:
    headers = {"Accept": "text/html" if not password else "application/json"}
    if password:
        headers["Authorization"] = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
    until = time.monotonic() + patience
    while True:  # a server that has only just started refuses, or answers 503
        with contextlib.suppress(ConnectionError):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                connection.request(method, path, headers=headers)
                answer = connection.getresponse()
                if answer.status != 503:
                    return answer, answer.read()
            finally:
                connection.close()
        if time.monotonic() > until:
            raise OSError(f"port {port} does not answer")
        time.sleep(0.3)


def conversation(port: int, password: str, live: bool, patience: float = 20) -> str | None:
    """The one to show: what is being worked on now, or else the newest work that is not a check of other work."""
    get = lambda path: json.loads(ask(port, "GET", path, password, patience)[1])["data"]
    active = list(get("/api/session/active")) if live else []
    sessions = [] if active else get("/api/session?parentID=null&order=desc&limit=20")
    return next(iter(active), None) or next((s["id"] for s in sessions if live or s.get("agent") != "checker"), None)


def link(port: int, password: str, shown_port: int) -> str:
    """A link that logs in once and opens the conversation, or the start page if there is none yet."""
    session = conversation(port, password, live=True)
    code = json.loads(ask(port, "POST", "/api/pair", password)[1])["code"]
    login = ask(port, "GET", f"/auth/connect/{quote(code)}")[0].getheader("Location") or "/"
    return f"http://127.0.0.1:{shown_port}/" + (f"?session={quote(session)}" if session else "") + login.removeprefix("/")


def chat(root: Path, folder: Path) -> None:
    if not os.environ.get(run.KEY):
        raise run.Problem(f"没有 {run.KEY}，没法聊天")
    if not folder.is_dir():
        raise run.Problem(f"没有这个文件夹：{folder}")
    target = serve(folder, chat_env(root, folder))
    print(json.dumps({"live": "chat", "port": target[0], "password": target[1], "session": conversation(*target, live=False)}), flush=True)
    sys.stdin.buffer.read()


def follow(root: Path) -> None:
    def end_with_the_caller() -> None:
        sys.stdin.buffer.read()
        os._exit(0)
    threading.Thread(target=end_with_the_caller, daemon=True).start()
    shown, archive, last_task = None, None, float("-inf")
    while True:
        target = running()
        live = target is not None
        if live:
            last_task = time.monotonic()
        elif time.monotonic() - last_task > QUIET:
            target = archive = archive or serve(root, run.history_env(root))
        if target:
            with contextlib.suppress(OSError, ValueError, KeyError, http.client.HTTPException):  # it ended just now
                now = {"live": live, "port": target[0], "password": target[1], "session": conversation(*target, live, 3 if live else 20)}
                if now != shown and (now["session"] or not live):  # a task that has only just started has none yet
                    print(json.dumps(now), flush=True)
                    shown = now
        time.sleep(2)


def main(args: list[str]) -> int:
    root = Path(os.environ.get("AGENCY_RUNNER_HOME") or Path.home() / ".agency-runner")
    shown_port = next((int(a) for a in args if a.isdigit()), None)
    try:
        if "--follow" in args:
            follow(root)
        if args[:1] == ["--chat"]:
            chat(root, Path(*args[1:2]).expanduser().absolute())
            return 0
        found = running()
        if not found:
            raise run.Problem("现在没有任务在跑。")
    except run.Problem as problem:
        print(problem, file=sys.stderr)
        return 1
    print(found[0])
    print(link(*found, shown_port or found[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
