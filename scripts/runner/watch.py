#!/usr/bin/env python3
"""Finds the task that is running now and prints a one-time link to watch it live in OpenCode's own web screen.

Run it as the account that runs run.py: python3 watch.py [PORT_ON_YOUR_COMPUTER]
Prints two lines: the port on this machine, and the link. Linux only.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

LISTENING = "0A"


def words(file: Path) -> list[str]:
    return file.read_bytes().decode("utf-8", "replace").split("\0")


def running() -> tuple[int, str] | None:
    """The port and password of the private server behind `opencode run`, which run.py starts for each task."""
    for process in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError, StopIteration, AttributeError):  # ended meanwhile, or belongs to someone else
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


def ask(port: int, password: str, path: str, method: str = "GET") -> dict:
    login = base64.b64encode(f"opencode:{password}".encode()).decode()
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, headers={"Authorization": f"Basic {login}"})
    until = time.monotonic() + 20
    while True:
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=10) as answer:
                return json.load(answer)
        except urllib.error.HTTPError as error:
            if error.code != 503 or time.monotonic() > until:  # 503: the task has only just started
                raise
        time.sleep(0.3)


def main(args: list[str]) -> int:
    found = running()
    if not found:
        print("现在没有任务在跑。", file=sys.stderr)
        return 1
    port, password = found
    print(port)
    print(f"http://127.0.0.1:{args[0] if args else port}/auth/connect/{ask(port, password, '/api/pair', 'POST')['code']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
