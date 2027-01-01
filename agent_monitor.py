#!/usr/bin/env python3
"""CarryCost: a live view of a Claude Code session, and what each tool result costs to carry.

Reads the transcripts Claude Code writes under ~/.claude/projects (read-only; nothing leaves this
machine) and serves a dashboard on http://127.0.0.1:8765 showing, for the main session, each
subagent and the advisor: model, effort, what it is doing right now, tools used, tokens and an
estimated list-price cost.

    python agent_monitor.py [--port 8765] [--no-browser] [--claude-dir PATH] [--demo]
"""

import argparse
import json
import os
import re
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

STATIC_DIR = Path(__file__).resolve().parent / "static"
LIVE_SECONDS = 120  # a session counts as live if any of its transcript files changed this recently
LOG_LIMIT = 600
CHARS_PER_TOKEN = 4  # rough; transcripts do not record the size of a single tool result
TOKENS_PER_IMAGE = 1296  # assume a 1000 x 1000 image, or 36 x 36 visual tokens
LARGE_RESULT = 5000  # estimated tokens

# What the settings aliases resolve to as of 2026-12-30 (used only to label a configured advisor)
ALIASES = {"fable": "claude-fable-5-2", "opus": "claude-opus-5-6", "sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"}
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SPAWN_TOOLS = {"Agent", "Task"}
HANDBACK_TOOL = "SubagentHandback"  # how a background subagent delivers its final report
DROP_TAGS = ("system-reminder", "ide_selection", "ide_opened_file", "local-command-stdout", "local-command-stderr", "command-message")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

CLAUDE_DIR = Path.home() / ".claude"
PORT = 8765


# ---------- models and prices ----------

def load_prices(path):
    """Read and check the price table once, before serving any sessions."""
    try:
        prices = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read {path}: {exc}") from exc

    if not isinstance(prices, dict):
        raise ValueError(f"{path}: expected an object keyed by model ID")
    for model, rates in prices.items():
        if not model.strip() or not isinstance(rates, dict):
            raise ValueError(f"{path}: expected a price object for {model!r}")
        for key in ("input", "output", "cache_read"):
            value = rates.get(key)
            if type(value) not in (int, float) or not 0 <= value < float("inf"):
                raise ValueError(f"{path}: {model}.{key} must be a nonnegative number")
        if "long_prompt" in rates or "long_factor" in rates:
            limit, factor = rates.get("long_prompt"), rates.get("long_factor")
            if type(limit) is not int or limit <= 0:
                raise ValueError(f"{path}: {model}.long_prompt must be a positive integer")
            if type(factor) not in (int, float) or not 0 < factor < float("inf"):
                raise ValueError(f"{path}: {model}.long_factor must be a positive number")
    return prices


PRICES = load_prices(Path(__file__).resolve().with_name("prices.json"))


def base_model(model):
    return re.sub(r"\[.*?\]$", "", model or "").strip()


def price_for(model):
    m = base_model(model)
    for key, p in PRICES.items():
        if m == key or m.startswith(key + "-"):
            return p
    return None


def model_name(model):
    m = re.match(r"claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-|$)", base_model(model))
    if not m:
        return model or "unknown"
    fam, major, minor = m.groups()
    return f"{fam.title()} {major}.{minor}" if minor else f"{fam.title()} {major}"


def family(model):
    m = base_model(model)
    for fam in ("fable", "mythos", "opus", "sonnet", "haiku"):
        if fam in m:
            return "fable" if fam == "mythos" else fam
    return "other"


def usage_parts(u):
    cc = u.get("cache_creation") or {}
    w5, w1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
    if w5 is None and w1 is None:
        w5, w1 = u.get("cache_creation_input_tokens") or 0, 0
    return {
        "input": u.get("input_tokens") or 0,
        "output": u.get("output_tokens") or 0,
        "cache_read": u.get("cache_read_input_tokens") or 0,
        "write_5m": w5 or 0,
        "write_1h": w1 or 0,
    }


def cost(model, parts):
    p = price_for(model)
    if p is None:
        return None
    prompt = parts["input"] + parts["cache_read"] + parts["write_5m"] + parts["write_1h"]
    factor = p["long_factor"] if p.get("long_prompt") and prompt > p["long_prompt"] else 1
    return factor * (
        parts["input"] * p["input"]
        + parts["output"] * p["output"]
        + parts["cache_read"] * p["cache_read"]
        + parts["write_5m"] * p["input"] * 1.25
        + parts["write_1h"] * p["input"] * 2
    ) / 1e6


TOKEN_KEYS = ("input", "output", "cache_read", "write_5m", "write_1h")


def empty_parts():
    return dict.fromkeys(TOKEN_KEYS, 0)


