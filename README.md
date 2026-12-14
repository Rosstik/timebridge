# timebridge

Turns a day of raw computer activity into a timesheet draft by project and task:
"Project Beta, fix the report export, 52 min" instead of "Chrome, 2 hours".

It sits on top of [ActivityWatch](https://activitywatch.net/) (requires it, doesn't replace it)
and adds what a window tracker can't see on its own: which Claude chat you were in, what your
AI agents were doing, and how long your calls really were.

The story behind it: [How I track billable hours when AI agents do half the work](https://rosshoncharuk.com/notes/automatic-time-tracking/).

## What's inside

| File | What it does |
|---|---|
| `windows/aw_watcher_claude.ps1` | Collector: reads the open chat's name in the Claude desktop app through UI Automation and sends it to ActivityWatch as heartbeats (bucket `aw-watcher-claude_<host>`). |
| `windows/aw_watchdog.ps1` | Watchdog: restarts ActivityWatch if its server dies, restarts a window watcher that is alive but silent, keeps the Claude collector running, cleans up the Phone Link 1.26102 process leak. |
| `windows/aw_hidden_run.cs` | 10-line launcher, so the scheduled task starts the watchdog without a window. Build command in the file. |
| `windows/install.ps1` | Registers the scheduled task: at logon, every 10 minutes, on unlock. |
| `aw_export.py` | Copies the ActivityWatch database (never touches the original), keeps only time at the keyboard, merges events into sessions. |
| `sources.py` | Extra "what was I doing" sources: Claude Code logs, DeepSeek Harness sessions, MongoDB Compass queries, server logs from `claude_timeline.py`. |
| `claude_timeline.py` | Run on a server over SSH: prints a compact timeline of Claude Code sessions there. |
| `tasks.py` | Pulls task ids and names out of titles (Trello, Jira, GitLab, OpenProject, repositories) and keeps a task "sticky" between them. |
| `calls.py` | Calls from the Chrome history (Google Meet) and from an Android phone over `adb` (the phone keeps ~10 days). Writes `calls.json`. |
| `classify.py` | Sessions → project → task → minutes, plus a one-line note, for a day or a range. Writes `timesheet_draft_<from>_<to>.json` and `.md`. |
| `rules.example.json` | Example rules with made-up projects. |

## How time finds its project

1. `ignore` rules: personal things never leave the computer and never land in a report.
2. `projects` rules: keywords in titles, `repos`, `meeting_rooms` and `calls` point to a project.
3. Neighbours: a general call goes to the nearest work session within 15 minutes; a bare AI chat goes to the work around it.
4. Optional `--llm`: unresolved titles (after the ignore rules) go to the Anthropic API. Off by default; I never turned it on.
5. Everything else stays `unresolved`, and you decide.

Idle time still counts in two cases: a whole call, and up to 20 minutes of waiting for an AI agent after a prompt.

## Setup (Windows)

1. Install ActivityWatch and Python 3 (3.14+ for DeepSeek Harness logs, which need `compression.zstd`). No other dependencies.
2. Put this folder somewhere like `%USERPROFILE%\Tools\timebridge` (not under `%LOCALAPPDATA%` if you run commands from an MSIX app such as Claude desktop: those writes are redirected into the package).
3. Build the launcher: `cd windows; Add-Type -OutputAssembly aw_hidden_run.exe -OutputType WindowsApplication -TypeDefinition (Get-Content -Raw aw_hidden_run.cs)`.
4. `powershell -ExecutionPolicy Bypass -File windows\install.ps1`.
5. `copy rules.example.json rules.json` and write your own rules.
6. Each day or week: `python calls.py`, then `python classify.py 2026-12-08 2026-12-12`.

## Privacy

Everything stays on your computer. Sources are read from copies; nothing is sent anywhere unless you add `--llm`.
Your `rules.json`, day exports, calls and drafts are in `.gitignore`: never commit them.

## Status

Personal tool, shared as is. Not done yet: sending entries to OpenProject, a daily confirmation step, regular phone collection without a cable.

MIT License.
