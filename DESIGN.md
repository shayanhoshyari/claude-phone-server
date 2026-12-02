# claude-phone-server design

Lets you use your Mac from the Claude phone app with the lid closed. This file is the spec; the code follows it, and `SKILL.md` links here instead of repeating it.

Two parts, each turned on or off on its own:

- **awake**: the Mac stays awake with the lid closed while it is on AC power.
- **rc**: one `claude remote-control` server runs in a folder you choose (the repo root, below), so the phone app can start new sessions there. It is named after that folder.

## Why

- With the lid closed, the Mac sleeps even on AC and with `caffeinate -i` running, so the phone app shows sessions as disconnected. Only `pmset -a disablesleep 1` (or an external display) keeps it awake.
- Remote Control is on for every session (`/config`). That puts sessions started at the laptop on the phone, but starting a new one from the phone needs `claude remote-control` running.

## Architecture

```plantuml
@startuml
left to right direction
skinparam shadowing false
skinparam roundCorner 12

package "**Clients**" {
  rectangle "Claude Code\nruns the CLI\n(status, awake/rc on|off)" as cc
  rectangle "ui\nyou, with one-key toggles" as ui
}
package "**Read by the ui only**" {
  rectangle "claude -p /usage\nevery 2 min" as usage
  file "~/.claude/sessions/*.json\nevery 5 s" as sessions
  rectangle "md-viewer list --json\nevery 30 s" as mdv
}
package "**Daemon**" {
  rectangle "claude-phone-server daemon\nalways running, kept up by launchd" as daemon
  file "state.json\nwanted" as state
}
package "**What happens**" {
  rectangle "Mac stays awake\n(only on AC)" as awake
  rectangle "claude remote-control\n→ sessions from the phone" as rc
}

cc --> daemon : daemon.sock
ui <--> daemon : daemon.sock,\nchanges pushed
daemon <-> state : saves on change,\nloads on start
ui --> usage : runs
ui --> sessions : reads
ui --> mdv : runs
daemon --> awake
daemon --> rc
@enduml
```

The daemon is the only process that acts, reads macOS, or writes a file. Clients only talk to it.

