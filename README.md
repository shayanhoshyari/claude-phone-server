# claude-phone-server

Use your Mac from the Claude phone app with the lid closed, packaged as a [Claude Code](https://claude.com/claude-code) skill. A small daemon does two things, each turned on or off on its own:

- **awake**: keeps the Mac awake with the lid closed while it is on AC power (`pmset -a disablesleep 1`), and lets it sleep again on battery.
- **rc**: keeps one `claude remote-control` server running in a folder you choose, so the phone app can start new sessions there, not just continue ones started at the laptop.

`claude-phone-server ui` is a dashboard for a terminal tab left open on the Mac: both parts with one-key toggles, your usage limits, every running Claude Code session (phone-started ones marked), and any [md-viewer](https://github.com/shayanhoshyari/md-viewer) servers:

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

> [!NOTE]
> This is a personal project, shaped around the author's own use: one Mac, one folder, and the author's Claude Code setup. The dashboard reads `claude -p /usage` output and `~/.claude/sessions/`, which are Claude Code internals and may change with an update. Keeping an Apple Silicon Mac awake with the lid closed through `pmset` is only tested on the author's Mac.

## Alternatives

If you only want the Mac to stay awake with the lid closed, these do that and are more general:

- [agentawake](https://github.com/meshulga/agentawake): a CLI that keeps the Mac awake only while a Claude Code or Codex turn is running, through hooks.
- [Adrafinil](https://github.com/kageroumado/adrafinil): a menu bar app that keeps the Mac awake while agents work, through hooks or an MCP toggle.
- [Lidless](https://github.com/nghialuong/Lidless): a menu bar toggle with a timer and battery and temperature guards.
- [nosleep](https://github.com/tmad4000/nosleep): a bash CLI around `pmset`, with an optional timer.
- Plain `sudo pmset -a disablesleep 1`, and `0` to undo it.

What this adds is the `claude remote-control` server, kept running and restarted by a launchd daemon, pausing on battery, and the dashboard.

## Install

Needs macOS, [uv](https://docs.astral.sh/uv/getting-started/installation/), and Claude Code logged in with a claude.ai account, which Remote Control needs. To also see sessions started at the laptop on your phone, turn on Remote Control for every session in `/config`.

```bash
git clone https://github.com/shayanhoshyari/claude-phone-server ~/.claude/skills/claude-phone-server
cd ~/.claude/skills/claude-phone-server
scripts/install_sudoers.py                # once: lets the daemon run `pmset -a disablesleep 0|1` without a password
scripts/install.py --repo ~/code/myrepo   # installs and starts the daemon; phone sessions start in ~/code/myrepo
ln -s "$PWD/bin/claude-phone-server" ~/.local/bin/   # optional: the command on your PATH
```

Run `claude` in that folder once first and accept the workspace trust prompt; until then `claude remote-control` refuses to start there. The phone app then lists the server under the folder's name (`myrepo`). Re-run `install.py` to change the folder.

## Use

```bash
claude-phone-server on | off              # both parts
claude-phone-server awake on | off
claude-phone-server rc on | off
claude-phone-server status
claude-phone-server ui                    # the dashboard
```

Or ask Claude ("keep the Mac awake", "is the phone server up?"); the skill knows these commands. Turning rc off ends the sessions started from the phone.

## Uninstall

```bash
~/.claude/skills/claude-phone-server/scripts/uninstall.py
```

It turns both parts off, removes the daemon's LaunchAgent and the sudoers rule. Then delete the folder and the `~/.local/bin` link.

## More

- [SKILL.md](SKILL.md): what Claude does with it.
- [DESIGN.md](DESIGN.md): the full spec: daemon, socket, dashboard, sudo.
- [CHANGELOG.md](CHANGELOG.md): releases.
