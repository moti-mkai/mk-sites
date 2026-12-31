"""Asks the owner's model. Two shapes: chat completions (NVIDIA, OpenAI, Gemini's own compatible address and most others) and Claude's
messages. The app says which address, model and fields; the model is never replaced by another one.

History here is a plain list: {role: user|assistant|tool, text, calls: [{id, name, args, extra}], id, raw, by, reasoning, pictures}.
Sources, read 2026-12-23: ai.google.dev/gemini-api/docs/openai (address and Bearer key), platform.claude.com/docs/en/api/messages.
Calls of another model have no signature of Gemini's: "skip_thought_signature_validator" is Google's own word for that case
(docs.cloud.google.com/vertex-ai/generative-ai/docs/thought-signatures).
"""
import hashlib
import json
import queue
import re
import threading
import time
import urllib.error
import urllib.request


class Refused(Exception):
    """The service said no for a reason that waiting does not solve. code: key | credit | request | long | busy."""
    def __init__(self, code, status, words):
        super().__init__(words)
        self.code, self.status, self.words = code, status, words


class Stopped(Exception):
    """The owner stopped, or this job must end: raised by `tick`."""


class Model:
    def __init__(self, keys, spec, tick, waiting):
        """`tick()` raises when the work must end now. `waiting(why, seconds)` tells the owner why nothing moves ("" = it moves again)."""
        self.keys, self.spec, self.tick, self.waiting, self.turn = [k for k in keys if k], spec, tick, waiting, 0
        self.without, self.no_pictures, self.most, self.replay = set(), False, spec.get("maxTokens") or 16000, bool(spec.get("replay"))
        self.claude = spec.get("wire") == "anthropic"
        self.google = "generativelanguage.googleapis" in spec["url"]

    def mark(self, system, tools, first):
        """What stands before an answer. A signed thought goes back only to the same model after the same words (see ai/ThinkingReplay.kt)."""
        return hashlib.sha256(json.dumps([self.spec["model"], self.spec["url"], system, tools, first], sort_keys=True).encode()).hexdigest()[:16]

    def ask(self, system, history, tools, on_text, first=""):
        tries, waited, bad_keys = 0, 0.0, set()
        by = self.mark(system, tools, first)
        while True:
            self.tick()
            key = self.keys[self.turn % len(self.keys)] if self.keys else ""
            try:
                reply = self._send(key, system, history, tools, on_text, by)
                if not reply["text"].strip() and not reply["calls"]:
                    raise ConnectionError("empty answer")
                self.waiting("", 0)
                return dict(reply, by=by)
            except urllib.error.HTTPError as e:
                try:
                    words = e.read(6000).decode("utf-8", "replace")
                except OSError:
                    words = ""
                status, after, low = e.code, e.headers.get("Retry-After"), words.lower()
                if status in (401, 403) or (status == 400 and "api key" in low and "valid" in low):
                    bad_keys.add(key)
                    self.turn += 1
                    if len(bad_keys) >= max(1, len(set(self.keys))):
                        raise Refused("key", status, words)
                    continue
                if status == 402 or "credit balance" in low or "insufficient_quota" in low:
                    raise Refused("credit", status, words)
                if status in (400, 404, 413, 422):
                    if self._mend(status, words, low, history):
                        continue
                    raise Refused("long" if status == 413 or self._too_long(low) else "request", status, words)
                self.turn += 1
                why, pause = ("busy" if status in (429, 503, 529) else "trouble"), (float(after) if after and after.replace(".", "", 1).isdigit() else 0)
            except (Stopped, Refused):
                raise
            except Exception as e:   # the connection fell (http.client has errors of its own that are no OSError), or a broken answer: asked again from its start
                why, pause, words = "trouble", 0, "%s: %s" % (type(e).__name__, e)
            on_text(None)
            tries += 1
            pause = max(pause, min(90, (3 if self.spec.get("quick") is None else self.spec["quick"]) * 2 ** min(tries - 1, 5)))
            # Waiting costs the owner's free minutes, so it ends: after this the request stops with everything kept, and goes on at his word.
            if waited + pause > self.spec.get("patience", 1500):
                raise Refused("busy", 0, "the model did not answer for %d minutes (%s)" % ((waited + 59) // 60, words[:300]))
            self.waiting(why, pause)
            until = time.time() + pause
            while time.time() < until:
                self.tick()
                time.sleep(min(0.3, max(0.01, until - time.time())))
            waited += pause

    @staticmethod
    def _too_long(low):
        return any(w in low for w in ("context length", "context_length", "context window", "too long", "maximum context", "input token count", "exceeds the maximum number of tokens"))

    def _mend(self, status, words, low, history):
        """Can the same request be sent in a form this service takes? One change at a time; the model stays."""
        if self._too_long(low):
            return False
        extra = [k for k in (self.spec.get("extra") or {}) if k not in self.without]
        named = [k for k in extra if k in words]
        if named:
            self.without.update(named)
            return True
        if "reasoning_content" in low and not self.replay:
            self.replay = True
            return True
        if any(w in low for w in ("max_tokens", "max_completion_tokens", "maximum output", "output tokens")):
            numbers = [int(n) for n in re.findall(r"\b\d{3,7}\b", words) if 256 <= int(n) < self.most]
            if numbers or self.most > 4096:
                self.most = max(numbers) if numbers else self.most // 2
                return True
        if "temperature" in low and "temperature" not in self.without:
            self.without.add("temperature")
            return True
        if extra and any(w in low for w in ("thinking", "reasoning", "effort", "unsupported parameter", "extra inputs", "unknown name", "unrecognized")):
            self.without.update(extra)
            return True
        if not self.no_pictures and any(m.get("pictures") for m in history):
            self.no_pictures = True
            return True
        return False

    # ---- one request, in a thread of its own: a stop does not wait for the service

    def _send(self, key, system, history, tools, on_text, by):
        body = self._claude(system, history, tools, by) if self.claude else self._open(system, history, tools, by)
        body.update({k: v for k, v in (self.spec.get("extra") or {}).items() if k not in self.without})
        if self.spec.get("temperature") is not None and "temperature" not in self.without and not (self.claude and "thinking" in body):
            body["temperature"] = min(1.0, self.spec["temperature"]) if self.claude else self.spec["temperature"]
        head = {"Content-Type": "application/json", "Accept": "text/event-stream", "User-Agent": "mk-master-session"}
        if self.claude:
            head.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
        elif key:
            head[self.spec.get("header") or "Authorization"] = self.spec.get("scheme", "Bearer ") + key
        url = self.spec["url"].rstrip("/") + ("/messages" if self.claude else "/chat/completions")
        request, line, over = urllib.request.Request(url, json.dumps(body).encode(), head), queue.Queue(), threading.Event()

        def work():
            try:
                with urllib.request.urlopen(request, timeout=600) as answer:
                    if "event-stream" not in (answer.headers.get("Content-Type") or ""):
                        line.put(("whole", json.loads(answer.read())))
                        return
                    for raw in answer:
                        if over.is_set():
                            return
                        text = raw.decode("utf-8", "replace").strip()
                        if text.startswith("data:") and text[5:].strip():
                            line.put(("done", None) if text[5:].strip() == "[DONE]" else ("event", json.loads(text[5:])))
                line.put(("end", None))
            except BaseException as e:
                line.put(("error", e))
        threading.Thread(target=work, daemon=True).start()

        def events():
            while True:
                try:
                    kind, thing = line.get(timeout=0.3)
                except queue.Empty:
                    self.tick()
                    continue
                if kind == "error":
                    raise thing
                if kind == "end":
                    return
                if kind == "done":
                    whole.append(None)
                    continue
                if kind == "whole":
                    whole.append(thing)
                    return
                self.tick()
                yield thing
        whole = []
        try:
            reply = (self._claude_stream if self.claude else self._open_stream)(events(), on_text, whole)
        finally:
            over.set()
        return reply

    # ---- chat completions

    def _open(self, system, history, tools, by):
        messages = [{"role": "system", "content": system}]
        for m in history:
            if m["role"] == "tool":
                messages.append({"role": "tool", "tool_call_id": m["id"], "content": m["text"] or "(empty)"})
            elif m["role"] == "assistant":
                one = {"role": "assistant", "content": m["text"] or None}
                if m.get("calls"):
                    # `extra` goes back as it came: Gemini's compatible address refuses a call without its own signature.
                    one["tool_calls"] = [dict(self._extra(m, c, by, n), id=c["id"], type="function", function={"name": c["name"], "arguments": json.dumps(_object(c["args"]), ensure_ascii=False)})
                                         for n, c in enumerate(m["calls"])]
                elif not one["content"]:
                    continue
                if self.replay:
                    one["reasoning_content"] = m.get("reasoning") or ""
                messages.append(one)
            elif m.get("pictures") and not self.no_pictures:
                messages.append({"role": "user", "content": [{"type": "text", "text": m["text"]}] + [{"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (p["type"], p["data"])}} for p in m["pictures"]]})
            else:
                messages.append({"role": "user", "content": m["text"]})
        body = {"model": self.spec["model"], "stream": True, "messages": messages, "max_completion_tokens" if self.spec.get("completionTokens") else "max_tokens": self.most}
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        return body

    def _extra(self, m, call, by, n):
        if m.get("by") == by and call.get("extra"):
            return call["extra"]
        return {"extra_content": {"google": {"thought_signature": "skip_thought_signature_validator"}}} if self.google and n == 0 else {}

    def _open_stream(self, events, on_text, whole):
        text, thoughts, calls, order, finish = Sieve(on_text), [], {}, [], None

        def take(e):
            nonlocal finish
            if e.get("error"):
                raise ConnectionError(str(e["error"])[:300])
            for choice in (e.get("choices") or [])[:1]:
                d = choice.get("delta") or choice.get("message") or {}
                if isinstance(d.get("content"), str) and d["content"]:
                    text.add(d["content"])
                thought = d.get("reasoning_content") or d.get("reasoning")
                if isinstance(thought, str):
                    thoughts.append(thought)
                for c in d.get("tool_calls") or []:
                    at = c.get("index")
                    # Some services send no index, or 0 for every call: a new id is a new call.
                    if at is None or (c.get("id") and at in calls and calls[at]["id"] not in ("", c["id"])):
                        at = c.get("id") or (order[-1] if order else 0)
                    if at not in calls:
                        calls[at] = {"id": "", "name": "", "args": "", "extra": {}}
                        order.append(at)
                    one, f = calls[at], c.get("function") or {}
                    one["id"] = c.get("id") or one["id"]
                    one["name"] += f.get("name") or ""
                    args = f.get("arguments")
                    one["args"] += json.dumps(args) if isinstance(args, dict) else args or ""
                    one["extra"].update({k: v for k, v in c.items() if k not in ("index", "id", "type", "function")})
                finish = choice.get("finish_reason") or finish
        for e in events:
            take(e)
        for e in whole:
            take(e or {})
        said = text.end()
        if finish is None and None not in whole:
            raise ConnectionError("the answer was cut")
        out = [calls[k] for k in order if calls[k]["name"]]
        if not out:
            said, out = written_calls(said)
        for i, c in enumerate(out):
            c["id"] = c["id"] or "call_%d_%d" % (int(time.time() * 1000), i)
        thinking = "".join(thoughts)
        return {"role": "assistant", "text": said, "calls": out, "finish": finish or "stop", "thoughts": thinking or "".join(text.thoughts), "reasoning": thinking}

    # ---- Claude

    def _claude(self, system, history, tools, by):
        messages = []

        def add(role, blocks):
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"] += blocks
            else:
                messages.append({"role": role, "content": blocks})
        for m in history:
            if m["role"] == "tool":
                add("user", [{"type": "tool_result", "tool_use_id": m["id"], "content": m["text"] or "(empty)"}])
            elif m["role"] == "assistant":
                raw = m.get("raw") if m.get("by") == by else None
                blocks = raw or ([{"type": "text", "text": m["text"]}] if m["text"].strip() else []) + \
                    [{"type": "tool_use", "id": c["id"], "name": c["name"], "input": _object(c["args"])} for c in m.get("calls") or []]
                if blocks:
                    add("assistant", blocks)
            else:
                pictures = [] if self.no_pictures else [{"type": "image", "source": {"type": "base64", "media_type": p["type"], "data": p["data"]}} for p in m.get("pictures") or []]
                add("user", [{"type": "text", "text": m["text"]}] + pictures)
        body = {"model": self.spec["model"], "max_tokens": self.most, "stream": True, "messages": messages,
                "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]}
        if tools:
            body["tools"] = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in tools]
        if messages and "cache" not in self.without:     # everything up to the newest message is read from the cache at the next step
            last = messages[-1]["content"][-1]
            messages[-1]["content"][-1] = dict(last, cache_control={"type": "ephemeral"})
        return body

    def _claude_stream(self, events, on_text, whole):
        blocks, parts, finish = {}, {}, None
        for e in events:
            kind = e.get("type")
            if kind == "content_block_start":
                parts[e["index"]], blocks[e["index"]] = "", dict(e["content_block"])
            elif kind == "content_block_delta":
                d, one = e["delta"], blocks[e["index"]]
                if d["type"] == "text_delta":
                    one["text"] = one.get("text", "") + d["text"]
                    on_text(d["text"])
                elif d["type"] == "input_json_delta":
                    parts[e["index"]] += d["partial_json"]
                elif d["type"] == "thinking_delta":
                    one["thinking"] = one.get("thinking", "") + d["thinking"]
                elif d["type"] == "signature_delta":
                    one["signature"] = one.get("signature", "") + d["signature"]
            elif kind == "message_delta":
                finish = (e.get("delta") or {}).get("stop_reason") or finish
            elif kind == "error":
                raise ConnectionError(str(e.get("error"))[:300])
        for o in filter(None, whole):
            finish, blocks = o.get("stop_reason") or "end_turn", dict(enumerate(o.get("content") or []))
            on_text("".join(b.get("text", "") for b in blocks.values()))
        if finish is None:
            raise ConnectionError("the answer was cut")
        for at, one in blocks.items():
            if one["type"] == "tool_use" and parts.get(at):
                one["input"] = _object(parts[at])
        real = [b for _, b in sorted(blocks.items()) if b["type"] != "text" or b.get("text")]
        return {"role": "assistant", "text": "".join(b.get("text", "") for b in real if b["type"] == "text"), "raw": real, "finish": finish,
                "thoughts": "\n".join(b.get("thinking", "") for b in real if b["type"] == "thinking"),
                "calls": [{"id": b["id"], "name": b["name"], "args": json.dumps(b.get("input") or {}, ensure_ascii=False)} for b in real if b["type"] == "tool_use"]}


class Sieve:
    """Thinking that a service leaves inside the answer (<think>...</think>) is not the answer."""
    def __init__(self, on_text):
        self.on_text, self.text, self.thoughts, self.rest, self.inside = on_text, [], [], "", False

    def add(self, piece):
        self.rest += piece
        while True:
            tag = "</think>" if self.inside else "<think>"
            at = self.rest.find(tag)
            if at >= 0:
                self._out(self.rest[:at])
                self.rest, self.inside = self.rest[at + len(tag):], not self.inside
                continue
            keep = next((n for n in range(min(len(tag) - 1, len(self.rest)), 0, -1) if tag.startswith(self.rest[-n:])), 0)
            self._out(self.rest[:len(self.rest) - keep])
            self.rest = self.rest[len(self.rest) - keep:]
            return

    def _out(self, words):
        if words and self.inside:
            self.thoughts.append(words)
        elif words:
            self.text.append(words)
            self.on_text(words)

    def end(self):
        self._out(self.rest)
        said = "".join(self.text)
        if "</think>" in said:               # the service kept the opening tag to itself
            before, said = said.rsplit("</think>", 1)
            self.thoughts.append(before)
        return said.lstrip("\n")


def written_calls(text):
    """A model that writes its call as text, <tool_call>{"name": ..., "arguments": {...}}</tool_call>, meant a call."""
    found = []
    for body in re.findall(r"(?s)<tool_call>\s*(\{.*?\})\s*(?:</tool_call>|$)", text):
        o = _object(body)
        if isinstance(o.get("name"), str):
            found.append({"id": "", "name": o["name"], "args": json.dumps(o.get("arguments") or o.get("parameters") or {}, ensure_ascii=False), "extra": {}})
    return (re.sub(r"(?s)<tool_call>.*?(?:</tool_call>|$)", "", text).strip(), found) if found else (text, [])


def _object(text):
    try:
        o = json.loads(text or "{}")
        return o if isinstance(o, dict) else {}
    except ValueError:
        return {}