- **Daemon** (`claude-phone-server daemon`). launchd starts it at login and again if it dies (`KeepAlive`, which implies `RunAtLoad`), so it is always running. With both parts off it sits idle. It:
  - answers requests on the socket, applies them, and replies with the new state;
  - checks power and the lid every 30 s, the one thing no request tells it about;
  - notices at once when `claude remote-control` exits, since it is its parent, and starts it again if rc is wanted: up to 3 tries, 10 s apart, then it gives up and status says so with the count. A run that lasted 60 s or more counts as healthy, so the next exit starts the count over. `rc on` starts over too;
  - keeps what is actual in memory, rebuilt from the system when it starts. A `claude remote-control --name <repo folder name>` it did not start (left over from a daemon that was killed outside launchd) is stopped, since the daemon cannot watch it;
  - takes an exclusive `flock` on `daemon.lock` at start, so a second daemon exits. The OS drops the lock if the daemon dies;
  - on a normal stop (launchd's SIGTERM, or SIGINT when run by hand), sets `disablesleep` 0 and stops rc before it exits. `disablesleep` is a persistent macOS setting, and with no daemon nothing would pause it on battery.
- **Restarts.** A daemon restart also restarts `claude remote-control` and ends the sessions started from the phone: a normal stop stops rc, and after a crash or `kill -9` the new daemon stops the one left over (see above) and starts its own. That is fine: it is rare (a crash, or an install reloading it), and a conversation can be resumed from the phone.
- **Socket** (`daemon.sock`, a Unix socket, mode 0600). One JSON request per line, one JSON reply per line. Only your user can open it, unlike a localhost port. Requests:
  - `{"op": "status"}`;
  - `{"op": "set", "awake": true}`, with `awake`, `rc` or both, as booleans;
  - `{"op": "watch"}`: the daemon replies with the state at once, then pushes it on every change, which is how the ui stays current without polling.

  A reply is `{"ok": true, "state": {...}}` or `{"ok": false, "error": "..."}`. The state holds what is wanted, what is actual for each part, and the repo root.
- **state.json**. Only what is wanted, `{"awake": bool, "rc": bool}`, written by the daemon on every change and read when it starts. It is on disk because wanted can differ from actual on purpose: on battery awake is paused, and only the file says to turn it on again at the next plug-in. With the daemon down, `status` prints it and says the daemon is down.
- **Clients.** Every command but `daemon` is a client: it connects, sends one request, prints the reply, and exits. The ui is a client that stays connected. Closing it, or never opening it, changes nothing.
- **ui.** A dashboard for the terminal tab left open on this Mac, see [ui](#ui).

On battery with awake on, the daemon lets the Mac sleep again (`disablesleep` 0) and posts a macOS notification, "Awake paused: on battery". If the lid is already closed, it also runs `pmset sleepnow`, since the lid-close event that would have put the Mac to sleep has passed. Plugging back in while the Mac is awake turns awake on again. `claude remote-control` survives the sleep and reconnects on wake. While the Mac sleeps, the phone app shows sessions started with `claude` in a terminal as disconnected, but may still show those started from the phone as connected.

Turning rc off ends the sessions started from the phone, since they are children of `claude remote-control`. Sessions started with `claude` in a terminal are separate processes and stay on the phone through the global Remote Control setting. `SKILL.md` says this, so an agent in a phone-started session warns and confirms before turning rc off.

## Command line

```
claude-phone-server ui              live dashboard: toggles, limits, sessions, md-viewer (see ui)
claude-phone-server status          status once, for agents
claude-phone-server awake on | off
claude-phone-server rc on | off
claude-phone-server on | off        both parts together
claude-phone-server logs            tail rc.log
claude-phone-server daemon --repo PATH
                                    run by launchd, not by hand
```

With no subcommand it prints help. If the daemon is not running, a command says so and points to `scripts/install.py`, exiting 1. `awake`, `rc`, `on` and `off` print the status after the change.

Status looks like:

```
awake    wanted ON, on (AC, lid closed)
awake    wanted ON, paused (on battery, 62%)
awake    wanted ON, error: sudo -n pmset failed; add the sudoers rule with scripts/install_sudoers.py
awake    wanted OFF, off
rc       wanted ON, running since 09:12, pid 4821, sessions start in ~/code/myrepo
rc       wanted ON, exited, try 2 of 3 in 10 s, see rc.log
rc       wanted ON, failed after 3 tries, see rc.log
rc       wanted OFF, stopped
```

## ui

`claude-phone-server ui` is a full-screen dashboard for the terminal tab left open on this Mac: the two parts, the usage limits, every Claude Code session (so phone-started ones, which have no tab, can be seen), and the md-viewer servers. It runs on the terminal's alternate screen, so quitting leaves the terminal as it was. Stdlib only: ANSI 256 colors and box drawing, nothing wider than one column.

```
╭─ claude-phone-server ─────────────────────────────── 14:32:07 ─╮
│                                                                │
│   (•ᴗ•)  holding the Mac awake, lid closed                     │
│                                                                │
│   ● awake   ON   AC  ██████████ 92%  lid closed                │
│   ● rc      ON   up 3h 12m · pid 4821 · ~/code/myrepo          │
│                                                                │
│   session     ███████░░░░░░  54%  resets 7:10pm                │
│   week        ██░░░░░░░░░░░  17%  resets Dec 8 at 11am         │
│   week Fable  ░░░░░░░░░░░░░   0%  resets Dec 8 at 11am         │
│                                                                │
├─ claude · 3 sessions · 1 busy ─────────────────────────────────┤
│   ◉ api-tests-78             services/api      busy   3h 25m   │
│   ○ myrepo-89  phone         myrepo            idle   4m       │
│   ○ notes-16                 notes             idle   7h 2m    │
│                                                                │
├─ md-viewer · 3 servers · 12s ago ──────────────────────────────┤
│   1  myrepo                       http://127.0.0.1:63774/      │
│   2  notes                        http://127.0.0.1:63806/      │
│   3  ~/Documents/recipes          http://127.0.0.1:63811/      │
│                                                                │
╰─ a awake · r rc · 1-9 open · m refresh · ctrl-c quit ──────────╯
```

- **Drawing.** Redrawn in place every second, on every push from the daemon, and at once on a resize (`SIGWINCH`). The box fills the terminal minus one column, so the right border never wraps, and is at least 40 wide. Extra width goes to text: session names and folders, md-viewer names, and the limit bars (up to 40 cells). Text still too long is cut with `…`.
- **Face.** Awake at a glance: `(•ᴗ•)` while the Mac is held awake, blinking now and then; `(•_•)` paused on battery; `(-ᴗ-) zZ` when awake is off, the z's drifting; `(°□°)` on an error. The words beside it say the same.
- **Parts.** One line each, with a dot: green on, yellow paused or retrying, red error or failed, dim off. rc's dot pulses while it runs. awake shows the power source, a battery bar and the lid; rc its uptime, process ID and folder, or what `status` says.
- **Limits.**
  - Source: `claude -p /usage --no-session-persistence`, run in a thread every 2 min and on `m`, from the state folder so no project's settings load. It is a local command: no model call, no tokens, about 2.5 s. The flag keeps each run from saving a transcript.
  - One row per `Current <what>: N% used · resets <when>` line: the label (`session`, `week`, `week Fable`), a bar (green under 50%, yellow under 80%, red), the percent, and the reset time without the time zone, and without the date when it is today.
  - That is display text, so a Claude Code update could change it; with no matching line the section says `couldn't read /usage`.
  - Rejected: saving `rate_limits` from the status line's input (it ties the status line to this ui, and is fresh only when a session finishes a turn), and asking the endpoint behind `/usage` with the keychain login token (undocumented, and it means handling credentials).
- **Sessions.**
  - Source: `~/.claude/sessions/<pid>.json`, which Claude Code keeps for each running session (`name`, `cwd`, `status`, `startedAt` in ms, `bridgeSessionId`), read every 5 s and on `m`. It is Claude Code's internal state, not a documented interface (checked on 2.1.334). The ui only reads it: a file that doesn't parse, lacks a field, or whose process is gone is skipped, never deleted.
  - From the phone: the session's parent process is rc, whose process ID the daemon reports; one `ps -axo pid,ppid` per read gives the parents. The ui's own `claude -p /usage` is a session while it runs, so sessions whose parent is the ui are left out.
  - One row per session, newest first: a dot (busy green and pulsing, idle dim), the name, linked to `https://claude.ai/code/<bridgeSessionId>` when there is one, `phone` for a phone session, the folder (relative to the repo when inside it), busy or idle, and its age.
  - A phone session's name is Claude Code's automatic one (`myrepo-89`), not the title the phone shows: that title is only in rc's terminal output, and parsing it was rejected as fragile.
- **md-viewer.** The ui runs `md-viewer list --json` in a thread every 30 s and on `m`. md-viewer stays the only code that knows its registry. `md-viewer` is optional and found on `PATH` only; without it the section says `md-viewer not found on PATH`. Each server is a row: its number, its root (relative to the repo when under it, else with `~`), and its URL, which terminals make ⌘-clickable. `1`-`9` opens that server with `open`. Stopping one is the × in md-viewer's sidebar. If the command is missing or fails, the section says so in one line.
- **Not the daemon's business.** Limits, sessions and md-viewer servers have nothing to do with the phone parts, so only the ui reads them; the daemon is not involved.
- **Keys.** `a` and `r` toggle a part; `1`-`9` open an md-viewer server; `m` reads limits, sessions and servers again; only Ctrl-C quits, so a stray key cannot close the tab's dashboard. Arrows and other escape sequences are read whole and ignored.

## Files

In this folder:

- `DESIGN.md`: this file.
- `README.md`: what it is and how to install it, for people. `LICENSE`, `CHANGELOG.md`, and a `Makefile` with `lint` and `publish` go with it.
- `AGENTS.md`: development notes.
- `scripts/claude_phone_server.py`: one PEP 723 script, stdlib only.
- `scripts/install_sudoers.py`: installs the sudoers rule (see sudo below), checked with `visudo` first. Run once by hand.
- `scripts/install.py`: fills the LaunchAgent template and loads it, see launchd below.
- `scripts/uninstall.py`: turns both parts off, stops and unloads the daemon, deletes its LaunchAgent, and deletes the sudoers rule. Keeps the state folder and the command and skill links.
- `scripts/publish.py`: mirrors this folder to the public repo; not published itself.
- `bin/claude-phone-server`: a symlink to it.
- `launchd/com.xiaoverse.claude-phone-server.plist`: the LaunchAgent, as a template.
- `SKILL.md`: lets any session, including one from the phone, check status and turn either part on or off. Links to `DESIGN.md` instead of repeating it.

At run time, in `$XDG_STATE_HOME/claude-phone-server/` (default `~/.local/state/claude-phone-server/`): `state.json`, `daemon.sock`, `daemon.lock`, `daemon.log`, `rc.log`.

## Details

- **launchd.** `launchd/<label>.plist` is a template. `scripts/install.py --repo PATH` fills its placeholders (`{{HOME}}`, `{{REPO}}`, `{{DIR}}` for this folder, `{{UV}}`, and `{{PATH}}`, one that finds `uv` and `claude`, since launchd's is minimal), copies it to `~/Library/LaunchAgents/`, and reloads the job. It copies rather than links, since macOS can refuse a symlinked plist. `ProgramArguments` holds absolute paths to `uv` and the script. In the author's monorepo, its shared install script fills the same placeholders instead, with `{{REPO}}` the monorepo root. `scripts/uninstall.py` removes the LaunchAgent.
- **Starting rc.** `claude remote-control --name <repo folder name> --no-create-session-in-dir`, run from the repo root with stdin on `/dev/null`, output to `rc.log`. The flag stops each start from leaving another empty session in the app. No `--permission-mode`: sessions started from the phone follow `settings.json`, like any other session. `claude` is found on the daemon's `PATH`.
- **Stopping rc.** SIGTERM, then SIGKILL if it is still running after 10 s.
- **One server, at the root.** Sessions started there load each subfolder's `AGENTS.md` and `.claude/skills/` when they touch it, so one server covers the whole repo. A subfolder's `.mcp.json` only loads when Claude starts in that folder.
- **Repo root.** Filled into the plist by the install and passed to the daemon as `--repo`. rc is named after its last path part, so the phone shows the folder's name, and a future daemon running one rc per folder would show each under its own.
- **Logs.** `daemon.log` and `rc.log` each go through Python `logging` with a `RotatingFileHandler`: 10 MB per file, 2 backups, so at most 3 files and 30 MB each. The daemon reads rc's output from a pipe and logs it line by line, since a plain file redirect could not rotate. rc redraws its status in place with terminal escapes; the daemon strips them and drops a line repeating one of the last few it logged. The plist sets no `StandardOutPath`, for the same reason. Run by hand from a terminal, the daemon also logs to stderr.
- **State folder.** Created with mode 0700. The daemon removes a stale `daemon.sock` after taking the lock, before it binds.
- **Naming.** `disablesleep` is macOS's name and appears only in the code that talks to `pmset` and in the sudoers rule. Everything you see says awake.
- **sudo.** `pmset -a disablesleep` needs root. A sudoers rule lets exactly `pmset -a disablesleep 0` and `1` run without a password. Without it, `sudo -n` fails and the daemon points to `scripts/install_sudoers.py` in status instead of asking for a password, which nothing could answer. `pmset sleepnow` needs no root.
- **Reading macOS.** `pmset -g` shows a `SleepDisabled` line only when `disablesleep` is 1; no line means 0. `pmset -g batt` gives the power source and charge. `ioreg -r -k AppleClamshellState` gives the lid.
- **After a reboot.** The daemon starts at login and brings actual back in line with `state.json`.
