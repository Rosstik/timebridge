"""Extra activity sources that say WHAT you were doing when the window title doesn't.

Each loader returns a list of events:
  {"time": aware UTC datetime, "source": str, "session": str, "cwd": str,
   "title": str (session/task name), "text": str (prompt / command), "db": str}

Sources (all read-only):
  claude         ~/.claude/projects/**/*.jsonl        Claude Code (CLI, desktop Code tab, IDE)
  claude-server  ./server_claude*.tsv                  claude_timeline.py output fetched from servers
  dsh            ~/.dsh/sessions/**/session.v4.jsonl.zstd   DeepSeek Harness
  compass        %LOCALAPPDATA%/mongodb/compass/*_log.gz    MongoDB Compass queries + shell input
"""
import glob, json, os, re, zlib
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
NOISE = re.compile(r"^\s*<(system-reminder|command-|local-command|task-notification|side-sessions|ci-monitor)", re.I)


def _utc(ts):
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts / 1000 if ts > 1e11 else ts, tz=timezone.utc)
    ts = ts.replace("Z", "+00:00")
    d = datetime.fromisoformat(ts)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _clean(text, n=200):
    text = re.sub(r"</?pasted_content[^>]*>", "", text)
    return " ".join(text.split())[:n]


def _user_texts(content):
    if isinstance(content, str):
        return [content]
    out = []
    for c in content or []:
        if isinstance(c, dict) and c.get("type") == "text":
            out.append(c.get("text", ""))
    return out


def claude_code(start, end):
    events, titles = [], {}
    for path in glob.glob(os.path.join(HOME, ".claude", "projects", "**", "*.jsonl"), recursive=True):
        if datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc) < start:
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") == "custom-title":
                    titles[e.get("sessionId")] = e.get("customTitle", "")
                    continue
                if e.get("type") != "user" or not e.get("timestamp") or e.get("isSidechain"):
                    continue
                t = _utc(e["timestamp"])
                if not (start <= t < end):
                    continue
                for txt in _user_texts((e.get("message") or {}).get("content")):
                    if not txt.strip() or NOISE.match(txt):
                        continue
                    events.append({"time": t, "source": "claude", "session": e.get("sessionId", "")[:8],
                                   "_sid": e.get("sessionId"), "cwd": e.get("cwd", ""),
                                   "branch": e.get("gitBranch", ""), "text": _clean(txt)})
    first = {}
    for ev in sorted(events, key=lambda x: x["time"]):
        first.setdefault(ev["_sid"], ev["text"])
    for ev in events:
        ev["title"] = titles.get(ev["_sid"]) or first.get(ev["_sid"], "")[:80]
    return events


EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}


def claude_artifacts(start, end):
    """What the Claude Code agent touched, per session: files it changed or read, commands it ran.
    Returns {"claude:<session8>": {"edited": {path: n}, "read": {path: n}, "commands": [str]}}."""
    out = {}
    for path in glob.glob(os.path.join(HOME, ".claude", "projects", "**", "*.jsonl"), recursive=True):
        if datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc) < start:
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"tool_use"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") != "assistant" or not e.get("timestamp"):
                    continue
                if not (start <= _utc(e["timestamp"]) < end):
                    continue
                d = out.setdefault(f"claude:{(e.get('sessionId') or '')[:8]}",
                                   {"edited": {}, "read": {}, "commands": []})
                for c in (e.get("message") or {}).get("content") or []:
                    if not isinstance(c, dict) or c.get("type") != "tool_use":
                        continue
                    name, inp = c.get("name", ""), c.get("input") or {}
                    p = inp.get("file_path") or inp.get("notebook_path")
                    if name in EDIT_TOOLS and p:
                        d["edited"][p] = d["edited"].get(p, 0) + 1
                    elif name == "Read" and p:
                        d["read"][p] = d["read"].get(p, 0) + 1
                    elif name in SHELL_TOOLS and inp.get("command"):
                        d["commands"].append(inp.get("description") or _clean(inp["command"], 80))
    return out


