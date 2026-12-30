"""A fake Anthropic Messages API for tests. Costs nothing, needs no network.

The prompt scripts it. Each line `CALL <tool> <json input>` becomes one tool
call, in order; then it answers with the text after `SAY `, or "done".
A request to check work makes the `CHECKER-CALL` calls instead, then answers
with the next of `server.verdicts`, or a pass.
Every request is kept in `server.requests` so tests can see what was sent.
"""
from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content if b.get("type") == "text")


def _plan(messages: list, verdicts: list) -> tuple[list, str, int]:
    """Read the newest prompt; count the tool results since then."""
    calls, say, results = [], "done", 0
    for message in messages:
        if message.get("role") != "user":
            continue
        text = _text(message["content"])
        if "<work>" in text:
            calls = [(m[1], json.loads(m[2])) for m in re.finditer(r"^CHECKER-CALL (\S+) (\{.*\})$", text, re.M)]
            say, results = verdicts[0] if verdicts else "VERDICT: PASS", 0
        elif "<comments>" in text:
            calls, say, results = [], "second version", 0
        elif "CALL " in text or "SAY " in text:
            calls = [(m[1], json.loads(m[2])) for m in re.finditer(r"^CALL (\S+) (\{.*\})$", text, re.M)]
            said = re.search(r"^SAY (.*)$", text, re.M)
            say, results = (said[1].replace("\\n", "\n") if said else "done"), 0
        if isinstance(message["content"], list):
            results += sum(b.get("type") == "tool_result" for b in message["content"])
    return calls, say, results


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        self.server.requests.append(body)
        time.sleep(self.server.delay)
        if self.server.fail_with:
            status, message = self.server.fail_with
            data = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": message}}).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        calls, say, results = _plan(body["messages"], self.server.verdicts)
        tool = calls[results] if results < len(calls) else None
        if not tool and self.server.verdicts and say == self.server.verdicts[0]:
            self.server.verdicts.pop(0)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        self._send("message_start", message={
            "id": "msg_1", "type": "message", "role": "assistant", "model": body["model"], "content": [],
            "stop_reason": None, "usage": {"input_tokens": self.server.input_tokens, "output_tokens": 1}})
        if tool:
            block = {"type": "tool_use", "id": f"toolu_{results}", "name": tool[0], "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(tool[1])}
        else:
            block, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": say}
        self._send("content_block_start", index=0, content_block=block)
        self._send("content_block_delta", index=0, delta=delta)
        self._send("content_block_stop", index=0)
        self._send("message_delta", delta={"stop_reason": "tool_use" if tool else "end_turn"}, usage={"output_tokens": 10})
        self._send("message_stop")

    def _send(self, kind, **data):
        self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())


class _Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass  # clients that are stopped halfway are part of the tests


def start(input_tokens: int = 1000, delay: float = 0) -> ThreadingHTTPServer:
    server = _Server(("127.0.0.1", 0), _Handler)
    server.requests, server.verdicts, server.fail_with = [], [], None
    server.input_tokens, server.delay = input_tokens, delay
    server.url = f"http://127.0.0.1:{server.server_port}/v1"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