def add_parts(into, parts):
    for k in TOKEN_KEYS:
        into[k] += parts.get(k, 0)


# ---------- text helpers ----------

def clip(s, n):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def first_line(s):
    lines = str(s or "").strip().splitlines()
    return lines[0] if lines else ""


def rel_path(p, cwd):
    if not p:
        return ""
    p = str(p)
    if cwd and p.rstrip("\\/").lower() == cwd.rstrip("\\/").lower():
        return "."
    if cwd and p.lower().startswith(cwd.lower().rstrip("\\/") + os.sep.lower()):
        return p[len(cwd.rstrip("\\/")) + 1:].replace("\\", "/")
    if cwd and p.lower().startswith(cwd.lower().rstrip("\\/") + "/"):
        return p[len(cwd.rstrip("\\/")) + 1:]
    parts = [x for x in re.split(r"[\\/]+", p) if x]
    return "…/" + "/".join(parts[-3:]) if len(parts) > 3 else "/".join(parts)


def block_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def prompt_text(content):
    text = block_text(content)
    if not text:
        return ""
    cmd = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
    if cmd:
        args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        extra = args.group(1).strip() if args else ""
        return clip(cmd.group(1).strip() + (" " + extra if extra else ""), 300)
    for tag in DROP_TAGS:
        text = re.sub(rf"<{tag}\b[^>]*>.*?</{tag}>", " ", text, flags=re.S)
    text = re.sub(r"</?[A-Za-z_][\w-]*(?:\s[^>]*)?>", " ", text)  # unwrap any remaining tags, keep their text
    return clip(text, 300)


def strip_handback(text):
    text = (text or "").strip()
    if text.startswith("[Subagent hand-back]") and "\n\n" in text:
        text = text.split("\n\n", 1)[1]
    return text


def summarize_tool(name, inp, cwd):
    if not isinstance(inp, dict):
        return ""
    if name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit"):
        return rel_path(inp.get("file_path") or inp.get("notebook_path"), cwd)
    if name == "Grep":
        where = f" in {rel_path(inp.get('path'), cwd)}" if inp.get("path") else ""
        return f'"{inp.get("pattern", "")}"{where}'
    if name == "Glob":
        return str(inp.get("pattern", ""))
    if name in ("Bash", "PowerShell"):
        return first_line(inp.get("command"))
    if name == "WebFetch":
        return str(inp.get("url", ""))
    if name == "WebSearch":
        return str(inp.get("query", ""))
    if name in SPAWN_TOOLS:
        return f'{inp.get("subagent_type") or "general-purpose"}: {inp.get("description", "")}'
    if name == "Skill":
        return str(inp.get("skill", ""))
    if name == "TodoWrite":
        return f'{len(inp.get("todos") or [])} items'
    for v in inp.values():
        if isinstance(v, str) and v.strip():
            return first_line(v)
    return ""


# ---------- transcript reading ----------

def slim(e, cwd):
    """Keep only what the dashboard needs from one transcript line."""
    t = e.get("type")
    if t == "system" and e.get("subtype") == "compact_boundary":
        return {"type": "compact", "ts": e.get("timestamp"), "side": bool(e.get("isSidechain"))}
    if t not in ("assistant", "user"):
        return None
    m = e.get("message") if isinstance(e.get("message"), dict) else {}
    r = {"type": t, "ts": e.get("timestamp"), "side": bool(e.get("isSidechain"))}
    if t == "assistant":
        r.update(
            id=m.get("id") or e.get("requestId") or e.get("uuid"),
            model=m.get("model"),
            usage=m.get("usage") or {},
            stop=m.get("stop_reason"),
            effort=e.get("effort"),
            blocks=[],
        )
        for b in m.get("content") or []:
            if not isinstance(b, dict):
                continue
            bt = b.get("type") or ""
            if bt == "tool_use":
                name = b.get("name")
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                keep = {"summary": clip(summarize_tool(name, inp, cwd), 200),
                        "path": inp.get("file_path") or inp.get("notebook_path"),
                        "range": f'{inp.get("offset")}:{inp.get("limit")}:{inp.get("pages")}'}
                if name in SPAWN_TOOLS:
                    keep.update(subagent_type=inp.get("subagent_type") or "general-purpose",
                                description=inp.get("description"), prompt=clip(inp.get("prompt"), 1500),
                                model=inp.get("model"), effort=inp.get("effort"))
                elif name == HANDBACK_TOOL:
                    keep["report"] = clip(inp.get("message"), 1500)
                r["blocks"].append({"k": "tool", "id": b.get("id"), "name": name, "input": keep})
            elif bt == "server_tool_use":
                r["blocks"].append({"k": "server_tool", "id": b.get("id"), "name": b.get("name")})
            elif "advisor" in bt and bt.endswith("result"):
                c = b.get("content") if isinstance(b.get("content"), dict) else {}
                r["blocks"].append({"k": "advisor_result", "id": b.get("tool_use_id"), "kind": c.get("type"),
                                    "text": clip(c.get("text"), 1200), "error": c.get("error_code")})
            elif bt == "text" and (b.get("text") or "").strip():
                r["blocks"].append({"k": "text", "text": clip(b.get("text"), 400)})
        return r

    content = m.get("content")
    results = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                body = b.get("content")
                text = block_text(body)
                images = 0
                if isinstance(body, list):
                    images = sum(1 for part in body if isinstance(part, dict) and part.get("type") == "image")
                results.append({"id": b.get("tool_use_id"), "error": bool(b.get("is_error")),
                                "text": clip(text, 300), "size": len(text), "images": images})
    if results:
        r["results"] = results
        tur = e.get("toolUseResult")
        if isinstance(tur, dict) and tur.get("agentId"):
            r["agent_result"] = {"tool_id": results[0]["id"], "status": tur.get("status"), "agentId": tur.get("agentId"),
                                 "type": tur.get("agentType"), "model": tur.get("resolvedModel"),
                                 "ms": tur.get("totalDurationMs"),
                                 "report": clip(strip_handback(block_text(tur.get("content"))), 1500)}
        return r
    if e.get("isMeta"):
        return None
    text = prompt_text(content)
    if not text:
        return None
    r["prompt"] = text
    return r


