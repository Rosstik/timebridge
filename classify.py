"""Step 2: ActivityWatch sessions -> timesheet draft per project.

Usage:
  python classify.py 2026-11-12                 # one day
  python classify.py 2026-11-09 2026-11-13      # date range (inclusive)
  python classify.py 2026-11-12 --llm           # also ask an LLM about unresolved titles

Order of classification for each session ("app | title"):
  1. rules.json "ignore"   -> personal (never leaves this machine)
  2. rules.json "projects" -> that project
  3. generic meetings      -> project of the nearest work session within 15 min
  4. --llm                 -> LLM decides (only titles that passed 1-3, cached in llm_cache.json)
  5. otherwise             -> "unresolved", listed in the draft for you to decide

Writes timesheet_draft_<from>_<to>.json and .md. Nothing is sent to OpenProject.
"""
import argparse, json, os, re, sys, urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from aw_export import build_sessions, DEFAULT_DB
from tasks import extract, assign_tasks
from sources import load_all, claude_artifacts

# which external log explains time spent in which app
APP_SOURCES = {
    "claude.exe": ("claude",),
    "deepseek harness.exe": ("dsh",),
    "mongodbcompass.exe": ("compass",),
    "mongodb compass.exe": ("compass",),
    "code.exe": ("claude",),            # Claude Code inside VS Code
    "windowsterminal.exe": ("claude", "claude-server"),
    "powershell.exe": ("claude", "claude-server"),
    "pwsh.exe": ("claude", "claude-server"),
    "wsl.exe": ("claude", "claude-server"),
}
CHAT_APPS = {"claude.exe", "chatgpt.exe", "deepseek harness.exe"}
GENERIC_CHAT_TITLES = {"", "Claude", "Claude Code", "New chat", "ChatGPT", "DeepSeek Harness",
                       "Save as", "Save As", "Open", "Print", "Settings", "Window Dialog"}
FOLDER_APPS = {"code.exe", "cursor.exe", "windowsterminal.exe", "powershell.exe", "pwsh.exe", "wsl.exe"}
NEIGHBOUR_NAMED = timedelta(minutes=15)   # named chat -> project of work around it
NEIGHBOUR_GENERIC = timedelta(minutes=5)  # bare "Claude" window -> only if work is right next to it
LOOKBACK = timedelta(minutes=45)   # reading an answer long after the last prompt still counts
AGENT_WAIT = timedelta(minutes=20) # idle time after a prompt still counts while the agent works
CALL_TITLE = re.compile(r"Meet –|Google Meet|Zoom Meeting|Personal Meeting Room|\| Microsoft Teams|Video call", re.I)


def make_keep_afk(events):
    """Idle time that still counts: whole calls, and agent apps right after your prompts."""
    prompts = defaultdict(list)
    for ev in events:
        if ev["source"] in ("claude", "claude-server", "dsh") and ev.get("kind", "user") == "user":
            prompts[ev["source"]].append(ev["time"])

    def keep(app, title, ws, we):
        if CALL_TITLE.search(title):   # the call window itself, not the Zoom/Teams launcher
            return [(ws, we)]
        srcs = APP_SOURCES.get(app.lower())
        if not srcs or srcs == ("compass",):
            return []
        return [(t, t + AGENT_WAIT) for src in srcs for t in prompts[src]
                if t <= we and t + AGENT_WAIT >= ws]
    return keep


