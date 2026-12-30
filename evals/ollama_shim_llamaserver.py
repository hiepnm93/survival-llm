"""Ollama-API -> llama-server (OpenAI API) shim, just enough for survival-llm evals.
Usage: python3 ollama_shim.py [--port 11500] [--upstream http://127.0.0.1:8090]
"""
import json, sys, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 11500
UP = "http://127.0.0.1:8090"
args = sys.argv[1:]
if "--port" in args: PORT = int(args[args.index("--port") + 1])
if "--upstream" in args: UP = args[args.index("--upstream") + 1]
NAME = "qwen4-35b-a3b-q4km"


def to_openai_messages(msgs):
    out, n = [], 0
    pending = []  # ids of tool calls not yet answered
    for m in msgs:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            calls = []
            for c in m["tool_calls"]:
                n += 1
                f = c["function"]
                a = f.get("arguments", {})
                calls.append({"id": f"call_{n}", "type": "function", "function": {
                    "name": f["name"], "arguments": a if isinstance(a, str) else json.dumps(a)}})
                pending.append(f"call_{n}")
            out.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": calls})
        elif role == "tool":
            out.append({"role": "tool", "tool_call_id": pending.pop(0) if pending else "call_0",
                        "content": m.get("content", "")})
        else:
            out.append({"role": role, "content": m.get("content", "")})
    return out


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a): pass

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        if self.path.startswith("/api/tags"):
            return self._json({"models": [{"name": NAME, "model": NAME, "details": {"family": "qwen4"}}]})
        self._json({"status": "ok"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/api/show":
            return self._json({"capabilities": ["completion", "tools", "thinking"],
                               "details": {"family": "qwen4", "families": ["qwen4"]}, "model_info": {}})
        if self.path == "/api/generate":
            return self._json({"done": True})
        if self.path != "/api/chat":
            return self._json({"error": "nope"}, 404)
        o = body.get("options") or {}
        req = {"model": NAME, "messages": to_openai_messages(body["messages"]), "stream": True,
               "stream_options": {"include_usage": True}}
        for k_src, k_dst in (("temperature", "temperature"), ("top_p", "top_p"), ("top_k", "top_k")):
            if k_src in o: req[k_dst] = o[k_src]
        if o.get("num_predict", -1) and o.get("num_predict", -1) > 0: req["max_tokens"] = o["num_predict"]
        if body.get("tools"): req["tools"] = body["tools"]
        think = body.get("think")
        req["chat_template_kwargs"] = {"enable_thinking": bool(think)}
        r = urllib.request.Request(UP + "/v1/chat/completions", json.dumps(req).encode(),
                                   {"Content-Type": "application/json"})
        self.send_response(200); self.send_header("Content-Type", "application/x-ndjson"); self.end_headers()
        calls, finish, usage, timings, t0 = {}, None, {}, {}, time.time()
        def emit(msg, done=False, **extra):
            d = {"model": NAME, "message": {"role": "assistant", **msg}, "done": done, **extra}
            self.wfile.write((json.dumps(d) + "\n").encode()); self.wfile.flush()
        with urllib.request.urlopen(r, timeout=1800) as resp:
            for line in resp:
                line = line.decode().strip()
                if not line.startswith("data:") or line.endswith("[DONE]"): continue
                ch = json.loads(line[5:])
                usage = ch.get("usage") or usage
                timings = ch.get("timings") or timings
                for c in ch.get("choices") or []:
                    d = c.get("delta") or {}
                    if d.get("reasoning_content"): emit({"content": "", "thinking": d["reasoning_content"]})
                    if d.get("content"): emit({"content": d["content"]})
                    for tc in d.get("tool_calls") or []:
                        e = calls.setdefault(tc.get("index", 0), {"name": "", "args": ""})
                        f = tc.get("function") or {}
                        e["name"] += f.get("name") or ""
                        e["args"] += f.get("arguments") or ""
                    finish = c.get("finish_reason") or finish
        tcs = []
        for i in sorted(calls):
            try: a = json.loads(calls[i]["args"] or "{}")
            except ValueError: a = {}
            tcs.append({"function": {"name": calls[i]["name"], "arguments": a}})
        msg = {"content": ""}
        if tcs: msg["tool_calls"] = tcs
        gen_ns = int(timings.get("predicted_ms", (time.time() - t0) * 1000) * 1e6)
        emit(msg, True, done_reason="length" if finish == "length" else "stop",
             prompt_eval_count=usage.get("prompt_tokens", 0), eval_count=usage.get("completion_tokens", 0),
             eval_duration=gen_ns, total_duration=int((time.time() - t0) * 1e9), load_duration=0)


ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