class Tail:
    """Reads a JSONL transcript incrementally, keeping slimmed records."""

    def __init__(self, path):
        self.path, self.offset, self.partial, self.records, self.cwd = path, 0, b"", [], None

    def refresh(self):
        try:
            size = self.path.stat().st_size
        except OSError:
            return self
        if size < self.offset:  # file was rewritten
            self.__init__(self.path)
        if size > self.offset:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                chunk = f.read(size - self.offset)
            self.offset += len(chunk)
            lines = (self.partial + chunk).split(b"\n")
            self.partial = lines.pop()
            for line in lines:
                if not line.strip():
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if self.cwd is None and e.get("cwd"):
                    self.cwd = e["cwd"]
                r = slim(e, self.cwd)
                if r:
                    self.records.append(r)
        return self


_tails = {}
_meta_cache = {}
_title_cache = {}
_list_cache = {"t": 0.0, "data": []}
_lock = threading.Lock()


def tail(path):
    t = _tails.get(path)
    if t is None:
        t = _tails[path] = Tail(path)
    return t.refresh()


def read_json(path):
    try:
        mt = path.stat().st_mtime
        hit = _meta_cache.get(path)
        if hit and hit[0] == mt:
            return hit[1]
        data = json.loads(path.read_text(encoding="utf-8"))
        _meta_cache[path] = (mt, data)
        return data
    except (OSError, ValueError):
        return {}


# ---------- building the view ----------

