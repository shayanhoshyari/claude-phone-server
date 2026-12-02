#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Remove claude-phone-server from this Mac: the daemon and the sudo rule.

  1. `claude-phone-server off`, if the daemon is running: stops `claude remote-control`, which
     ends any session started from the phone, and lets the Mac sleep again.
  2. Stop the daemon and unload it from launchd (`launchctl bootout`).
  3. Delete its LaunchAgent, ~/Library/LaunchAgents/com.xiaoverse.claude-phone-server.plist,
     so it doesn't start at the next login.
  4. Let the Mac sleep (`pmset -a disablesleep 0`, in case step 1 couldn't) and delete the sudo
     rule /etc/sudoers.d/claude-phone-server that install_sudoers.py added. Asks for your
     password.

Left in place: the `claude-phone-server` command and the skill links, this folder, and
~/.local/state/claude-phone-server/ with its logs and state.json.
install.py (or agents/install in xiaoverse) installs the LaunchAgent again, so re-running it
brings the daemon back. Safe to re-run.
"""

import os
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
LABEL = "com.xiaoverse.claude-phone-server"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
RULE_FILE = Path("/etc/sudoers.d/claude-phone-server")


def main() -> None:
    subprocess.run([HERE / "claude_phone_server.py", "off"], check=False, capture_output=True)

    job = f"gui/{os.getuid()}/{LABEL}"
    if subprocess.run(["launchctl", "print", job], check=False, capture_output=True).returncode == 0:
        subprocess.run(["launchctl", "bootout", job], check=True)
        print("stopped the daemon")

    if PLIST.exists():
        PLIST.unlink()
        print(f"removed {PLIST}")

    if RULE_FILE.exists():
        subprocess.run(["sudo", "/usr/bin/pmset", "-a", "disablesleep", "0"], check=True)
        subprocess.run(["sudo", "rm", str(RULE_FILE)], check=True)
        print(f"removed {RULE_FILE}")


if __name__ == "__main__":
    main()
