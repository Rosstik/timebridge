"""Collect calls (start, end, what) from places ActivityWatch can't see well:

- Chrome history: every meet.google.com/<code> visit and how long the tab stayed on it.
  The tab title gives the meeting name ("Acme weekly sync").
- The Android phone over adb (when it is plugged in with USB debugging on):
  Android logs when call screens and call services start and stop - Meet (also inside
  Gmail), phone calls, Telegram, WhatsApp, Zoom. The phone keeps this for ~10 days,
  so run this at least weekly.

Everything is merged into calls.json next to this file and kept there for good.
classify.py reads calls.json and adds the calls to the timesheet.

Usage:  python calls.py            # refresh calls.json
        python calls.py --show     # also print what is in it
"""
import argparse, json, os, re, shutil, sqlite3, subprocess, sys, tempfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "calls.json")
DUMPS = os.path.join(HERE, "phone_dumps")
CHROME_HISTORY = os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data\Default\History")
# Not under AppData\Local: a Store/installer-managed Python sees its own private copy of it.
ADB = os.path.expandvars(r"%USERPROFILE%\Tools\platform-tools\adb.exe")
MIN_SEC = 60            # shorter calls are dropped
JOIN_GAP = 90           # a drop + rejoin within this many seconds is one call
MEET_CODE = re.compile(r"meet\.google\.com/([a-z]{3}-[a-z]{4}-[a-z]{3})")

# (package regex, class regex) of a foreground service / screen that is up for the whole call
PHONE_KINDS = [
    ("Meet",     r"com\.google\.android\.(gm|apps\.tachyon)$", r"conference.*ForegroundService|ForegroundService0$"),
    ("Phone",    r"incallui$",                                 r"InCallServiceImpl$"),
    ("Telegram", r"^org\.telegram\.messenger",                 r"VoIPService$"),
    ("WhatsApp", r"^com\.whatsapp",                            r"calling\.service\.|VoiceFGService$"),
    # Zoom's Android code lives in com.zipow.videobox.*; not seen on this phone yet, so the
    # pattern is wide: any Zoom service with Conf/Meeting in its name.
    ("Zoom",     r"^us\.zoom\.videomeetings",                  r"(?i)(conf|meeting)\w*service"),
]


def merge(items):
    """Join pieces of the same call that overlap or are split by a short drop."""
    items = sorted(items, key=lambda c: (c["source"], c["kind"], c.get("code") or "", c["start"]))
    out = []
    for c in items:
        p = out[-1] if out else None
        if p and (p["source"], p["kind"], p.get("code")) == (c["source"], c["kind"], c.get("code")) \
                and datetime.fromisoformat(c["start"]) - datetime.fromisoformat(p["end"]) <= timedelta(seconds=JOIN_GAP):
            p["end"] = max(p["end"], c["end"])
            if c.get("title") and len(c["title"]) > len(p.get("title") or ""):
                p["title"] = c["title"]
            continue
        out.append(dict(c))
    return out


def from_chrome():
    if not os.path.exists(CHROME_HISTORY):
        return []
    tmp = os.path.join(tempfile.mkdtemp(), "History")
    shutil.copy(CHROME_HISTORY, tmp)            # Chrome keeps the file locked
    db = sqlite3.connect(tmp)
    rows = db.execute("""select v.visit_time, v.visit_duration, u.url, u.title from visits v
                         join urls u on v.url = u.id where u.url like '%meet.google.com/%'""").fetchall()
    db.close()
    epoch = datetime(1601, 1, 1, tzinfo=timezone.utc)
    out = []
    for vt, dur, url, title in rows:
        m = MEET_CODE.search(url)
        if not m or not dur or dur < MIN_SEC * 10**6:
            continue
        a = (epoch + timedelta(microseconds=vt)).astimezone()
        b = a + timedelta(microseconds=dur)
        title = re.sub(r"^Meet\s*[–-]\s*", "", title or "").strip()
        if title == m[1]:
            title = ""
        out.append({"source": "chrome", "kind": "Meet", "code": m[1], "title": title,
                    "start": a.isoformat(timespec="seconds"), "end": b.isoformat(timespec="seconds")})
    return out


