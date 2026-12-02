---
name: claude-phone-server
description: Check or change whether this Mac can be used from the Claude phone app with the lid closed - the Mac kept awake on AC power ("awake") and a `claude remote-control` server in a chosen folder that lets the phone start new sessions ("rc"). Use this when asked whether the phone server is up, to turn either part on or off ("let the Mac sleep again", "start the phone server"), or why the phone shows the Mac as offline.
---

# Phone server

A daemon kept up by launchd does the work; `${CLAUDE_SKILL_DIR}/bin/claude-phone-server` talks to it. [DESIGN.md](DESIGN.md) is the spec.

```bash
${CLAUDE_SKILL_DIR}/bin/claude-phone-server status          # both parts, wanted and actual
${CLAUDE_SKILL_DIR}/bin/claude-phone-server awake on|off
${CLAUDE_SKILL_DIR}/bin/claude-phone-server rc on|off
${CLAUDE_SKILL_DIR}/bin/claude-phone-server on|off          # both together
```

- Each command prints the status after the change. Report the two status lines back as they are.
- **Before turning rc off** (`rc off` or `off`), check whether this session was started from the phone. This prints `phone` if one of its ancestors is the rc server:

  ```bash
  p=$PPID; while [ "$p" -gt 1 ]; do ps -o command= -p "$p" | grep -q "claude remote-control --name" && echo phone; p=$(ps -o ppid= -p "$p" | tr -d ' '); done
  ```

  If so, turning rc off ends this session along with every other phone-started one: warn and confirm first. Sessions started with `claude` in a terminal stay on the phone either way.
- `awake` is paused on battery by design, not an error; it comes back when the Mac is plugged in.
- `error: sudo -n pmset failed` means the sudoers rule is missing: ask the user to run `${CLAUDE_SKILL_DIR}/scripts/install_sudoers.py` themselves, since it asks for their password. Do not run `sudo` yourself.
- `failed after 3 tries`: read the end of `~/.local/state/claude-phone-server/rc.log` for the reason, then `rc on` to try again.
- `daemon not running`: `${CLAUDE_SKILL_DIR}/scripts/install.py --repo <folder>` installs and starts it, with `<folder>` the one rc should start sessions in; ask the user which if `status` doesn't show it. `~/.local/state/claude-phone-server/daemon.log` has its log.