def enrich(sessions, events):
    """Attach the agent session / Compass database that explains an AW window session."""
    by_src = defaultdict(list)
    for ev in events:
        by_src[ev["source"]].append(ev)
    for s in sessions:
        app = s["app"].lower()
        if app in CHAT_APPS and s["title"].strip() not in GENERIC_CHAT_TITLES:
            # Claude/ChatGPT desktop show the open chat's name in the title: that IS the task
            s["task_id"] = f"chat:{s['title'].strip()}"
            s["task_title"] = s["title"].strip()
            s["is_chat"] = True
            continue
        srcs = APP_SOURCES.get(app)
        if not srcs:
            continue
        cand = [ev for src in srcs for ev in by_src[src]
                if s["_start"] - LOOKBACK <= ev["time"] <= s["_end"]]
        if app in FOLDER_APPS:
            # VS Code / terminal: only an agent session working in the folder shown in the title
            low = s["title"].lower()
            cand = [ev for ev in cand
                    if ev.get("cwd") and re.split(r"[\\/]", ev["cwd"].rstrip("\\/"))[-1].lower() in low]
        if not cand:
            continue
        if srcs == ("compass",):
            dbs = defaultdict(int)
            for ev in cand:
                if ev["time"] >= s["_start"] - timedelta(minutes=5):
                    dbs[ev["db"]] += 1
            db = max(dbs, key=dbs.get) if dbs else cand[-1]["db"]
            shell = [ev["text"] for ev in cand if ev["time"] >= s["_start"] and not ev["text"].startswith(("aggregate", "find", "databaseStats", "collectionInfo", "indexes", "getSearch", "isList", "listCollections", "count", "explain"))]
            s["hint"] = db
            s["ctx_text"] = f"Mongo {db}" + (f": {shell[-1]}" if shell else "")
            continue
        ev = max(cand, key=lambda e: e["time"])
        cwd = ev.get("cwd", "").rstrip("\\/")
        s["hint"] = re.split(r"[\\/]", cwd)[-1] if cwd else ""
        s["task_id"] = f"{ev['source']}:{ev['session']}"
        s["task_title"] = ev.get("title") or ev["text"][:80]
        s["ctx_text"] = ev["text"]
        s["ctx_cwd"] = cwd

HERE = os.path.dirname(os.path.abspath(__file__))
NEIGHBOUR_RULES, ROOMS, MANUAL = [], {}, []
CALL_CODES, CALL_TIMES = {}, {}
NOTES = {}
CALL_MIN_SEC = 120        # calls shorter than this are left out
PERSONAL, UNRESOLVED, MEETING = "_personal", "_unresolved", "_meeting"
MEETING_WINDOW = timedelta(minutes=15)
LLM_MIN_SEC = 60          # don't bother the LLM about titles seen < 1 min in total
ROUND_TO_H = 0.25


def load_rules(path):
    with open(path, encoding="utf-8") as f:
        r = json.load(f)
    ign = [re.compile(p, re.I) for p in r["ignore"]]
    projs = [(p["name"], [re.compile(x, re.I) for x in p["patterns"]], p.get("work_package"))
             for p in r["projects"]]
    meet = re.compile(r.get("unassigned_meetings", "$^"), re.I)
    repos = {k.lower(): v for k, v in r.get("repos", {}).items()}
    global NEIGHBOUR_RULES, ROOMS, MANUAL, CALL_CODES, CALL_TIMES
    ROOMS = r.get("meeting_rooms", {})
    norm = lambda v: PERSONAL if v == "personal" else v
    CALL_CODES = {k: norm(v) for k, v in r.get("calls", {}).get("codes", {}).items()}
    CALL_TIMES = {k: norm(v) for k, v in r.get("calls", {}).get("times", {}).items()}
    mp = os.path.join(os.path.dirname(os.path.abspath(path)), "manual_entries.json")
    MANUAL = json.load(open(mp, encoding="utf-8")) if os.path.exists(mp) else []
    global NOTES     # hand-written task descriptions: {"YYYY-MM-DD | Project | Task": "what was done"}
    np_ = os.path.join(os.path.dirname(os.path.abspath(path)), "task_notes.json")
    NOTES = {k: v for k, v in json.load(open(np_, encoding="utf-8")).items() if not k.startswith("_")} \
        if os.path.exists(np_) else {}
    NEIGHBOUR_RULES = [re.compile(p, re.I) for p in r.get("neighbour", [])]
    return ign, projs, meet, repos


def rule_label(key, sig, ign, projs, meet, repos):
    window = " | ".join(key.split(" | ")[:2])   # ignore-rules look at the window only, not prompt text
    if any(p.search(window) for p in ign):
        return PERSONAL
    # The window / session title decides first; the prompt text only if the title says nothing
    # (a prompt can mention another client in passing).
    head = " | ".join(key.split(" | ")[:2] + key.split(" | ")[3:4])   # app | title | session title
    for part in (head, key):
        for name, pats, _ in projs:
            if any(p.search(part) for p in pats):
                return name
    for hint in (sig.get("repo"), sig.get("board")):
        if hint:
            if hint.lower() in repos:
                return repos[hint.lower()]
            return f"repo:{hint}"   # unknown repo/board -> its own bucket, map it in rules.json "repos"
    if meet.search(key):
        return MEETING
    return UNRESOLVED


