"""Task-level signals from window titles.

extract(app, title) -> dict with any of:
  task_id    stable id, e.g. "trello:Acme app#51", "jira:ACME-123", "gitlab:team/acme-website#12"
  task_title human-readable name of the task
  repo       code repository / working folder name (project hint)
  board      tracker board name (project hint)
"""
import re
from datetime import timedelta

STICKY = timedelta(hours=2)   # untagged work inherits the last task of the project within this window

TRELLO = re.compile(r"#(\d+):\s*(.+) on ([^|]+?) \| Trello")
GITHUB_REPO = re.compile(r"· ([\w.-]+)/([\w.-]+)(?:\s*-\s*Google Chrome)?$")
COMM = re.compile(r"Meet –|Google Meet|Zoom|^slack\.exe|Microsoft Teams|tl;dv", re.I)
COMM_TASK = "Meetings / communication"
TRELLO_BOARD = re.compile(r"^(.+?) \| Trello")
JIRA_KEY = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d+)\b")
JIRA_TITLE = re.compile(r"\[?([A-Z][A-Z0-9]{1,9}-\d+)\]?\s*[:\-–]?\s*(.+?)\s*-\s*(?:[\w .]+ )?Jira")
GIT_ISSUE = re.compile(r"(.+?) · (Issue|Merge request|Pull Request) [#!](\d+) · (.+?)(?: · GitLab| · GitHub|$)")
GITLAB_REPO = re.compile(r"·\s*([\w.-]+)\s*/\s*([\w.-]+)\s*· GitLab")
GITLAB_COMMIT = re.compile(r"^(.+?) \(([0-9a-f]{7,8})\) · Commits · \w+ / ([\w.-]+)")
OPENPROJECT = re.compile(r"#(\d+):?\s*(.+?) [-|] .*OpenProject|OpenProject.*work_packages/(\d+)")
VSCODE = re.compile(r"^[●\s]*(.+?) - ([\w.\-]+)(?: \[[^\]]+\])? - Visual Studio Code")
VSCODE_NOFILE = re.compile(r"^[●\s]*([\w.\-]+)(?: \[[^\]]+\])? - Visual Studio Code")
CURSOR = re.compile(r"^[●\s]*(.+?) - ([\w.\-]+) - Cursor")
TERMINAL = re.compile(r"[\w.-]+@[\w.-]+:\s*~/([\w.-]+)")
BRANCH_TASK = re.compile(r"\b(?:feature|fix|bugfix|task)/(?:([A-Z]+-\d+)|(\d+))", re.I)


def extract(app, title):
    out = {}
    m = TRELLO.search(title)
    if m:
        n, name, board = m.groups()
        return {"task_id": f"trello:{board}#{n}", "task_title": f"#{n} {name}", "board": board}
    m = OPENPROJECT.search(title)
    if m:
        n = m.group(1) or m.group(3)
        return {"task_id": f"op:{n}", "task_title": f"#{n} {m.group(2) or ''}".strip(), "wp": int(n)}
    m = GIT_ISSUE.search(title)
    if m:
        name, kind, n, repo = m.groups()
        repo = repo.split("/")[-1].strip()
        return {"task_id": f"git:{repo}#{n}", "task_title": f"{repo}#{n} {name}", "repo": repo}
    if "Jira" in title:
        m = JIRA_TITLE.search(title)
        if m:
            return {"task_id": f"jira:{m.group(1)}", "task_title": f"{m.group(1)} {m.group(2)}",
                    "board": m.group(1).split("-")[0]}
        m = JIRA_KEY.search(title)
        if m:
            return {"task_id": f"jira:{m.group(1)}", "task_title": m.group(1),
                    "board": m.group(1).split("-")[0]}
        return {}
    m = GITLAB_COMMIT.search(title)
    if m:
        out["repo"] = m.group(3)
    m = GITLAB_REPO.search(title)
    if m:
        out["repo"] = m.group(2)
    elif "GitHub" in title or "·" in title:
        m = GITHUB_REPO.search(title)
        if m:
            out["repo"] = m.group(2)
    if app.lower() in ("code.exe", "cursor.exe"):
        m = VSCODE.search(title) or CURSOR.search(title)
        if m:
            out["repo"] = m.group(2)
            out["file"] = m.group(1)
        else:
            m = VSCODE_NOFILE.search(title)
            if m:
                out["repo"] = m.group(1)
    if app.lower() in ("windowsterminal.exe", "powershell.exe", "pwsh.exe", "wsl.exe", "mintty.exe"):
        m = TERMINAL.search(title)
        if m:
            out["repo"] = m.group(1)
    m = BRANCH_TASK.search(title)
    if m:
        out["task_id"] = f"jira:{m.group(1)}" if m.group(1) else f"op:{m.group(2)}"
        out["task_title"] = m.group(1) or f"#{m.group(2)}"
    if "Trello" in title and "board" not in out:
        m = TRELLO_BOARD.search(title)
        if m:
            out["board"] = m.group(1)
    return out


def assign_tasks(sessions):
    """Give every work session a task. Explicit task ids win; otherwise the session
    inherits the last task seen in the same project within STICKY; else '(general)'."""
    last = {}  # project -> (task_id, task_title, end_time)
    for s in sorted(sessions, key=lambda x: x["_start"]):
        p = s["label"]
        if p.startswith("_"):
            continue
        if COMM.search(f"{s['app']} | {s['title']}"):
            s["task_id"], s["task_title"], s["task_how"] = None, COMM_TASK, "explicit"
            continue   # meetings don't start or extend a task streak
        if s.get("task_id"):
            last[p] = (s["task_id"], s["task_title"], s["_end"])
            s["task_how"] = "explicit"
            continue
        prev = last.get(p)
        if prev and s["_start"] - prev[2] <= STICKY:
            s["task_id"], s["task_title"] = prev[0], prev[1]
            s["task_how"] = "inherited"
            last[p] = (prev[0], prev[1], s["_end"])
        else:
            s["task_id"], s["task_title"], s["task_how"] = None, "(general)", "none"
