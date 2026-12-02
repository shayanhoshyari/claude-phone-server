#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Let claude-phone-server keep the Mac awake without asking for a password.

Keeping the Mac awake with the lid closed takes `pmset -a disablesleep 1`, which only root can
run. The daemon can't type a password, so this installs one sudo rule:

  <you> ALL=(root) NOPASSWD: /usr/bin/pmset -a disablesleep 0, /usr/bin/pmset -a disablesleep 1

It means your user may run exactly those two commands as root with no password. Every other
`sudo` still asks for one.

sudo only reads rules from /etc/sudoers and from the files in /etc/sudoers.d/, so the line goes
in its own file there, /etc/sudoers.d/claude-phone-server. A file of its own leaves
/etc/sudoers untouched (macOS updates can replace it), and uninstall.py removes it.

Steps:
  1. Write the line to a temp file.
  2. Check it with `visudo -cf`. A broken file in /etc/sudoers.d/ can stop sudo from working
     at all, so nothing is copied unless the check passes.
  3. Copy it into /etc/sudoers.d/ with `install`, owned by root:wheel, mode 440 (read-only).
     sudo ignores a rule file anyone else could write. This is the one step that needs your
     password, since the folder belongs to root.
  4. Forget the cached password and check that `sudo -n pmset ...` now runs without one.

Run once per machine; safe to re-run.
"""

import getpass
import subprocess
import sys
import tempfile

RULE_FILE = "/etc/sudoers.d/claude-phone-server"
PMSET = "/usr/bin/pmset"


def main() -> int:
    rule = f"{getpass.getuser()} ALL=(root) NOPASSWD: {PMSET} -a disablesleep 0, {PMSET} -a disablesleep 1\n"
    with tempfile.NamedTemporaryFile("w", suffix=".sudoers") as tmp:
        tmp.write(rule)
        tmp.flush()
        subprocess.run(["visudo", "-cf", tmp.name], check=True)
        subprocess.run(["sudo", "install", "-m", "440", "-o", "root", "-g", "wheel", tmp.name, RULE_FILE], check=True)
    print(f"installed {RULE_FILE}")

    subprocess.run(["sudo", "-k"], check=True)
    if subprocess.run(["sudo", "-n", PMSET, "-a", "disablesleep", "0"], check=False).returncode != 0:
        print("rule did not take effect", file=sys.stderr)
        return 1
    print("rule works: sudo -n pmset runs without a password")
    return 0


if __name__ == "__main__":
    sys.exit(main())