def build_agent(records, cwd, skip_sidechain=False, alt_model=None):
    a = {"models": {}, "effort": None, "requests": 0, "tokens": empty_parts(), "cost": 0.0, "cost_unknown": False,
         "alt_cost": 0.0, "tools": {}, "reads": {}, "writes": {}, "started": None, "last": None, "events": [],
         "pending": {}, "last_kind": None, "last_stop": None, "errors": 0, "repeat_errors": 0,
         "carried": [], "agent_results": {}, "advisor_calls": [], "advisor_usage": [], "last_prompt": None, "handback": None}
    # One API response spans several lines; while it streams, later lines carry the fuller usage,
    # so keep the last usage seen per message id.
    usage_by_id, err_seen, adv_by_id = {}, {}, {}
    in_context, seen_requests, epoch = [], set(), 0  # tool results currently being re-sent with every request
    for r in records:
        if skip_sidechain and r["side"]:
            continue
        ts = r["ts"]
        if r["type"] == "compact":
            in_context, epoch = [], epoch + 1
            continue
        if ts:
            a["started"] = a["started"] or ts
            a["last"] = ts
        if r["type"] == "assistant":
            a["last_kind"], a["last_stop"] = "assistant", r.get("stop")
            if r.get("effort"):
                a["effort"] = r["effort"]
            model = r.get("model") or ""
            if model and not model.startswith("<") and r["id"]:
                usage_by_id[r["id"]] = (model, r["usage"], ts)
                if r["id"] not in seen_requests:
                    seen_requests.add(r["id"])
                    carry(in_context, model)
            for b in r["blocks"]:
                if b["k"] == "tool" and b["name"] == HANDBACK_TOOL:
                    a["handback"] = {"ts": ts, "report": b["input"].get("report")}
                elif b["k"] == "tool":
                    name, inp = b["name"], b["input"]
                    a["tools"][name] = a["tools"].get(name, 0) + 1
                    ev = {"ts": ts, "kind": "spawn" if name in SPAWN_TOOLS else "tool", "tool": name,
                          "detail": inp.get("summary", ""), "id": b["id"], "done": False, "error": False}
                    if name in SPAWN_TOOLS:
                        ev["spawn"] = {k: inp.get(k) for k in ("subagent_type", "description", "prompt", "model", "effort")}
                    path = inp.get("path")
                    ev["path"], ev["range"] = path, inp.get("range")
                    if path and name in WRITE_TOOLS:
                        a["writes"][rel_path(path, cwd)] = True
                    elif path and name == "Read":
                        a["reads"][rel_path(path, cwd)] = True
                    a["events"].append(ev)
                    a["pending"][b["id"]] = ev
                elif b["k"] == "server_tool" and b["name"] == "advisor":
                    ev = {"ts": ts, "kind": "advisor_call", "id": b["id"], "done": False, "outcome": None, "text": None}
                    adv_by_id[b["id"]] = ev
                    a["advisor_calls"].append(ev)
                    a["events"].append(ev)
                elif b["k"] == "advisor_result":
                    ev = adv_by_id.get(b["id"])
                    outcome = {"advisor_result": "advice", "advisor_redacted_result": "advice (encrypted)",
                               "advisor_tool_result_error": "error"}.get(b["kind"], b["kind"] or "result")
                    if ev:
                        ev.update(done=True, outcome=outcome, text=b["text"], error=b["error"], end=ts)
                    a["events"].append({"ts": ts, "kind": "advisor_result", "outcome": outcome,
                                        "detail": b["error"] or b["text"] or ""})
                elif b["k"] == "text":
                    a["events"].append({"ts": ts, "kind": "say", "detail": b["text"]})
        else:
            a["last_kind"] = "user"
            if "prompt" in r:
                a["events"].append({"ts": ts, "kind": "prompt", "detail": r["prompt"]})
                a["last_prompt"] = r["prompt"]
            for res in r.get("results", []):
                ev = a["pending"].pop(res["id"], None)
                if ev is None:
                    continue
                ev["done"], ev["end"] = True, ts
                tokens = res.get("size", 0) // CHARS_PER_TOKEN + res.get("images", 0) * TOKENS_PER_IMAGE
                if tokens:
                    item = {"ts": ts, "tool": ev["tool"], "detail": ev["detail"], "path": ev.get("path"),
                            "range": ev.get("range"), "epoch": epoch, "tokens": tokens, "requests": 0, "cost": 0.0, "repeat_error": False}
                    in_context.append(item)
                    a["carried"].append(item)
                if res["error"]:
                    ev["error"] = True
                    a["errors"] += 1
                    key = re.sub(r"\d+", "#", res["text"][:160])
                    err_seen[key] = err_seen.get(key, 0) + 1
                    repeat = err_seen[key] > 1
                    a["repeat_errors"] += repeat
                    if tokens and repeat:
                        item["repeat_error"] = True
                    a["events"].append({"ts": ts, "kind": "error", "tool": ev["tool"], "detail": res["text"], "repeat": repeat})
            if r.get("agent_result"):
                ar = dict(r["agent_result"], ts=ts)
                a["agent_results"][ar["tool_id"]] = ar

    for model, usage, ts in usage_by_id.values():
        parts = usage_parts(usage)
        a["requests"] += 1
        add_parts(a["tokens"], parts)
        mm = a["models"].setdefault(model, {"requests": 0, "cost": 0.0, **empty_parts()})
        mm["requests"] += 1
        add_parts(mm, parts)
        c = cost(model, parts)
        if c is None:
            a["cost_unknown"] = True
        else:
            a["cost"] += c
            mm["cost"] += c
        if alt_model:
            a["alt_cost"] += cost(alt_model, parts) or 0
        for it in usage.get("iterations") or []:
            if isinstance(it, dict) and it.get("type") == "advisor_message":
                ip = usage_parts(it)
                a["advisor_usage"].append({"ts": ts, "model": it.get("model"), "parts": ip, "cost": cost(it.get("model"), ip)})
    return a


def carry(items, model):
    """Charge one request for every tool result still in context: a cache write the first time, then cache reads."""
    p = price_for(model)
    for it in items:
        if p:
            rate = p["input"] * 1.25 if it["requests"] == 0 else p["cache_read"]
            it["cost"] += it["tokens"] * rate / 1e6
        it["requests"] += 1


