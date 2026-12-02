#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Install and start the claude-phone-server daemon as a LaunchAgent.

  scripts/install.py --repo ~/code/myrepo

--repo is the folder the phone app starts new sessions in; the rc server is named after it.

Steps:
  1. Fill the placeholders in launchd/<label>.plist: {{HOME}}, {{REPO}}, {{DIR}} (this package's
     folder), {{UV}} (the absolute path to uv) and {{PATH}} (the folders of uv and claude, then
     the system ones, since launchd's own PATH is minimal).
  2. Copy it, not link it, to ~/Library/LaunchAgents/, since macOS can refuse a symlinked plist.
  3. Load the job (bootout first if it was loaded), which starts the daemon. launchd keeps it up.

Keeping the Mac awake also needs the sudoers rule from install_sudoers.py, once per machine.
uninstall.py undoes both. Safe to re-run; re-run after moving this folder or changing --repo.
"""

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

DIR = Path(__file__).resolve().parent.parent
LAUNCHD_DST = Path.home() / "Library" / "LaunchAgents"
SYSTEM_PATH = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]


def launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["launchctl", *args], check=False, capture_output=True, text=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="folder where the phone app starts sessions")
    args = parser.parse_args()
    repo = Path(args.repo).expanduser().resolve()
    if not repo.is_dir():
        print(f"{repo} is not a folder", file=sys.stderr)
        return 1

    uv = shutil.which("uv")
    if not uv:
        print("uv not found on PATH", file=sys.stderr)
        return 1
    claude = shutil.which("claude")
    if not claude:
        print("warning: claude not found on PATH; rc won't be able to start", file=sys.stderr)
    dirs = [str(Path(uv).parent), *([str(Path(claude).parent)] if claude else []), *SYSTEM_PATH]
    values = {
        "HOME": str(Path.home()),
        "REPO": str(repo),
        "DIR": str(DIR),
        "UV": uv,
        "PATH": ":".join(dict.fromkeys(dirs)),
    }

    (template,) = (DIR / "launchd").glob("*.plist")
    label = template.stem
    text = template.read_text()
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    LAUNCHD_DST.mkdir(parents=True, exist_ok=True)
    dst = LAUNCHD_DST / template.name
    dst.write_text(text)
    print(f"wrote {dst}")

    job = f"gui/{os.getuid()}/{label}"
    if launchctl("print", job).returncode == 0:
        launchctl("bootout", job)
    for _ in range(10):  # bootout finishes asynchronously; bootstrap fails until it has
        r = launchctl("bootstrap", f"gui/{os.getuid()}", str(dst))
        if r.returncode == 0:
            break
        time.sleep(0.5)
    else:
        print(f"failed to load {label}: {r.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"started the daemon; rc sessions start in {repo}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