def from_phone():
    if not os.path.exists(ADB):
        return [], "adb is not installed"
    try:
        devs = subprocess.run([ADB, "devices"], capture_output=True, text=True, timeout=20).stdout
    except Exception as e:
        return [], f"adb failed: {e}"
    if not re.search(r"\tdevice$", devs, re.M):
        return [], "no phone connected (USB debugging)"
    # --checkin returns every day not handed out before and then marks them as read, so the
    # next run continues where this one stopped (keep the raw dump: it can't be asked twice).
    # The plain dump adds today's events, which checkin leaves for next time.
    text = ""
    for args in (["dumpsys", "usagestats", "--checkin"], ["dumpsys", "usagestats"]):
        r = subprocess.run([ADB, "shell", *args], capture_output=True, timeout=180)
        text += r.stdout.decode("utf-8", "ignore") + "\n"
    os.makedirs(DUMPS, exist_ok=True)
    with open(os.path.join(DUMPS, datetime.now().strftime("usagestats_%Y-%m-%d_%H%M.txt")), "w", encoding="utf-8") as f:
        f.write(text)
    out = parse_phone(text)
    return out, f"{len(out)} call pieces from the phone"


def parse_phone(text):
    rx = re.compile(r'time=(?:"([^"]+)"|(\d{13})) type=(FOREGROUND_SERVICE_START|FOREGROUND_SERVICE_STOP) '
                    r'package=(\S+)(?: class=(\S+))?')
    phone_tz = datetime.now().astimezone().tzinfo      # the "..." form is in the phone's local time
    evs = set()
    for m in rx.finditer(text):
        if m[2]:
            t = datetime.fromtimestamp(int(m[2]) / 1000, timezone.utc).astimezone()
        else:
            t = datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S").replace(tzinfo=phone_tz)
        evs.add((t, m[3], m[4], m[5] or ""))   # keep ms: services stop+start within one second
    out, open_ = [], {}
    for t, typ, pkg, cls in sorted(evs):
        kind = next((k for k, pp, cp in PHONE_KINDS if re.search(pp, pkg) and re.search(cp, cls)), None)
        if not kind:
            continue
        key = (pkg, cls)
        if typ == "FOREGROUND_SERVICE_START":
            open_.setdefault(key, t)
        elif key in open_:
            a = open_.pop(key)
            if (t - a).total_seconds() >= 5:
                out.append({"source": "phone", "kind": kind, "code": None, "title": "",
                            "start": a.isoformat(timespec="seconds"), "end": t.isoformat(timespec="seconds")})
    return out


def refresh(phone_files=()):
    """Update calls.json from Chrome, the phone (if plugged in) and saved dumps. Returns (calls, note)."""
    old = json.load(open(OUT, encoding="utf-8")) if os.path.exists(OUT) else []
    chrome = from_chrome()
    phone, note = from_phone()
    for p in phone_files:
        phone += parse_phone(open(p, encoding="utf-8-sig", errors="ignore").read())
    calls = merge(old + chrome + phone)
    calls = [c for c in calls
             if (datetime.fromisoformat(c["end"]) - datetime.fromisoformat(c["start"])).total_seconds() >= MIN_SEC]
    calls.sort(key=lambda c: c["start"])
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(calls, f, ensure_ascii=False, indent=1)
    return calls, f"calls.json: {len(calls)} calls (chrome pieces {len(chrome)}; phone: {note})"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--phone-file", nargs="*", default=[], help="also read saved usagestats dumps")
    a = ap.parse_args()
    calls, note = refresh(a.phone_file)
    print(note)
    if a.show:
        for c in calls:
            s, e = datetime.fromisoformat(c["start"]), datetime.fromisoformat(c["end"])
            print(f"{s:%a %d.%m %H:%M}-{e:%H:%M} {(e - s).total_seconds() / 60:5.0f}m "
                  f"{c['source']:6} {c['kind']:8} {c.get('code') or '':13} {c.get('title') or ''}")


if __name__ == "__main__":
    main()