def build_ledger(agents, cwd):
    """agents: [(label, family, agent)]. Ranks tool results by what they cost, and flags the avoidable ones."""
    items = []
    for label, fam, ag in agents:
        items.extend(dict(it, who=label, family=fam, flags=[]) for it in ag["carried"])
    items.sort(key=lambda i: i["ts"] or "")
    changed = {}  # path -> times it was written
    for label, fam, ag in agents:
        for ev in ag["events"]:
            if ev.get("tool") in WRITE_TOOLS and ev.get("path"):
                changed.setdefault(ev["path"], []).append(ev.get("ts") or "")
    last_read = {}
    for it in items:
        if it["tool"] == "Read" and it["path"]:
            # only a repeat inside one agent's own context is waste: agents don't share memory
            key = (it["who"], it["epoch"], it["path"], it["range"])
            before = last_read.get(key)
            if before and not any(before[0] <= t <= (it["ts"] or "") for t in changed.get(it["path"], [])):
                it["flags"].append("read again")
            last_read[key] = (it["ts"] or "",)
        if it["repeat_error"]:
            it["flags"].append("same error again")
        if it["tokens"] >= LARGE_RESULT:
            it["flags"].append("large")

    rules = {}
    for it in sorted(items, key=lambda i: -i["cost"]):
        name = rel_path(it["path"], cwd) if it["path"] else it["detail"]
        for flag in it["flags"]:
            if flag == "read again":
                rule = f"Don't re-read `{name}` when it is unchanged and already in context."
            elif flag == "same error again":
                rule = f"When `{clip(name, 80)}` fails twice, stop and change approach instead of retrying."
            elif it["tool"] == "Read":
                rule = f"Search `{name}` first, then read only the lines needed (offset and limit)."
            elif it["tool"] in ("Bash", "PowerShell"):
                rule = f"Filter or truncate the output of commands like `{clip(name, 80)}`."
            else:
                rule = f"Run large {it['tool'].replace('mcp__', '')} calls in a subagent and return only the answer."
            rules.setdefault(rule, 0.0)
            rules[rule] += it["cost"]

    top = sorted(items, key=lambda i: -i["cost"])[:12]
    return {
        "total": sum(i["cost"] for i in items),
        "flagged": sum(i["cost"] for i in items if "read again" in i["flags"] or "same error again" in i["flags"]),
        "tokens": sum(i["tokens"] for i in items), "results": len(items),
        "items": [{k: i.get(k) for k in ("who", "family", "tool", "detail", "tokens", "requests", "cost", "flags", "ts")} for i in top],
        "rules": [r for r, _ in sorted(rules.items(), key=lambda kv: -kv[1])][:6],
    }


def dominant_model(a):
    if not a["models"]:
        return None
    return max(a["models"].items(), key=lambda kv: kv[1]["requests"])[0]


def agent_state(a, live):
    pend = list(a["pending"].values())
    spawns = [e for e in pend if e["kind"] == "spawn"]
    if spawns:
        state, activity = "waiting", f"waiting on {len(spawns)} subagent{'s' if len(spawns) > 1 else ''}"
    elif pend:
        e = pend[-1]
        state, activity = "running", f"{e['tool']} {e['detail']}".strip()
    elif a["last_kind"] == "user":
        state, activity = "thinking", "thinking…"
    elif a["last_stop"] == "end_turn":
        state, activity = "idle", "turn finished"
    elif a["last_kind"]:
        state, activity = "thinking", "working…"
    else:
        state, activity = "idle", "no activity yet"
    if not live and state in ("waiting", "running", "thinking"):
        state, activity = "stopped", "stopped · last: " + activity
    return state, activity


def iso_to_epoch(ts):
    if not ts:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def agent_view(a, label, kind, live, cwd):
    model = dominant_model(a)
    state, activity = agent_state(a, live)
    p = price_for(model)
    t = a["tokens"]
    start, last = iso_to_epoch(a["started"]), iso_to_epoch(a["last"])
    return {
        "label": label, "kind": kind, "model": model, "model_name": model_name(model) if model else "—",
        "family": family(model), "price": {"input": p["input"], "output": p["output"]} if p else None,
        "models": [{"model": m, "model_name": model_name(m), "requests": v["requests"]} for m, v in a["models"].items()],
        "effort": a["effort"], "state": state, "activity": activity, "requests": a["requests"],
        "tokens": {"input": t["input"], "output": t["output"], "cache_read": t["cache_read"],
                   "cache_write": t["write_5m"] + t["write_1h"],
                   "read": t["input"] + t["cache_read"] + t["write_5m"] + t["write_1h"]},
        "cost": a["cost"], "cost_unknown": a["cost_unknown"],
        "tools": dict(sorted(a["tools"].items(), key=lambda kv: -kv[1])),
        "reads": list(a["reads"]), "writes": list(a["writes"]), "edits": bool(a["writes"]),
        "errors": a["errors"], "repeat_errors": a["repeat_errors"],
        "started": a["started"], "last": a["last"],
        "duration": (last - start) if start and last else None,
        "last_prompt": a["last_prompt"],
    }


