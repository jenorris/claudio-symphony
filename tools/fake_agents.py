#!/usr/bin/env python3
"""Drive the receiver with made-up agent sessions, for demos and development.

Posts OTLP/HTTP JSON spans that follow the GenAI semantic conventions:
`execute_tool` spans for tool calls, a nested `invoke_agent` now and then
(a sub-agent returns), a root `invoke_agent` at the end of each turn, and an
occasional failed tool call. Each session works in bursts with pauses, like
a real agent. Nothing leaves 127.0.0.1.

  python3 tools/fake_agents.py                     # 2 sessions, port 4319, until Ctrl-C
  python3 tools/fake_agents.py --sessions 3 --port 4329 --minutes 5
"""
import argparse
import json
import os
import random
import threading
import time
import urllib.request

TOOLS = ["Read", "Read", "Read", "Edit", "Bash", "Grep", "Glob", "Write", "WebFetch"]


def span(name, sid, attrs, start_ns, dur_ms, parent=True, error=False):
    a = [{"key": "gen_ai.conversation.id", "value": {"stringValue": sid}}]
    a += [{"key": k, "value": {"stringValue": v}} for k, v in attrs.items()]
    s = {"traceId": os.urandom(16).hex(), "spanId": os.urandom(8).hex(), "name": name,
         "startTimeUnixNano": str(start_ns), "endTimeUnixNano": str(start_ns + dur_ms * 1_000_000),
         "attributes": a, "status": {"code": 2 if error else 1}}
    if parent:
        s["parentSpanId"] = os.urandom(8).hex()
    return s


def post(port, spans_):
    body = {"resourceSpans": [{"resource": {"attributes": [
        {"key": "service.name", "value": {"stringValue": "fake-agent"}}]},
        "scopeSpans": [{"spans": spans_}]}]}
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/traces", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=2).read()
    except Exception as e:
        print(f"post failed: {e}")


def session(port, sid, stop, rng):
    while not stop.is_set():
        for _ in range(rng.randint(4, 14)):                        # one turn: a burst of tool calls
            if stop.wait(rng.uniform(0.3, 2.2)):
                return
            tool = rng.choice(TOOLS)
            now = time.time_ns()
            post(port, [span("execute_tool " + tool, sid, {"gen_ai.operation.name": "execute_tool",
                                                           "gen_ai.tool.name": tool}, now, rng.randint(40, 900),
                             error=rng.random() < 0.04)])
            if rng.random() < 0.08:                                 # a sub-agent returns
                post(port, [span("invoke_agent", sid, {"gen_ai.operation.name": "invoke_agent"},
                                 time.time_ns(), 4000)])
        post(port, [span("invoke_agent", sid, {"gen_ai.operation.name": "invoke_agent"},   # the turn ends
                         time.time_ns(), 30000, parent=False)])
        if stop.wait(rng.uniform(6, 25)):                           # thinking, or waiting on you
            return


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=4319)
    ap.add_argument("--sessions", type=int, default=2)
    ap.add_argument("--minutes", type=float, default=0)
    ap.add_argument("--seed", type=int, default=None)
    a = ap.parse_args()
    stop = threading.Event()
    rng = random.Random(a.seed)
    for i in range(a.sessions):
        sid = f"demo-{i + 1}-{rng.randrange(16 ** 6):06x}"
        threading.Thread(target=session, args=(a.port, sid, stop, random.Random(rng.random())), daemon=True).start()
        time.sleep(rng.uniform(1, 4))
    print(f"{a.sessions} fake sessions → 127.0.0.1:{a.port}  (Ctrl-C to stop)")
    try:
        stop.wait(a.minutes * 60 if a.minutes else None)
    except KeyboardInterrupt:
        pass
    stop.set()


if __name__ == "__main__":
    main()