def claude_server(start, end):
    """TSV produced by claude_timeline.py on a server (time_utc, session, cwd, kind, text)."""
    events, first = [], {}
    for path in glob.glob(os.path.join(HERE, "server_claude*.tsv")):
        host = os.path.basename(path)[len("server_claude"):-4].strip("_-") or "server"
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 5:
                    continue
                ts, sess, cwd, kind, text = parts[:5]
                try:
                    t = _utc(ts)
                except ValueError:
                    continue
                if not (start <= t < end) or (kind == "user" and NOISE.match(text)):
                    continue
                if kind == "user":
                    first.setdefault(sess, text[:80])
                events.append({"time": t, "source": "claude-server", "session": f"{host}:{sess}",
                               "cwd": cwd, "kind": kind, "text": _clean(text), "_s": sess})
    for ev in events:
        ev["title"] = first.get(ev.pop("_s"), "")
    return events


def deepseek_harness(start, end):
    try:
        from compression import zstd   # Python 3.14+
    except ImportError:
        return []
    events = []
    for path in glob.glob(os.path.join(HOME, ".dsh", "sessions", "*", "session-*", "session.v4.jsonl.zstd")):
        if datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc) < start:
            continue
        try:
            text = zstd.decompress(open(path, "rb").read()).decode("utf-8", "replace")  # multi-frame
        except Exception:
            continue
        cwd, title, sid, mine = "", "", os.path.basename(os.path.dirname(path))[8:16], []
        for line in text.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            typ = e.get("type")
            if typ == "session":
                cwd = e.get("cwd", "")
            elif typ == "session/title":
                title = (e.get("data") or {}).get("title") or title
            elif typ == "user/message":
                d = e.get("data") or {}
                if (d.get("source") or {}).get("kind") != "user":
                    continue
                t = _utc(e.get("time", 0))
                if not (start <= t < end):
                    continue
                for txt in _user_texts(d.get("content")):
                    if txt.strip() and not NOISE.match(txt):
                        mine.append({"time": t, "source": "dsh", "session": sid, "text": _clean(txt)})
        for ev in mine:
            ev["cwd"], ev["title"] = cwd, title or (mine[0]["text"][:80])
        events += mine
    return events


SKIP_SHELL = re.compile(r"^\s*(version\(\)|\(\(\) => \{|db\.getName\(\)|show )", re.S)


def compass(start, end):
    events = []
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "mongodb", "compass")
    for path in glob.glob(os.path.join(base, "*_log.gz")):
        if datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc) < start:
            continue
        raw = open(path, "rb").read()
        try:  # file may still be open (no gzip trailer yet)
            txt = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw).decode("utf-8", "replace")
        except zlib.error:
            continue
        db = ""
        for line in txt.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            msg, attr = e.get("msg", ""), e.get("attr") or {}
            t = _utc(e.get("t", {}).get("$date", "1970-01-01T00:00:00Z"))
            if msg == "Evaluating input":
                inp = attr.get("input", "")
                m = re.match(r'\s*use\(?["\']?([\w.-]+)', inp)
                if m:
                    db = m.group(1)
                if SKIP_SHELL.match(inp) or not (start <= t < end):
                    continue
                events.append({"time": t, "source": "compass", "session": "compass", "cwd": "",
                               "db": db, "title": f"Mongo {db}", "text": _clean(inp, 160)})
            elif msg.startswith("Running ") and attr.get("ns") and msg != "Running collectionStats":
                ns = attr["ns"]
                if ns.startswith(("config.", "admin.", "local.")) or not (start <= t < end):
                    continue
                db = ns.split(".")[0]
                events.append({"time": t, "source": "compass", "session": "compass", "cwd": "",
                               "db": db, "title": f"Mongo {db}",
                               "text": f"{msg[8:]} {ns} {' '.join(attr.get('stages', []))}".strip()})
    return events


def load_all(start, end):
    ev = []
    for fn in (claude_code, claude_server, deepseek_harness, compass):
        try:
            ev += fn(start, end)
        except Exception as e:  # one broken source must not kill the report
            print(f"! source {fn.__name__}: {e}")
    return sorted(ev, key=lambda x: x["time"])


if __name__ == "__main__":
    import sys
    from datetime import timedelta
    sys.stdout.reconfigure(encoding="utf-8")
    day = datetime.strptime(sys.argv[1], "%Y-%m-%d").astimezone()
    s, e = day.astimezone(timezone.utc), (day + timedelta(days=1)).astimezone(timezone.utc)
    for ev in load_all(s, e):
        print(ev["time"].astimezone().strftime("%H:%M:%S"), ev["source"], ev["session"],
              os.path.basename(ev.get("cwd", "").rstrip("\\/")) or ev.get("db", ""), "|", ev["title"][:40], "|", ev["text"][:100])