def read_settings():
    s = read_json(CLAUDE_DIR / "settings.json")
    return {"model": s.get("model"), "advisorModel": s.get("advisorModel")}


def export_summary(agents):
    """Allow only totals and generated labels into the downloadable snapshot."""
    return {"agents": [
        {"agent": "main" if i == 0 else f"subagent {i}",
         "cost_usd": None if agent["cost_unknown"] else agent["cost"],
         "carry_cost_usd": sum(item["cost"] for item in agent["carried"]),
         "tool_calls": sum(agent["tools"].values())}
        for i, agent in enumerate(agents)
    ]}


def build_session(proj_dir, sid):
    now = time.time()
    main_path = proj_dir / f"{sid}.jsonl"
    mt = tail(main_path)
    cwd = mt.cwd or ""
    sub_dir = proj_dir / sid / "subagents"
    sub_files = list(sub_dir.iterdir()) if sub_dir.is_dir() else []
    newest = max([main_path.stat().st_mtime] + [f.stat().st_mtime for f in sub_files])
    live = now - newest < LIVE_SECONDS

    main = build_agent(mt.records, cwd, skip_sidechain=True)
    main_model = dominant_model(main)

    subs = []
    for meta_path in sorted(f for f in sub_files if f.name.endswith(".meta.json")):
        meta = read_json(meta_path)
        jsonl = meta_path.with_name(meta_path.name[: -len(".meta.json")] + ".jsonl")
        a = build_agent(tail(jsonl).records, cwd, alt_model=main_model)
        a["meta"] = meta
        a["agent_id"] = meta_path.name[len("agent-"): -len(".meta.json")]
        subs.append(a)

    spawns, results = {}, {}
    for ag in [main] + subs:
        for ev in ag["events"]:
            if ev["kind"] == "spawn":
                spawns[ev["id"]] = ev
        results.update(ag["agent_results"])

    subs.sort(key=lambda s: (spawns.get(s["meta"].get("toolUseId"), {}).get("ts") or s["started"] or ""))
    counts, sub_views, log = {}, [], []
    labels_by_id = {}
    for s in subs:
        typ = s["meta"].get("agentType") or "subagent"
        counts[typ] = counts.get(typ, 0) + 1
        label = typ if counts[typ] == 1 else f"{typ} #{counts[typ]}"
        labels_by_id[s["agent_id"]] = label
        tool_id = s["meta"].get("toolUseId")
        spawn, res = spawns.get(tool_id), results.get(tool_id)
        v = agent_view(s, label, typ, live, cwd)
        v["description"] = s["meta"].get("description") or (spawn or {}).get("spawn", {}).get("description")
        v["task"] = (spawn or {}).get("spawn", {}).get("prompt")
        v["depth"] = s["meta"].get("spawnDepth", 1)
        v["background"] = s["meta"].get("requestShape") == "background"
        # Foreground subagents (claude -p) end with end_turn and a "completed" result in the parent;
        # background ones (interactive sessions) end by calling SubagentHandback with their report.
        status = (res or {}).get("status")
        hb = s["handback"]
        own_done = bool(hb) or (s["last_kind"] == "assistant" and s["last_stop"] == "end_turn" and not s["pending"])
        if status == "completed" or own_done:
            v["state"], v["activity"] = "done", "done"
        elif status and status not in ("async_launched", "running"):
            v["state"], v["activity"] = "failed", status
        if v["state"] in ("done", "failed"):
            end_ts = (hb or {}).get("ts") or (res or {}).get("ts") or s["last"]
            v["report"] = (hb or {}).get("report") or (res or {}).get("report")
            if res and res.get("ms"):
                v["duration"] = res["ms"] / 1000
            elif iso_to_epoch(end_ts) and iso_to_epoch(s["started"]):
                v["duration"] = iso_to_epoch(end_ts) - iso_to_epoch(s["started"])
            log.append({"ts": end_ts, "who": label, "family": v["family"], "kind": "finish",
                        "detail": v["report"] or v["state"], "state": v["state"],
                        "model_name": v["model_name"], "effort": v["effort"]})
        v["alt_cost"] = s["alt_cost"]
        sub_views.append(v)
        for ev in s["events"]:
            row = dict(log_row(ev), who=label, family=v["family"], model_name=v["model_name"], effort=v["effort"])
            if row["kind"] == "prompt":  # a subagent's first "user" message is the task it was given
                row["kind"] = "task"
            log.append(row)

    main_view = agent_view(main, "main", "main", live, cwd)
    busy = sum(v["state"] in ("running", "thinking", "waiting") for v in sub_views)
    if busy and main_view["state"] in ("idle", "thinking"):
        main_view["state"] = "waiting"
        main_view["activity"] = f"waiting on {busy} subagent{'s' if busy > 1 else ''}"
    for ev in main["events"]:
        row = dict(log_row(ev), who="you" if ev["kind"] == "prompt" else "main",
                   family="you" if ev["kind"] == "prompt" else main_view["family"],
                   model_name="" if ev["kind"] == "prompt" else main_view["model_name"], effort=main_view["effort"])
        log.append(row)

    # advisor
    settings = read_settings()
    configured = settings.get("advisorModel")
    calls, usage = [], []
    for ag, label in [(main, "main")] + [(s, labels_by_id[s["agent_id"]]) for s in subs]:
        for c in ag["advisor_calls"]:
            calls.append({"ts": c["ts"], "asked_by": label, "outcome": c.get("outcome"), "text": c.get("text"),
                          "error": c.get("error"), "done": c.get("done")})
        usage.extend(ag["advisor_usage"])
    adv_model = next((u["model"] for u in usage if u.get("model")), None) or ALIASES.get(configured or "", configured)
    adv_parts, adv_cost = empty_parts(), 0.0
    for u in usage:
        add_parts(adv_parts, u["parts"])
        adv_cost += u["cost"] or 0
    p = price_for(adv_model)
    advisor = {
        "configured": configured, "model": adv_model, "model_name": model_name(adv_model) if adv_model else None,
        "family": family(adv_model) if adv_model else "fable", "price": {"input": p["input"], "output": p["output"]} if p else None,
        "calls": sorted(calls, key=lambda c: c["ts"] or ""), "cost": adv_cost,
        "tokens": {"read": adv_parts["input"] + adv_parts["cache_read"] + adv_parts["write_5m"] + adv_parts["write_1h"],
                   "output": adv_parts["output"]},
        "repeat_errors": main["repeat_errors"] + sum(s["repeat_errors"] for s in subs),
    }

    # cost by model
    by_model = {}
    for ag in [main] + subs:
        for m, v in ag["models"].items():
            row = by_model.setdefault(m, {"requests": 0, "cost": 0.0, "known": price_for(m) is not None, **empty_parts()})
            row["requests"] += v["requests"]
            row["cost"] += v["cost"]
            add_parts(row, v)
    for u in usage:
        m = u.get("model") or adv_model or "advisor"
        row = by_model.setdefault(m, {"requests": 0, "cost": 0.0, "known": price_for(m) is not None, **empty_parts()})
        row["requests"] += 1
        row["cost"] += u["cost"] or 0
        add_parts(row, u["parts"])
    models_out = sorted(
        ({"model": m, "model_name": model_name(m), "family": family(m), "requests": v["requests"], "cost": v["cost"],
          "known": v["known"], "read": v["input"] + v["cache_read"] + v["write_5m"] + v["write_1h"], "output": v["output"]}
         for m, v in by_model.items()), key=lambda r: -r["cost"])

    sub_actual = sum(s["cost"] for s in subs)
    sub_alt = sum(s["alt_cost"] for s in subs)
    delegation = {
        "actual": sub_actual, "if_main": sub_alt, "main_model_name": model_name(main_model) if main_model else None,
        "read_tokens": sum(v["tokens"]["read"] for v in sub_views),
        "ratio": (sub_alt / sub_actual) if sub_actual > 0 else None,
        "subagents": len(subs),
    }

    log.sort(key=lambda r: r.get("ts") or "")
    start, last = iso_to_epoch(main["started"]), max(
        [x for x in [iso_to_epoch(main["last"])] + [iso_to_epoch(s["last"]) for s in subs] if x] or [0])
    return {
        "session": {"id": sid, "project": proj_dir.name, "cwd": cwd, "name": Path(cwd).name if cwd else proj_dir.name,
                    "live": live, "updated": newest, "started": main["started"], "duration": (last - start) if start and last else None,
                    "task": main["last_prompt"]},
        "settings": settings,
        "ledger": build_ledger([("main", main_view["family"], main)] +
                               [(v["label"], v["family"], s) for s, v in zip(subs, sub_views)], cwd),
        "summary": export_summary([main] + subs),
        "main": main_view,
        "subagents": sub_views,
        "advisor": advisor,
        "by_model": models_out,
        "delegation": delegation,
        "totals": {"cost": sum(r["cost"] for r in models_out), "requests": sum(r["requests"] for r in models_out),
                   "cost_unknown": any(not r["known"] for r in models_out)},
        "log": log[-LOG_LIMIT:],
        "log_total": len(log),
        "now": now,
    }


