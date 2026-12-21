#!/usr/bin/env python3
"""A scripted OpenAI-compatible model for the eval self-check.

Usage: oracle_model.py <port>. POST /script with {"steps": [...]} before a
turn; each chat completion then answers the next step. A step is
{"tool": "<HomeBrain or OpenClaw tool name>", "args": {...}} or
{"reply": "<text>"}. "delay_s" in the script makes every completion wait
that long first, so the self-check can prove the latency budgets fail a
slow model. Past the last step it repeats the last reply, so
OpenClaw's own follow-up requests get an answer. HomeBrain names such as
ha.state are matched to OpenClaw's provider-safe names
(homeassistant__ha-state) from the tools in the request.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {"steps": [], "pos": 0, "last": "OK.", "delay_s": 0}
LOCK = threading.Lock()


def resolve(tool: str, offered: list[str]) -> str:
    if tool in offered:
        return tool
    safe = "__" + tool.replace(".", "-", 1)
    hits = [n for n in offered if n.endswith(safe)]
    if len(hits) != 1:
        raise KeyError(f"oracle tool {tool!r} not offered (matches: {hits})")
    return hits[0]


def next_message(req: dict) -> tuple[dict, str]:
    with LOCK:
        steps, pos = STATE["steps"], STATE["pos"]
        step = steps[pos] if pos < len(steps) else {"reply": STATE["last"]}
        STATE["pos"] = pos + 1
        if "reply" in step:
            STATE["last"] = step["reply"]
            return {"role": "assistant", "content": step["reply"]}, "stop"
    offered = [t["function"]["name"] for t in req.get("tools") or []]
    call = {"id": f"call_{pos}", "type": "function",
            "function": {"name": resolve(step["tool"], offered), "arguments": json.dumps(step.get("args", {}))}}
    return {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.send(200, {"object": "list", "data": [{"id": "oracle", "object": "model"}]})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/script":
            with LOCK:
                STATE.update(steps=req["steps"], pos=0, last="OK.", delay_s=req.get("delay_s", 0))
            return self.send(200, {"ok": True})
        time.sleep(STATE["delay_s"])
        try:
            msg, finish = next_message(req)
        except KeyError as e:
            return self.send(400, {"error": {"message": str(e)}})
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        base = {"id": "oracle", "created": int(time.time()), "model": req.get("model", "oracle")}
        if not req.get("stream"):
            return self.send(200, {**base, "object": "chat.completion", "usage": usage,
                                   "choices": [{"index": 0, "message": msg, "finish_reason": finish}]})
        delta = {"role": "assistant"}
        if msg.get("tool_calls"):
            delta["tool_calls"] = [{"index": 0, **msg["tool_calls"][0]}]
        else:
            delta["content"] = msg["content"]
        chunks = [{"choices": [{"index": 0, "delta": delta}]},
                  {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}], "usage": usage}]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for c in chunks:
            self.wfile.write(f"data: {json.dumps({**base, 'object': 'chat.completion.chunk', **c})}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