def apply_meeting_rooms(sessions, rooms):
    """Zoom shows the room name only while joining, then just "Zoom Meeting".
    rules.json meeting_rooms {room regex: project or "personal"} labels the whole call."""
    if not rooms:
        return
    pats = [(re.compile(k, re.I), PERSONAL if v == "personal" else v) for k, v in rooms.items()]
    cur, last = None, None
    for s in sorted(sessions, key=lambda x: x["_start"]):
        if s["app"].lower() != "zoom.exe":
            continue
        if last and s["_start"] - last > timedelta(minutes=30):
            cur = None
        last = s["_end"]
        hit = next((v for p, v in pats if p.search(s["title"])), None)
        if hit:
            cur = hit
        if cur and (hit or s["title"] in ("Zoom Meeting", "Zoom Workplace", "Connecting…")):
            s["label"] = cur


def apply_calls(sessions, date, tz, label_of):
    """Calls from calls.json (Chrome Meet tabs, the phone). A call with a known project is
    counted like a manual entry; one without a project is only listed, not counted - name it
    in rules.json calls.codes / calls.times. Returns the unassigned calls of the day."""
    path = os.path.join(HERE, "calls.json")
    if not os.path.exists(path):
        return []
    day0 = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=tz)
    day1 = day0 + timedelta(days=1)
    manual = []
    for m in MANUAL:
        if m.get("date") == date:
            manual.append((datetime.strptime(f"{date} {m['start']}", "%Y-%m-%d %H:%M").replace(tzinfo=tz),
                           datetime.strptime(f"{date} {m['end']}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)))
    unassigned = []
    for c in json.load(open(path, encoding="utf-8")):
        a, b = datetime.fromisoformat(c["start"]), datetime.fromisoformat(c["end"])
        if not (day0 <= a < day1) or (b - a).total_seconds() < CALL_MIN_SEC:
            continue
        if any(a < mb and ma < b for ma, mb in manual):     # a manual entry already covers it
            continue
        what = c.get("title") or c.get("code") or ""
        name = f"{c['kind']}: {what}" if what else f"{c['kind']} ({c['source']})"
        when = f"{a.astimezone(tz):%H:%M}"
        project = CALL_CODES.get(c.get("code") or "") or CALL_TIMES.get(f"{date} {when}") \
            or label_of(f"call | {c['kind']} | {what}")
        if project in (None, UNRESOLVED, MEETING):
            unassigned.append({"start": when, "end": f"{b.astimezone(tz):%H:%M}",
                               "min": round((b - a).total_seconds() / 60), "what": name})
            continue
        if project == PERSONAL:
            continue
        a, b = a.astimezone(timezone.utc), b.astimezone(timezone.utc)
        for s in sessions:
            ov = (min(s["_end"], b) - max(s["_start"], a)).total_seconds()
            if ov > 0:
                span = max((s["_end"] - s["_start"]).total_seconds(), 1)
                s["sec"] = max(0.0, s["sec"] * (1 - min(1.0, ov / span)))
        task = f"Call — {what}" if what else f"Call ({c['kind']})"
        sessions.append({"app": "call", "title": name, "_start": a, "_end": b,
                         "sec": (b - a).total_seconds(), "key": "call | " + name,
                         "label": project, "task_id": "call:" + (c.get("code") or c["kind"]),
                         "task_title": task, "manual": True})
    sessions.sort(key=lambda x: x["_start"])
    return unassigned


def apply_manual(sessions, entries, date, tz):
    """Work done away from this PC (e.g. a call from the phone): manual_entries.json.
    PC time inside the same interval is dropped so nothing is counted twice."""
    for m in entries:
        if m.get("date") != date:
            continue
        a = datetime.strptime(f"{date} {m['start']}", "%Y-%m-%d %H:%M").replace(tzinfo=tz).astimezone(timezone.utc)
        b = datetime.strptime(f"{date} {m['end']}", "%Y-%m-%d %H:%M").replace(tzinfo=tz).astimezone(timezone.utc)
        for s in sessions:
            ov = (min(s["_end"], b) - max(s["_start"], a)).total_seconds()
            if ov > 0:
                span = max((s["_end"] - s["_start"]).total_seconds(), 1)
                s["sec"] = max(0.0, s["sec"] * (1 - min(1.0, ov / span)))
        task = m.get("task") or "Meetings / communication"
        sessions.append({"app": "manual", "title": task, "_start": a, "_end": b,
                         "sec": (b - a).total_seconds(), "key": "manual | " + task,
                         "label": m["project"], "task_id": "manual:" + task, "task_title": task,
                         "manual": True})
    sessions.sort(key=lambda x: x["_start"])


def attach_meetings(sessions, project_names):
    """Generic 'Zoom Meeting' / 'Google Meet' -> project worked on right before/after."""
    work = [s for s in sessions if s["label"] in project_names]
    for s in sessions:
        if s["label"] != MEETING:
            continue
        best, dist = None, MEETING_WINDOW
        for w in work:
            d = min(abs(w["_end"] - s["_start"]), abs(s["_end"] - w["_start"]))
            if d <= dist:
                best, dist = w["label"], d
        s["label"] = best or "Meetings (unassigned)"


def attach_chats(sessions, project_names):
    """Unresolved AI-chat time -> project of the work happening around it.
    A named chat keeps its name as the task; a bare 'Claude' window inherits the task too."""
    work = [s for s in sessions if s["label"] in project_names and not s.get("is_chat")]
    for s in sessions:
        if s["label"] != UNRESOLVED or (s["app"].lower() not in CHAT_APPS and not s.get("neighbour")):
            continue
        limit = NEIGHBOUR_NAMED if s.get("is_chat") or s.get("neighbour") else NEIGHBOUR_GENERIC
        best, dist = None, limit
        for w in work:
            d = timedelta(0) if (w["_start"] <= s["_end"] and s["_start"] <= w["_end"]) else \
                min(abs(w["_end"] - s["_start"]), abs(s["_end"] - w["_start"]))
            if d <= dist:
                best, dist = w, d
        if best:
            s["label"] = best["label"]
            s["by_neighbour"] = True
    # all windows of one named chat belong to one project (the one most of it got)
    votes = defaultdict(lambda: defaultdict(float))
    for s in sessions:
        if s.get("is_chat") and s["label"] in project_names:
            votes[s["task_id"]][s["label"]] += s["sec"]
    for s in sessions:
        if s.get("is_chat") and s["task_id"] in votes and s["label"] in (UNRESOLVED, *project_names):
            s["label"] = max(votes[s["task_id"]], key=votes[s["task_id"]].get)


def llm_classify(items, project_names, cache_path):
    """items: {key: seconds}. Returns {key: label}. Uses/updates a JSON cache.
    Off unless you pass --llm: then the window titles listed here (personal ones are already
    filtered out by the ignore rules) are sent to the Anthropic API."""
    cache = {}
    if os.path.exists(cache_path):
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
    todo = [k for k, sec in sorted(items.items(), key=lambda kv: -kv[1])
            if k not in cache and sec >= LLM_MIN_SEC][:150]
    if todo:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            print("! --llm: ANTHROPIC_API_KEY is not set, skipping LLM step", file=sys.stderr)
        else:
            options = project_names + ["personal", "unknown"]
            prompt = (
                "You classify desktop window titles into work projects for a timesheet.\n"
                f"Allowed labels: {json.dumps(options, ensure_ascii=False)}\n"
                "Use 'personal' for leisure, shopping, banking, private chats. "
                "Use 'unknown' if a title could be work but you cannot tell which project. "
                "Do not invent labels.\n"
                "Answer with ONLY a JSON object mapping each input line (verbatim) to a label.\n\n"
                + "\n".join(todo))
            body = json.dumps({
                "model": "claude-haiku-5-5", "max_tokens": 8000,
                "messages": [{"role": "user", "content": prompt}],
            }).encode()
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/messages", data=body,
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01",
                         "content-type": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as resp:
                text = json.load(resp)["content"][0]["text"]
            m = re.search(r"\{.*\}", text, re.S)
            answer = json.loads(m.group(0)) if m else {}
            for k in todo:
                v = answer.get(k, "unknown")
                cache[k] = v if v in options else "unknown"
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False, indent=1)
    out = {}
    for k in items:
        v = cache.get(k)
        if v == "personal":
            out[k] = PERSONAL
        elif v in project_names:
            out[k] = v
    return out


def short_path(p):
    """Last two parts of a path: 'src/app.ts' instead of the whole thing."""
    parts = [x for x in re.split(r"[\\/]", p) if x]
    return "/".join(parts[-2:]) if parts else p


VSCODE_TITLE = re.compile(r"^(?:[●•]\s*)?(?:Preview\s+)?(.+?)(?:\s+-\s+(.+?))?\s+-\s+Visual Studio Code")
EXPLORER_TITLE = re.compile(r"^(.+?)\s+-\s+File Explorer$")


def window_artifacts(app, title):
    """Files / folders visible in the window title: ('file', name) or ('folder', name) or None."""
    app = app.lower()
    if app == "code.exe":
        m = VSCODE_TITLE.match(title)
        if m and "." in m[1] and m[1] not in ("Welcome", "Settings"):
            return ("file", f"{m[2]}/{m[1]}" if m[2] else m[1])
    if app == "explorer.exe":
        m = EXPLORER_TITLE.match(title)
        if m:
            return ("folder", m[1])
    return None


def auto_summary(task, minutes, evidence, details):
    """One line of 'what was done', built only from what was seen: calls, files, commands."""
    names = lambda xs, n=3: ", ".join(x.split("/")[-1] for x in xs[:n]) + (f" and {len(xs) - n} more" if len(xs) > n else "")
    parts = []
    if task.startswith("Call") or task.startswith("Meetings"):
        parts.append(f"call, {minutes} min")
    if details.get("agent_edited"):
        parts.append(f"edits in {names(details['agent_edited'])}")
    elif details.get("agent_read"):
        parts.append(f"went through {names(details['agent_read'])}")
    if details.get("agent_commands"):
        parts.append(f"commands: {'; '.join(details['agent_commands'][:2]).lower()}")
    if details.get("files_open"):
        parts.append(f"open: {names(details['files_open'], 2)}")
    if details.get("folders_open"):
        parts.append(f"folders: {names(details['folders_open'], 2)}")
    if not parts:     # fall back to the first window title that says something
        bare = re.compile(r"^(Claude( Code)?|ChatGPT|Media viewer|New Tab|Task Switching|Google Meet|"
                          r"TelegramDesktop|.*\(\d+\))$", re.I)
        useful = [e for e in evidence if len(e) > 12 and not bare.match(e.strip("‎ "))]
        if useful:
            parts.append(useful[0][:90])
    s = "; ".join(parts)
    return s[:1].upper() + s[1:] if s else ""


def top_keys(counter, n):
    return [k for k, _ in sorted(counter.items(), key=lambda kv: -kv[1])[:n]]


def short(title, n=80):
    title = re.sub(r"\s*[-—–]\s*(Google Chrome|Visual Studio Code|Slack|Microsoft.? Edge)$", "", title)
    return title[:n]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("date_from")
    ap.add_argument("date_to", nargs="?")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--rules", default=os.path.join(HERE, "rules.json"))
    ap.add_argument("--llm", action="store_true")
    a = ap.parse_args()

    try:                       # pull new calls from Chrome / the phone first
        import calls as _calls
        print(_calls.refresh()[1], file=sys.stderr)
    except Exception as e:
        print(f"! calls refresh failed: {e}", file=sys.stderr)
    ign, projs, meet, repos = load_rules(a.rules)
    project_names = [p[0] for p in projs]
    wp = {p[0]: p[2] for p in projs}

    d0 = datetime.strptime(a.date_from, "%Y-%m-%d")
    d1 = datetime.strptime(a.date_to or a.date_from, "%Y-%m-%d")
    days = []
    local_tz = datetime.now().astimezone().tzinfo
    ev_start = d0.replace(tzinfo=local_tz) - timedelta(hours=2)
    ev_end = d1.replace(tzinfo=local_tz) + timedelta(days=1)
    events = load_all(ev_start.astimezone(timezone.utc), ev_end.astimezone(timezone.utc))
    keep_afk = make_keep_afk(events)

    calls_by_day, arts_by_day = {}, {}
    d = d0
    while d <= d1:
        date = d.strftime("%Y-%m-%d")
        sessions, _ = build_sessions(date, a.db, keep_afk=keep_afk)
        enrich(sessions, events)
        for s in sessions:
            s["key"] = f"{s['app']} | {s['title']}"
            if s.get("ctx_text"):
                s["key"] += f" | {s.get('ctx_cwd', '')} | {s.get('task_title', '')} | {s['ctx_text']}"
            sig = extract(s["app"], s["title"])
            if s.get("hint"):
                sig["repo"] = s["hint"]
            else:
                s.update({k: v for k, v in sig.items() if k in ("task_id", "task_title")})
            s["label"] = rule_label(s["key"], sig, ign, projs, meet, repos)
            if s["label"] == UNRESOLVED and any(p.search(s["key"]) for p in NEIGHBOUR_RULES):
                s["neighbour"] = True
        known = set(project_names) | {s["label"] for s in sessions if s["label"].startswith("repo:")}
        apply_meeting_rooms(sessions, ROOMS)
        attach_meetings(sessions, known)
        attach_chats(sessions, known)
        calls_open = apply_calls(sessions, date, local_tz,
                                 lambda k: rule_label(k, {}, ign, projs, meet, repos))
        apply_manual(sessions, MANUAL, date, local_tz)
        day_start = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=local_tz).astimezone(timezone.utc)
        arts_by_day[date] = claude_artifacts(day_start, day_start + timedelta(days=1))
        days.append((date, sessions))
        calls_by_day[date] = calls_open
        d += timedelta(days=1)

    if a.llm:
        unresolved = defaultdict(float)
        for _, ss in days:
            for s in ss:
                if s["label"] == UNRESOLVED:
                    unresolved[s["key"]] += s["sec"]
        decided = llm_classify(unresolved, project_names, os.path.join(HERE, "llm_cache.json"))
        for _, ss in days:
            for s in ss:
                if s["label"] == UNRESOLVED and s["key"] in decided:
                    s["label"] = decided[s["key"]]
                    s["by_llm"] = True

    for _, ss in days:
        assign_tasks(ss)

    draft = {"from": a.date_from, "to": a.date_to or a.date_from, "days": []}
    md = [f"# Timesheet draft {draft['from']} → {draft['to']}", ""]
    for date, ss in days:
        per = defaultdict(lambda: {"sec": 0.0, "titles": defaultdict(float), "llm": False})
        for s in ss:
            p = per[s["label"]]
            p["sec"] += s["sec"]
            p["titles"][s.get("ctx_text") or short(s["title"])] += s["sec"]
            p["llm"] |= s.get("by_llm", False)
        active = sum(s["sec"] for s in ss)
        entries = []
        for label, p in sorted(per.items(), key=lambda kv: -kv[1]["sec"]):
            if label.startswith("_"):
                continue
            if p["sec"] < 180:          # < 3 min: noise
                continue
            hours = max(ROUND_TO_H, round(p["sec"] / 3600 / ROUND_TO_H) * ROUND_TO_H)
            # one timesheet entry per task inside the project
            tasks = defaultdict(lambda: {"sec": 0.0, "titles": defaultdict(float), "how": set(), "id": None,
                                         "ids": set(), "file": defaultdict(float), "folder": defaultdict(float)})
            for s in ss:
                if s["label"] != label:
                    continue
                t = tasks[s.get("task_title") or "(general)"]
                t["sec"] += s["sec"]
                t["id"] = s.get("task_id")
                if s.get("task_id"):
                    t["ids"].add(s["task_id"])
                t["how"].add(s.get("task_how", "none"))
                t["titles"][s.get("ctx_text") or short(s["title"])] += s["sec"]
                wa = window_artifacts(s["app"], s["title"])
                if wa:
                    t[wa[0]][wa[1]] += s["sec"]
            arts = arts_by_day.get(date, {})
            task_entries = []
            for tname, t in sorted(tasks.items(), key=lambda kv: -kv[1]["sec"]):
                if t["sec"] < 60:
                    continue
                ev_top = [x for x, _ in sorted(t["titles"].items(), key=lambda kv: -kv[1])[:4] if x]
                edited, read, cmds = defaultdict(int), defaultdict(int), []
                for i in t["ids"]:
                    a_ = arts.get(i)
                    if a_:
                        for fp, n in a_["edited"].items():
                            edited[short_path(fp)] += n
                        for fp, n in a_["read"].items():
                            read[short_path(fp)] += n
                        cmds += a_["commands"]
                details = {k: v for k, v in {
                    "agent_edited": top_keys(edited, 8),
                    "agent_read": [x for x in top_keys(read, 8) if x not in edited][:6],
                    "agent_commands": list(dict.fromkeys(cmds))[:6],
                    "files_open": top_keys(t["file"], 6),
                    "folders_open": top_keys(t["folder"], 4)}.items() if v}
                note = NOTES.get(f"{date} | {label} | {tname}")
                minutes = round(t["sec"] / 60)
                task_entries.append({
                    "task": tname, "task_id": t["id"],
                    "hours": round(t["sec"] / 3600 / ROUND_TO_H) * ROUND_TO_H,
                    "exact_min": minutes,
                    "summary": note or auto_summary(tname, minutes, ev_top, details),
                    "summary_by": "note" if note else "auto",
                    "how": "+".join(sorted(t["how"])), "evidence": ev_top, "details": details})
            top = [t for t, _ in sorted(p["titles"].items(), key=lambda kv: -kv[1])[:5] if t]
            entries.append({"project": label, "work_package": wp.get(label), "hours": hours,
                            "exact_min": round(p["sec"] / 60), "comment": "; ".join(top[:3]),
                            "evidence": top, "tasks": task_entries,
                            "llm_assisted": p["llm"], "status": "draft"})
        unres = sorted(per[UNRESOLVED]["titles"].items(), key=lambda kv: -kv[1]) if UNRESOLVED in per else []
        day = {"date": date, "active_h": round(active / 3600, 2),
               "personal_h": round(per[PERSONAL]["sec"] / 3600, 2) if PERSONAL in per else 0,
               "unresolved_h": round(per[UNRESOLVED]["sec"] / 3600, 2) if UNRESOLVED in per else 0,
               "entries": entries,
               "unresolved_top": [[t, round(sec / 60, 1)] for t, sec in unres[:15] if sec >= 60],
               "calls_unassigned": calls_by_day.get(date, [])}
        draft["days"].append(day)

        md.append(f"## {date} — active {day['active_h']} h "
                  f"(personal {day['personal_h']} h, unresolved {day['unresolved_h']} h)")
        if not entries:
            md.append("_no work time recognised_")
        for e in entries:
            flag = " 🤖" if e["llm_assisted"] else ""
            md.append(f"- **{e['project']}** — {e['hours']} h ({e['exact_min']} min){flag}")
            for t in e["tasks"]:
                mark = {"explicit": "", "inherited": " ↩", "none": ""}.get(t["how"], " ↩")
                md.append(f"  - {t['task']} — {t['exact_min']} min{mark}: {'; '.join(t['evidence'][:2])}")
                if t.get("summary"):
                    md.append(f"    - **{'✎ ' if t['summary_by'] == 'note' else ''}{t['summary']}**")
                dt_ = t.get("details", {})
                for key, label_ in (("agent_edited", "changed by agent"), ("agent_read", "read by agent"),
                                    ("agent_commands", "agent ran"), ("files_open", "files open"),
                                    ("folders_open", "folders")):
                    if dt_.get(key):
                        md.append(f"    - {label_}: {', '.join(dt_[key])}")
        if day["unresolved_top"]:
            md.append("  - unresolved: " + "; ".join(f"{t} ({m}m)" for t, m in day["unresolved_top"][:8]))
        if day["calls_unassigned"]:
            md.append("- 📞 calls without a project (not counted; name them in rules.json calls): "
                      + "; ".join(f"{c['start']}–{c['end']} {c['what']} ({c['min']}m)" for c in day["calls_unassigned"]))
        md.append("")

    totals = defaultdict(float)
    for day in draft["days"]:
        for e in day["entries"]:
            totals[e["project"]] += e["hours"]
    md += ["## Totals"] + [f"- {k}: {v} h" for k, v in sorted(totals.items(), key=lambda kv: -kv[1])]

    base = f"timesheet_draft_{draft['from']}_{draft['to']}"
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(draft, f, ensure_ascii=False, indent=1)
    with open(base + ".md", "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print("\n".join(md))


if __name__ == "__main__":
    main()