def log_row(ev):
    row = {"ts": ev.get("ts"), "kind": ev["kind"], "tool": ev.get("tool"), "detail": ev.get("detail") or ""}
    if ev["kind"] in ("tool", "spawn"):
        row["done"], row["error"] = ev.get("done"), ev.get("error")
    if ev["kind"] == "error":
        row["repeat"] = ev.get("repeat")
    if ev["kind"] == "advisor_call":
        row["detail"] = "consulting the advisor"
    if ev["kind"] == "advisor_result":
        row["outcome"] = ev.get("outcome")
    return row


# ---------- session list ----------

def head_info(path):
    hit = _title_cache.get(path)
    if hit:
        return hit
    title, cwd = None, None
    try:
        with open(path, "rb") as f:
            head = f.read(512 * 1024)
    except OSError:
        return None, None
    for line in head.split(b"\n"):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        cwd = cwd or e.get("cwd")
        r = slim(e, cwd)
        if r and r.get("prompt") and not r["side"]:
            title = r["prompt"]
            break
    if title:
        _title_cache[path] = (title, cwd)
    return title, cwd


def list_sessions(limit=40):
    now = time.time()
    if now - _list_cache["t"] < 3:
        return _list_cache["data"]
    items = []
    projects = CLAUDE_DIR / "projects"
    for proj in projects.iterdir() if projects.is_dir() else []:
        if not proj.is_dir():
            continue
        for f in proj.glob("*.jsonl"):
            if not UUID_RE.match(f.stem):
                continue
            try:
                m = f.stat().st_mtime
            except OSError:
                continue
            n_subs = 0
            sub = proj / f.stem / "subagents"
            if sub.is_dir():
                for s in sub.iterdir():
                    m = max(m, s.stat().st_mtime)
                    n_subs += s.name.endswith(".meta.json")
            items.append((m, proj, f, n_subs))
    items.sort(key=lambda x: x[0], reverse=True)
    out = []
    for m, proj, f, n_subs in items[:limit]:
        title, cwd = head_info(f)
        out.append({"id": f.stem, "project": proj.name, "cwd": cwd, "name": Path(cwd).name if cwd else proj.name,
                    "title": title or "(no prompt yet)", "updated": m, "live": now - m < LIVE_SECONDS, "subagents": n_subs})
    _list_cache.update(t=now, data=out)
    return out


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):  # blocks DNS-rebinding pages from reading transcripts
            return self.send_error(403)
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path in ("/", "/index.html"):
            return self.send_bytes((STATIC_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        if url.path == "/api/ping":
            return self.send_json({"app": "carrycost", "claude_dir": str(CLAUDE_DIR)})
        if url.path == "/api/sessions":
            with _lock:
                data = list_sessions()
            return self.send_json({"sessions": data, "claude_dir": str(CLAUDE_DIR), "now": time.time()})
        if url.path == "/api/session":
            sid, proj = q.get("id", [""])[0], q.get("project", [""])[0]
            if not UUID_RE.match(sid) or not proj or any(c in proj for c in "/\\:") or proj in (".", ".."):
                return self.send_error(400)
            pdir = CLAUDE_DIR / "projects" / proj
            if not (pdir / f"{sid}.jsonl").is_file():
                return self.send_error(404)
            with _lock:
                data = build_session(pdir, sid)
            return self.send_json(data)
        self.send_error(404)

    def send_json(self, obj):
        self.send_bytes(json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def send_bytes(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    # http.server turns SO_REUSEADDR on, which on Windows lets a second process bind the same port silently
    allow_reuse_address = False
    daemon_threads = True


def already_running(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1) as r:
            return json.loads(r.read()).get("app") == "carrycost"
    except (OSError, ValueError):
        return False


def main():
    global CLAUDE_DIR, PORT
    ap = argparse.ArgumentParser(description="Live dashboard for Claude Code sessions and what their context costs.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--claude-dir", default=os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude"),
                    help="Claude Code config folder (default: ~/.claude)")
    ap.add_argument("--no-browser", action="store_true", help="don't open the browser")
    ap.add_argument("--demo", action="store_true", help="show a made-up session instead of your own")
    args = ap.parse_args()
    if args.demo:
        from demo import write_demo
        args.claude_dir = write_demo()
    CLAUDE_DIR, PORT = Path(args.claude_dir), args.port
    url = f"http://127.0.0.1:{PORT}/"
    if not args.demo and already_running(PORT):
        print(f"CarryCost is already running at {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Port {PORT} is used by another program. Try: python agent_monitor.py --port {PORT + 1}")
        return
    print(f"CarryCost running at {url}")
    print(f"Reading {CLAUDE_DIR / 'projects'} (read-only). Press Ctrl+C to stop.")
    if not args.no_browser:
        threading.Timer(0.8, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
