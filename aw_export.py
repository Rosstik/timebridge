"""Read-only ActivityWatch day exporter.

Usage: python aw_export.py YYYY-MM-DD [--db PATH] [--min-sec 120]

Copies the AW database to a temp file first (never touches the original),
keeps only window time where the user was not AFK, merges consecutive
events with the same app+title into sessions, and writes:
  day_<date>.json  - timeline + totals (input for the classifier step)
  day_<date>.md    - human-readable summary
"""
import argparse, json, os, re, shutil, sqlite3, tempfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone

DEFAULT_DB = os.path.expandvars(
    r"%LOCALAPPDATA%\activitywatch\activitywatch\aw-server\peewee-sqlite.v2.db")
GAP_SEC = 30  # same app+title separated by less than this -> one session


def parse_ts(s):
    return datetime.fromisoformat(s)


def load(db, bucket_prefix, start, end):
    c = sqlite3.connect(db)
    key = c.execute("select key from bucketmodel where id like ?",
                    (bucket_prefix + "%",)).fetchone()
    if not key:
        c.close()
        return []
    rows = c.execute(
        "select timestamp, duration, datastr from eventmodel where bucket_id=? "
        "and timestamp >= ? and timestamp < ? order by timestamp",
        (key[0], (start - timedelta(hours=1)).isoformat(sep=" "), end.isoformat(sep=" "))).fetchall()
    c.close()
    out = []
    for ts, dur, data in rows:
        s = parse_ts(ts)
        e = s + timedelta(seconds=dur)
        s, e = max(s, start), min(e, end)
        if e > s:
            out.append((s, e, json.loads(data)))
    return out


def intersect(windows, active):
    """Clip window events to not-AFK intervals."""
    res, j = [], 0
    for ws, we, d in windows:
        for as_, ae, _ in active:
            s, e = max(ws, as_), min(we, ae)
            if e > s:
                res.append((s, e, d))
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("date")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--min-sec", type=int, default=120,
                    help="sessions shorter than this are dropped from the timeline")
    a = ap.parse_args()
    sessions, tz = build_sessions(a.date, a.db)
    write_reports(a, sessions, tz)


def _union(intervals):
    out = []
    for s, e in sorted(intervals):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


CLAUDE_TITLE_SUFFIX = re.compile(r"\s+-\s+Claude( Code)?$")


def overlay_claude_titles(win, titles):
    """Claude's window title is often just "Claude". aw-watcher-claude records the title of the
    page inside the window (the open chat / Code session); swap it in where the two overlap."""
    if not titles:
        return win
    out = []
    for ws, we, d in win:
        if d.get("app", "").lower() != "claude.exe":
            out.append((ws, we, d)); continue
        cur = ws
        for ts, te, td in titles:
            s, e = max(cur, ts), min(we, te)
            if e <= s:
                continue
            if s > cur:
                out.append((cur, s, d))
            name = CLAUDE_TITLE_SUFFIX.sub("", td.get("title", "")).strip()
            if td.get("thread"):  # open project thread: "<project> > <thread>"
                name = f"{name} > {td['thread']}"
            out.append((s, e, dict(d, title=name or d.get("title", ""))))
            cur = e
        if cur < we:
            out.append((cur, we, d))
    return out


def build_sessions(date, db=DEFAULT_DB, keep_afk=None):
    """Return (sessions, tz) for a local calendar day; each session has
    app, title, _start, _end (UTC datetimes) and sec (active seconds).

    keep_afk(app, title, start, end) -> list of (start, end) during which this
    window counts even if keyboard/mouse were idle (calls, waiting for an agent)."""
    tz = datetime.now().astimezone().tzinfo
    day = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=tz)
    start, end = day.astimezone(timezone.utc), (day + timedelta(days=1)).astimezone(timezone.utc)

    tmpdir = tempfile.mkdtemp()
    tmp = os.path.join(tmpdir, "aw.db")
    shutil.copy2(db, tmp)
    for suffix in ("-wal", "-shm"):  # AW may be running: take its WAL too
        if os.path.exists(db + suffix):
            shutil.copy2(db + suffix, tmp + suffix)

    win = load(tmp, "aw-watcher-window", start, end)
    win = overlay_claude_titles(win, load(tmp, "aw-watcher-claude-title", start, end))
    afk = load(tmp, "aw-watcher-afk", start, end)
    active = [x for x in afk if x[2].get("status") == "not-afk"]
    if not active:
        events = win
    elif keep_afk is None:
        events = intersect(win, active)
    else:
        act = [(s, e) for s, e, _ in active]
        events = []
        for ws, we, d in win:
            extra = keep_afk(d.get("app", ""), d.get("title", ""), ws, we) or []
            for s, e in _union(act + list(extra)):
                s, e = max(ws, s), min(we, e)
                if e > s:
                    events.append((s, e, d))
    events.sort(key=lambda x: x[0])

    sessions = []
    for s, e, d in events:
        app, title = d.get("app", "?"), d.get("title", "")
        last = sessions[-1] if sessions else None
        if last and last["app"] == app and last["title"] == title \
                and (s - last["_end"]).total_seconds() < GAP_SEC:
            last["_end"] = max(last["_end"], e)
            last["sec"] += (e - s).total_seconds()
        else:
            sessions.append({"app": app, "title": title, "_start": s, "_end": e,
                             "sec": (e - s).total_seconds()})
    shutil.rmtree(tmpdir, ignore_errors=True)
    return sessions, tz


def write_reports(a, sessions, tz):
    totals_app, totals_title = defaultdict(float), defaultdict(float)
    for x in sessions:
        totals_app[x["app"]] += x["sec"]
        totals_title[(x["app"], x["title"])] += x["sec"]

    timeline = [{
        "start": x["_start"].astimezone(tz).strftime("%H:%M"),
        "end": x["_end"].astimezone(tz).strftime("%H:%M"),
        "min": round(x["sec"] / 60, 1), "app": x["app"], "title": x["title"],
    } for x in sessions if x["sec"] >= a.min_sec]

    total = sum(totals_app.values())
    result = {
        "date": a.date,
        "active_hours": round(total / 3600, 2),
        "sessions_total": len(sessions),
        "sessions_kept": len(timeline),
        "short_sessions_hours": round(sum(x["sec"] for x in sessions if x["sec"] < a.min_sec) / 3600, 2),
        "by_app": sorted(([k, round(v / 60, 1)] for k, v in totals_app.items()), key=lambda r: -r[1]),
        "by_title": sorted(([k[0], k[1], round(v / 60, 1)] for k, v in totals_title.items()),
                           key=lambda r: -r[2])[:60],
        "timeline": timeline,
    }
    with open(f"day_{a.date}.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)

    md = [f"# {a.date} — active {result['active_hours']} h",
          f"{result['sessions_total']} sessions, {result['sessions_kept']} ≥ {a.min_sec}s; "
          f"{result['short_sessions_hours']} h lost in short switches\n",
          "## By app (min)"] + [f"- {a_} — {m}" for a_, m in result["by_app"][:15]] + \
         ["\n## Top titles (min)"] + [f"- {m} · {a_} · {t[:110]}" for a_, t, m in result["by_title"][:30]] + \
         ["\n## Timeline"] + [f"- {x['start']}–{x['end']} ({x['min']}m) {x['app']} · {x['title'][:100]}"
                              for x in timeline]
    with open(f"day_{a.date}.md", "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print("\n".join(md[:40]))


if __name__ == "__main__":
    main()
