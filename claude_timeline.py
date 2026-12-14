"""Read-only: print a compact timeline of Claude Code sessions on this machine.

Run on a server over SSH from PowerShell:
  Get-Content claude_timeline.py | ssh <user>@<host> "python3 - 2026-12-01" > server_claude_<host>.tsv

Output (TSV): time_utc, session, cwd, kind (user|bash|tool), text (shortened).
Reads ~/.claude/projects/**/*.jsonl only; changes nothing.
"""
import glob, json, os, sys, datetime as dt

since = sys.argv[1] if len(sys.argv) > 1 else (dt.date.today() - dt.timedelta(days=1)).isoformat()
since_ts = dt.datetime.fromisoformat(since).timestamp()
root = os.path.expanduser("~/.claude/projects")


def clean(s, n):
    return " ".join(str(s).split())[:n]


for path in sorted(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)):
    if os.path.getmtime(path) < since_ts:
        continue
    sess = os.path.basename(path)[:8]
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            ts = e.get("timestamp", "")
            if not ts or ts[:10] < since:
                continue
            cwd = e.get("cwd", "")
            msg = e.get("message") or {}
            content = msg.get("content")
            if e.get("type") == "user":
                if isinstance(content, str):
                    print(f"{ts[:19]}\t{sess}\t{cwd}\tuser\t{clean(content, 300)}")
                elif isinstance(content, list):
                    for c in content:
                        if isinstance(c, dict) and c.get("type") == "text":
                            print(f"{ts[:19]}\t{sess}\t{cwd}\tuser\t{clean(c.get('text', ''), 300)}")
            elif e.get("type") == "assistant" and isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "tool_use":
                        inp = c.get("input") or {}
                        if c.get("name") == "Bash":
                            print(f"{ts[:19]}\t{sess}\t{cwd}\tbash\t{clean(inp.get('command', ''), 200)}")
                        else:
                            arg = inp.get("file_path") or inp.get("pattern") or inp.get("url") or ""
                            print(f"{ts[:19]}\t{sess}\t{cwd}\ttool\t{c.get('name')} {clean(arg, 120)}")
