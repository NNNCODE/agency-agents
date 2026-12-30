#!/usr/bin/env python3
"""Watch the agents work, in OpenCode's own web screen.

    watch.py [PORT]            print the screen's port on this machine, and a link to it that works once
    watch.py --follow [PORT]   keep going: print a new link, as a line of JSON, whenever the screen changes

Shows the task that is running now or, when there is none, the tasks done before. PORT is the port on your own
computer, if you reach this machine through a tunnel. Run it as the account that runs run.py. Linux only.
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


def history(root: Path) -> tuple[int, str]:
    """Start a server, ended together with this process, that shows the conversations of earlier tasks."""
    binary = shutil.which(os.environ.get("OPENCODE_BIN", "opencode"))
    if not binary:
        raise run.Problem("没有找到 opencode，请先安装（见 README.md）")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    password = secrets.token_urlsafe(32)
    env = run.history_env(root)
    subprocess.Popen([binary, "serve", "--hostname", "127.0.0.1", "--port", str(port)], cwd=root, env={**env, "OPENCODE_PASSWORD": password},
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=run.die_with_parent)
    return port, password


def ask(port: int, method: str, path: str, password: str = "") -> tuple[http.client.HTTPResponse, bytes]:
    headers = {"Accept": "text/html" if not password else "application/json"}
    if password:
        headers["Authorization"] = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
    until = time.monotonic() + 20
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


def link(port: int, password: str, shown_port: int) -> str:
    """A link that logs in once and opens the newest conversation, or the start page if there is none yet."""
    sessions = json.loads(ask(port, "GET", "/api/session?parentID=null&order=desc&limit=1", password)[1])["data"]
    code = json.loads(ask(port, "POST", "/api/pair", password)[1])["code"]
    login = ask(port, "GET", f"/auth/connect/{quote(code)}")[0].getheader("Location") or "/"
    return f"http://127.0.0.1:{shown_port}/" + (f"?session={quote(sessions[0]['id'])}" if sessions else "") + login.removeprefix("/")


def follow(root: Path, shown_port: int | None) -> None:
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
            target = archive = archive or history(root)
        if target and target != shown:
            with contextlib.suppress(OSError, ValueError, KeyError, http.client.HTTPException):  # it ended just now
                print(json.dumps({"live": live, "port": target[0], "link": link(*target, shown_port or target[0])}), flush=True)
                shown = target
        time.sleep(2)


def main(args: list[str]) -> int:
    root = Path(os.environ.get("AGENCY_RUNNER_HOME") or Path.home() / ".agency-runner")
    shown_port = next((int(a) for a in args if a.isdigit()), None)
    try:
        if "--follow" in args:
            follow(root, shown_port)
        found = running()
        if not found:
            raise run.Problem("现在没有任务在跑。加上 --follow 可以看以前的任务。")
    except run.Problem as problem:
        print(problem, file=sys.stderr)
        return 1
    print(found[0])
    print(link(*found, shown_port or found[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
