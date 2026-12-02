#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Keep this Mac usable from the Claude phone app with the lid closed.

Two parts, each on or off on its own:
  awake   the Mac stays awake with the lid closed while on AC power
  rc      one `claude remote-control` server runs in a folder you choose, named after it

A daemon run by launchd does all the work; every other command is a client that talks to it
over a Unix socket. DESIGN.md next to this script is the spec.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import logging.handlers
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
import tty
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "claude-phone-server"
STATE_FILE = STATE_DIR / "state.json"
SOCK = STATE_DIR / "daemon.sock"
LOCK = STATE_DIR / "daemon.lock"
DAEMON_LOG = STATE_DIR / "daemon.log"
RC_LOG = STATE_DIR / "rc.log"

POLL_SECONDS = 30
RC_TRIES = 3
RC_RETRY_SECONDS = 10
RC_HEALTHY_SECONDS = 60
RC_STOP_SECONDS = 10
LOG_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 2
NOT_RUNNING = "the claude-phone-server daemon is not running; run scripts/install.py to install and start it"
SUDO_HELP = "sudo -n pmset failed; add the sudoers rule with scripts/install_sudoers.py"

log = logging.getLogger("daemon")
rc_out = logging.getLogger("rc")


# ---------------------------------------------------------------- macOS


def run(cmd: list[str], timeout: float = 10) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)


def read_disablesleep() -> bool:
    out = run(["pmset", "-g"]).stdout
    return any(line.split()[:2] == ["SleepDisabled", "1"] for line in out.splitlines())


def write_disablesleep(on: bool) -> str | None:
    """Set disablesleep through the sudoers rule. Returns an error, or None."""
    try:
        r = run(["sudo", "-n", "/usr/bin/pmset", "-a", "disablesleep", "1" if on else "0"])
    except subprocess.TimeoutExpired:
        return "sudo -n pmset timed out"
    if r.returncode != 0:
        log.warning("sudo -n pmset -a disablesleep %d failed: %s", on, r.stderr.strip())
        return SUDO_HELP
    log.info("disablesleep set to %d", on)
    return None


def read_power() -> tuple[str, int | None]:
    """('ac' or 'battery', charge percent or None)."""
    out = run(["pmset", "-g", "batt"]).stdout
    source = "battery" if "'Battery Power'" in out else "ac"
    m = re.search(r"(\d+)%", out)
    return source, int(m.group(1)) if m else None


def read_lid_closed() -> bool:
    out = run(["ioreg", "-r", "-k", "AppleClamshellState", "-d", "4"]).stdout
    return bool(re.search(r'"AppleClamshellState" = Yes', out))


def notify(text: str) -> None:
    script = f'display notification "{text}" with title "claude-phone-server"'
    try:
        run(["osascript", "-e", script])
    except Exception:
        log.exception("notification failed")


def sleep_now() -> None:
    r = run(["pmset", "sleepnow"])
    log.info("pmset sleepnow: %s", (r.stdout + r.stderr).strip())


# ---------------------------------------------------------------- daemon


def load_wanted() -> dict[str, bool]:
    try:
        data = json.loads(STATE_FILE.read_text())
        return {"awake": bool(data.get("awake")), "rc": bool(data.get("rc"))}
    except (FileNotFoundError, ValueError):
        return {"awake": False, "rc": False}


def save_wanted(wanted: dict[str, bool]) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(wanted) + "\n")
    tmp.replace(STATE_FILE)


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Za-z0-9]|\r")


@dataclass
class Awake:
    on: bool = False  # disablesleep as last read or set
    power: str = "ac"
    charge: int | None = None
    lid_closed: bool = False
    error: str | None = None


@dataclass
class Rc:
    proc: asyncio.subprocess.Process | None = None
    since: float | None = None
    tries: int = 0  # restarts since the last healthy run
    failed: bool = False
    retry_at: float | None = None
    error: str | None = None
    retry_task: asyncio.Task | None = None
    stopping: bool = False
    recent: list[str] = field(default_factory=list)


class Daemon:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.rc_name = repo.name
        self.wanted = load_wanted()
        self.awake = Awake()
        self.rc = Rc()
        self.watchers: set[asyncio.StreamWriter] = set()
        self.last_pushed: str | None = None
        self.lock = asyncio.Lock()
        self.done = asyncio.Event()
        self.stopping = False

    # ---- state

    def snapshot(self) -> dict:
        p = self.rc.proc
        return {
            "repo": str(self.repo),
            "wanted": dict(self.wanted),
            "awake": {
                "on": self.awake.on,
                "power": self.awake.power,
                "charge": self.awake.charge,
                "lid_closed": self.awake.lid_closed,
                "error": self.awake.error,
            },
            "rc": {
                "running": p is not None and p.returncode is None,
                "pid": p.pid if p and p.returncode is None else None,
                "since": self.rc.since,
                "tries": self.rc.tries,
                "max_tries": RC_TRIES,
                "failed": self.rc.failed,
                "retry_at": self.rc.retry_at,
                "error": self.rc.error,
            },
        }

    async def push(self) -> None:
        state = self.snapshot()
        line = json.dumps({"ok": True, "state": state})
        if line == self.last_pushed:
            return
        self.last_pushed = line
        for w in list(self.watchers):
            try:
                w.write(line.encode() + b"\n")
                await w.drain()
            except (ConnectionError, OSError):
                self.watchers.discard(w)

    # ---- awake

    def reconcile_awake(self) -> None:
        a = self.awake
        try:
            a.power, a.charge = read_power()
            a.lid_closed = read_lid_closed()
            a.on = read_disablesleep()
        except Exception as e:
            log.exception("reading power state failed")
            a.error = f"reading power state failed: {e}"
            return
        want = self.wanted["awake"] and a.power == "ac"
        a.error = None
        if want == a.on:
            return
        err = write_disablesleep(want)
        if err:
            a.error = err
            return
        a.on = want
        if self.wanted["awake"] and a.power == "battery":
            log.info(
                "on battery: awake paused (lid %s)",
                "closed" if a.lid_closed else "open",
            )
            notify("Awake paused: on battery")
            if a.lid_closed:
                sleep_now()

    # ---- rc

    def rc_running(self) -> bool:
        return self.rc.proc is not None and self.rc.proc.returncode is None

    async def reconcile_rc(self) -> None:
        if self.wanted["rc"]:
            if not self.rc_running() and not self.rc.failed and self.rc.retry_task is None:
                await self.start_rc()
        else:
            self.cancel_retry()
            self.rc.tries = 0
            self.rc.failed = False
            self.rc.error = None
            await self.stop_rc()

    def cancel_retry(self) -> None:
        if self.rc.retry_task:
            self.rc.retry_task.cancel()
            self.rc.retry_task = None
        self.rc.retry_at = None

    async def start_rc(self) -> None:
        claude = shutil.which("claude")
        cmd = [
            claude or "claude",
            "remote-control",
            "--name",
            self.rc_name,
            "--no-create-session-in-dir",
        ]
        log.info("starting rc: %s (cwd %s)", " ".join(cmd), self.repo)
        try:
            if not claude:
                raise FileNotFoundError("claude not found on PATH " + os.environ.get("PATH", ""))
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=self.repo,
                stdin=subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except OSError as e:
            log.error("rc failed to start: %s", e)
            rc_out.info("failed to start: %s", e)
            self.rc.error = str(e)
            self.rc_exited(uptime=0)
            return
        self.rc.proc = proc
        self.rc.since = time.time()
        self.rc.error = None
        self.rc.recent.clear()
        asyncio.create_task(self.read_rc_output(proc))
        asyncio.create_task(self.wait_rc(proc, self.rc.since))

    async def read_rc_output(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout
        recent = self.rc.recent
        while True:
            try:
                raw = await proc.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError):
                continue
            if not raw:
                return
            for part in raw.decode(errors="replace").split("\r"):
                line = ANSI.sub("", part).rstrip()
                if not line.strip() or line in recent:
                    continue
                recent.append(line)
                del recent[:-12]
                rc_out.info("%s", line)

    async def wait_rc(self, proc: asyncio.subprocess.Process, started: float) -> None:
        code = await proc.wait()
        uptime = time.time() - started
        log.info("rc pid %d exited with %s after %.0f s", proc.pid, code, uptime)
        rc_out.info("exited with %s", code)
        if self.rc.proc is not proc:
            return
        self.rc.since = None
        if self.rc.stopping or not self.wanted["rc"]:
            await self.push()
            return
        self.rc.error = f"exited with {code}"
        self.rc_exited(uptime)
        await self.push()

    def rc_exited(self, uptime: float) -> None:
        """An unexpected exit or a failed start: schedule a retry or give up."""
        if uptime >= RC_HEALTHY_SECONDS:
            self.rc.tries = 0
        if self.rc.tries >= RC_TRIES:
            self.rc.failed = True
            self.rc.retry_at = None
            log.error("rc failed after %d tries", RC_TRIES)
            return
        self.rc.tries += 1
        self.rc.retry_at = time.time() + RC_RETRY_SECONDS
        self.rc.retry_task = asyncio.create_task(self.retry_rc())

    async def retry_rc(self) -> None:
        await asyncio.sleep(RC_RETRY_SECONDS)
        async with self.lock:
            self.rc.retry_task = None
            self.rc.retry_at = None
            if self.wanted["rc"] and not self.rc_running():
                log.info("rc try %d of %d", self.rc.tries, RC_TRIES)
                await self.start_rc()
            await self.push()

    async def stop_rc(self) -> None:
        proc = self.rc.proc
        if proc is None or proc.returncode is not None:
            return
        log.info("stopping rc pid %d", proc.pid)
        self.rc.stopping = True
        try:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), RC_STOP_SECONDS)
            except TimeoutError:
                log.warning("rc pid %d ignored SIGTERM; killing it", proc.pid)
                proc.kill()
                await proc.wait()
        except ProcessLookupError:
            pass
        finally:
            self.rc.stopping = False
            self.rc.since = None

    def stop_strays(self) -> None:
        """Stop a `claude remote-control --name <rc_name>` this daemon did not start."""
        r = run(["pgrep", "-f", f"remote-control --name {re.escape(self.rc_name)}( |$)"])
        for pid in (int(p) for p in r.stdout.split()):
            log.warning("stopping stray rc pid %d", pid)
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    # ---- requests

    async def apply(self, change: dict[str, bool]) -> None:
        async with self.lock:
            if change.get("rc") and (self.rc.failed or not self.wanted["rc"]):
                self.cancel_retry()
                self.rc.tries = 0
                self.rc.failed = False
                self.rc.error = None
            self.wanted.update(change)
            save_wanted(self.wanted)
            log.info("wanted: %s", self.wanted)
            if "awake" in change:
                self.reconcile_awake()
            if "rc" in change:
                await self.reconcile_rc()
        await self.push()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        def reply(obj: dict) -> None:
            writer.write(json.dumps(obj).encode() + b"\n")

        try:
            line = await reader.readline()
            try:
                req = json.loads(line)
                op = req["op"]
            except (ValueError, KeyError, TypeError):
                reply({"ok": False, "error": "bad request"})
                return
            if op == "status":
                reply({"ok": True, "state": self.snapshot()})
            elif op == "set":
                change = {k: req[k] for k in ("awake", "rc") if k in req}
                if not change or not all(isinstance(v, bool) for v in change.values()):
                    reply({"ok": False, "error": "set needs awake and/or rc as booleans"})
                    return
                await self.apply(change)
                reply({"ok": True, "state": self.snapshot()})
            elif op == "watch":
                reply({"ok": True, "state": self.snapshot()})
                await writer.drain()
                self.watchers.add(writer)
                await reader.read()  # until the client goes away
                self.watchers.discard(writer)
            else:
                reply({"ok": False, "error": f"unknown op {op!r}"})
        except (ConnectionError, OSError):
            pass
        finally:
            self.watchers.discard(writer)
            try:
                await writer.drain()
                writer.close()
            except (ConnectionError, OSError):
                pass

    # ---- main loop

    async def poll(self) -> None:
        while True:
            await asyncio.sleep(POLL_SECONDS)
            async with self.lock:
                self.reconcile_awake()
            await self.push()

    async def shutdown(self) -> None:
        if self.stopping:
            return
        self.stopping = True
        log.info("stopping")
        async with self.lock:
            self.cancel_retry()
            await self.stop_rc()
            try:
                if read_disablesleep():
                    write_disablesleep(False)
            except Exception:
                log.exception("resetting disablesleep failed")
        self.done.set()

    async def main(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: asyncio.create_task(self.shutdown()))
        log.info("started, pid %d, repo %s, wanted %s", os.getpid(), self.repo, self.wanted)
        self.stop_strays()
        async with self.lock:
            self.reconcile_awake()
            await self.reconcile_rc()
        SOCK.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(self.handle, path=str(SOCK))
        os.chmod(SOCK, 0o600)
        poller = asyncio.create_task(self.poll())
        await self.done.wait()
        poller.cancel()
        server.close()
        SOCK.unlink(missing_ok=True)
        log.info("stopped")


def rotating(path: Path) -> logging.Handler:
    h = logging.handlers.RotatingFileHandler(path, maxBytes=LOG_BYTES, backupCount=LOG_BACKUPS)
    h.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    return h


def cmd_daemon(args: argparse.Namespace) -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(STATE_DIR, 0o700)
    lock = open(LOCK, "w")  # noqa: SIM115 -- held for the daemon's lifetime
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another claude-phone-server daemon is running", file=sys.stderr)
        return 1
    log.setLevel(logging.INFO)
    log.addHandler(rotating(DAEMON_LOG))
    if sys.stderr.isatty():
        log.addHandler(logging.StreamHandler())
    rc_out.setLevel(logging.INFO)
    rc_out.addHandler(rotating(RC_LOG))
    rc_out.propagate = False
    repo = Path(args.repo).expanduser().resolve()
    try:
        asyncio.run(Daemon(repo).main())
    except Exception:
        log.exception("daemon crashed")
        return 1
    return 0


# ---------------------------------------------------------------- clients


def connect() -> socket.socket | None:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(str(SOCK))
    except (FileNotFoundError, ConnectionRefusedError):
        s.close()
        return None
    return s


def request(req: dict, timeout: float = 30) -> dict | None:
    s = connect()
    if s is None:
        return None
    with s:
        s.settimeout(timeout)
        s.sendall(json.dumps(req).encode() + b"\n")
        data = s.makefile().readline()
    return json.loads(data)


def on_off(v: bool) -> str:
    return "ON" if v else "OFF"


def home_short(path: str) -> str:
    home = str(Path.home())
    return "~" + path[len(home) :] if path == home or path.startswith(home + "/") else path


def describe(state: dict) -> list[str]:
    wanted, a, r = state["wanted"], state["awake"], state["rc"]
    if a["error"]:
        awake = f"error: {a['error']}"
    elif wanted["awake"] and a["power"] == "battery":
        awake = f"paused (on battery, {a['charge']}%)" if a["charge"] is not None else "paused (on battery)"
    elif a["on"]:
        awake = f"on (AC, lid {'closed' if a['lid_closed'] else 'open'})"
    else:
        awake = "off"
    if r["running"]:
        since = datetime.fromtimestamp(r["since"]).strftime("%H:%M")
        rc = f"running since {since}, pid {r['pid']}, sessions start in {home_short(state['repo'])}"
    elif r["failed"]:
        rc = f"failed after {r['max_tries']} tries, see rc.log"
        if r["error"]:
            rc += f" (last: {r['error']})"
    elif r["retry_at"]:
        wait = max(0, round(r["retry_at"] - time.time()))
        rc = f"exited, try {r['tries']} of {r['max_tries']} in {wait} s, see rc.log"
    else:
        rc = "stopped"
    return [
        f"awake    wanted {on_off(wanted['awake'])}, {awake}",
        f"rc       wanted {on_off(wanted['rc'])}, {rc}",
    ]


def print_reply(reply: dict | None) -> int:
    if reply is None:
        print(NOT_RUNNING, file=sys.stderr)
        return 1
    if not reply["ok"]:
        print(f"error: {reply['error']}", file=sys.stderr)
        return 1
    print("\n".join(describe(reply["state"])))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    reply = request({"op": "status"})
    if reply is None:
        w = load_wanted()
        print("daemon   not running; run scripts/install.py to start it")
        print(f"awake    wanted {on_off(w['awake'])}")
        print(f"rc       wanted {on_off(w['rc'])}")
        return 1
    return print_reply(reply)


def cmd_set(change: dict[str, bool]) -> int:
    return print_reply(request({"op": "set", **change}))


def cmd_logs(args: argparse.Namespace) -> int:
    os.execvp("tail", ["tail", "-n", "50", "-F", str(RC_LOG)])


# ---------------------------------------------------------------- ui

MDV_SECONDS = 30
USAGE_SECONDS = 120
SESSIONS_SECONDS = 5
SESSIONS_DIR = Path.home() / ".claude" / "sessions"
GREEN, YELLOW, RED, DIM, ACCENT, CYAN, WHITE = 114, 221, 203, 244, 141, 117, 255
CSI_OR_OSC = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x1b]*\x1b\\")


def fg(color: int, text: str, bold: bool = False) -> str:
    return f"\x1b[{'1;' if bold else ''}38;5;{color}m{text}\x1b[0m"


def visible(text: str) -> int:
    return len(CSI_OR_OSC.sub("", text))


def clip(text: str, width: int) -> str:
    """Cut `text` to `width` visible columns, keeping escapes whole."""
    out, n, i = [], 0, 0
    while i < len(text) and n < width:
        m = CSI_OR_OSC.match(text, i)
        if m:
            out.append(m.group())
            i = m.end()
            continue
        out.append(text[i])
        n += 1
        i += 1
    if CSI_OR_OSC.sub("", text[i:]):  # visible text was cut: end on …
        for j in range(len(out) - 1, -1, -1):
            if not CSI_OR_OSC.fullmatch(out[j]):
                out[j] = "…"
                break
    return "".join(out) + "\x1b[0m"


def duration(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h {s % 3600 // 60}m"
    return f"{s // 86400}d {s % 86400 // 3600}h"


def battery_bar(charge: int, cells: int = 10) -> str:
    color = RED if charge < 20 else YELLOW if charge < 50 else GREEN
    full = round(charge / 100 * cells)
    return fg(color, "█" * full) + fg(238, "░" * (cells - full)) + " " + fg(color, f"{charge}%")


def mood(state: dict | None, tick: int) -> tuple[str, str]:
    """The face and the words beside it."""
    if state is None:
        return fg(DIM, "(·_·)"), fg(DIM, "waiting for the daemon...")
    wanted, a = state["wanted"], state["awake"]
    if a["error"]:
        return fg(RED, "(°□°)", True), fg(RED, a["error"])
    if wanted["awake"] and a["power"] == "battery":
        return fg(YELLOW, "(•_•)", True), "on battery, letting the Mac sleep until it is plugged in"
    if a["on"]:
        face = "(-ᴗ-)" if tick % 6 == 0 else "(•ᴗ•)"
        lid = "lid closed" if a["lid_closed"] else "lid open"
        return fg(GREEN, face, True), f"holding the Mac awake, {lid}"
    z = ["z  ", "zZ ", "zZz", " Zz", "  z", "   "][tick % 6]
    return fg(DIM, "(-ᴗ-) ") + fg(CYAN, z), fg(DIM, "the Mac sleeps when the lid closes")


def part_lines(state: dict, tick: int) -> list[str]:
    wanted, a, r = state["wanted"], state["awake"], state["rc"]

    def head(dot_color: int, name: str, want: bool, dot: str = "●") -> str:
        flag = fg(WHITE, "ON ", True) if want else fg(DIM, "OFF")
        return f"{fg(dot_color, dot)} {fg(WHITE, name.ljust(7), True)} {flag}  "

    power = fg(CYAN, "AC ") if a["power"] == "ac" else fg(YELLOW, "BAT")
    if a["charge"] is not None:
        power += " " + battery_bar(a["charge"])
    power += "  " + fg(DIM, "lid closed" if a["lid_closed"] else "lid open")
    if a["error"]:
        awake = head(RED, "awake", wanted["awake"]) + fg(RED, "error, see above")
    elif wanted["awake"] and a["power"] == "battery":
        awake = head(YELLOW, "awake", True) + power
    elif a["on"]:
        awake = head(GREEN, "awake", wanted["awake"]) + power
    else:
        awake = head(DIM, "awake", wanted["awake"], "○") + power

    if r["running"]:
        pulse = GREEN if tick % 2 == 0 else 28
        since = duration(time.time() - r["since"]) if r["since"] else "?"
        detail = f"up {fg(WHITE, since, True)} {fg(DIM, '·')} pid {r['pid']} {fg(DIM, '·')} {home_short(state['repo'])}"
        rc = head(pulse, "rc", wanted["rc"]) + detail
    elif r["failed"]:
        rc = head(RED, "rc", wanted["rc"]) + fg(RED, f"failed after {r['max_tries']} tries, see rc.log")
    elif r["retry_at"]:
        wait = max(0, round(r["retry_at"] - time.time()))
        rc = head(YELLOW, "rc", wanted["rc"]) + fg(YELLOW, f"exited, try {r['tries']} of {r['max_tries']} in {wait}s")
    else:
        rc = head(DIM, "rc", wanted["rc"], "○") + fg(DIM, "stopped")
    return [awake, rc]


class Poller:
    """Runs `fetch` in a thread every `seconds`, or at once on `refresh`; keeps the last result or error."""

    seconds = 30.0

    def __init__(self) -> None:
        self.error: str | None = None
        self.read_at: float | None = None
        self.busy = False
        self.wake = threading.Event()
        threading.Thread(target=self.loop, daemon=True).start()

    def refresh(self) -> None:
        self.wake.set()

    def loop(self) -> None:
        while True:
            self.busy = True
            try:
                self.fetch()
                self.error = None
            except Exception as e:  # noqa: BLE001 - any failure becomes the section's one line
                self.error = str(e) or type(e).__name__
            self.read_at = time.time()
            self.busy = False
            self.wake.wait(self.seconds)
            self.wake.clear()

    def fetch(self) -> None:
        raise NotImplementedError


def run_text(argv: list[str], cwd: Path | None = None, timeout: float = 60) -> str:
    out = subprocess.run(
        argv, check=False, capture_output=True, text=True, timeout=timeout, cwd=cwd, stdin=subprocess.DEVNULL
    )
    if out.returncode != 0:
        raise RuntimeError((out.stderr.strip().splitlines() or [f"exit {out.returncode}"])[-1])
    return out.stdout


class MdViewers(Poller):
    """`md-viewer list --json`."""

    seconds = MDV_SECONDS

    def __init__(self) -> None:
        self.servers: list[dict] = []
        self.missing = False
        super().__init__()

    def fetch(self) -> None:
        exe = shutil.which("md-viewer")
        self.missing = exe is None
        if exe is None:
            self.servers = []
            return
        try:
            self.servers = json.loads(run_text([exe, "list", "--json"]))
        except Exception as e:
            raise RuntimeError(f"md-viewer list failed: {e}") from e


USAGE_LINE = re.compile(r"^Current (?P<what>.+?): (?P<pct>\d+)% used(?: · resets (?P<when>.+?))?\s*$")


def usage_rows(text: str, today: datetime | None = None) -> list[dict]:
    """The `Current <what>: N% used · resets <when>` lines of `/usage`, as label, percent and reset time."""
    today = today or datetime.now()
    rows = []
    for line in text.splitlines():
        m = USAGE_LINE.match(line.strip())
        if not m:
            continue
        label = m["what"].replace(" (all models)", "")
        label = re.sub(r" \((.+)\)$", r" \1", label)
        when = re.sub(r"\s*\([^)]*\)$", "", m["when"] or "")  # the time zone
        when = re.sub(rf"^{today:%b} {today.day} at ", "", when)  # the date, when it is today
        rows.append({"label": label, "pct": int(m["pct"]), "resets": when})
    return rows


class Usage(Poller):
    """`claude -p /usage`: a local command, no model call. Run from the state folder so no project loads."""

    seconds = USAGE_SECONDS

    def __init__(self) -> None:
        self.rows: list[dict] = []
        super().__init__()

    def fetch(self) -> None:
        exe = shutil.which("claude")
        if exe is None:
            raise RuntimeError("claude not found on PATH")
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        rows = usage_rows(run_text([exe, "-p", "/usage", "--no-session-persistence"], cwd=STATE_DIR))
        if not rows:
            raise RuntimeError("couldn't read /usage")
        self.rows = rows


def read_sessions(folder: Path = SESSIONS_DIR, skip_parent: int | None = None) -> list[dict]:
    """Every running Claude Code session from its registry file, newest first, with its parent process ID."""
    try:
        ps = run_text(["ps", "-axo", "pid=,ppid="], timeout=5)
        parents = {int(a): int(b) for a, b in (line.split() for line in ps.splitlines() if line.strip())}
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        parents = {}
    sessions = []
    for f in folder.glob("*.json") if folder.is_dir() else []:
        try:
            d = json.loads(f.read_text())
            pid = int(d["pid"])
            entry = {
                "pid": pid,
                "name": str(d["name"]),
                "cwd": str(d["cwd"]),
                "busy": d.get("status") == "busy",
                "started": float(d["startedAt"]) / 1000,
                "bridge": d.get("bridgeSessionId"),
                "ppid": parents.get(pid),
            }
            os.kill(pid, 0)
        except (OSError, ValueError, KeyError, TypeError):
            continue  # unreadable, missing a field, or its process is gone
        if skip_parent is not None and entry["ppid"] == skip_parent:
            continue
        sessions.append(entry)
    return sorted(sessions, key=lambda s: -s["started"])


def rel_folder(path: str, repo: str | None) -> str:
    if repo and path == repo:
        return Path(repo).name
    if repo and path.startswith(repo + "/"):
        return path[len(repo) + 1 :]
    return home_short(path)


def fit(text: str, width: int) -> str:
    return text.ljust(width) if len(text) <= width else text[: max(0, width - 1)] + "…"


def link(url: str | None, text: str) -> str:
    return f"\x1b]8;;{url}\x1b\\{text}\x1b]8;;\x1b\\" if url else text


def bar(pct: int, cells: int) -> str:
    color = GREEN if pct < 50 else YELLOW if pct < 80 else RED
    full = min(cells, round(pct / 100 * cells))
    return fg(color, "█" * full) + fg(238, "░" * (cells - full))


def usage_lines(usage: Usage, inner: int) -> list[str]:
    if usage.error and not usage.rows:
        return [fg(RED, usage.error)]
    if not usage.rows:
        return [fg(DIM, "reading /usage...")]
    lw = max(len(r["label"]) for r in usage.rows)
    rw = max(len("resets " + r["resets"]) if r["resets"] else 0 for r in usage.rows)
    cells = max(10, min(40, inner - 3 - lw - 2 - 2 - 4 - 2 - rw - 1))
    lines = []
    for r in usage.rows:
        color = GREEN if r["pct"] < 50 else YELLOW if r["pct"] < 80 else RED
        resets = fg(DIM, "resets " + r["resets"]) if r["resets"] else ""
        lines.append(
            f"{fg(WHITE, r['label'].ljust(lw))}  {bar(r['pct'], cells)}  {fg(color, f'{r["pct"]:>3}%')}  {resets}"
        )
    if usage.error:
        lines.append(fg(RED, usage.error))
    return lines


def session_lines(
    sessions: list[dict], rc_pid: int | None, repo: str | None, inner: int, tick: int
) -> tuple[str, list[str]]:
    n, busy = len(sessions), sum(s["busy"] for s in sessions)
    title = f"claude {fg(DIM, '·')} {n} session{'' if n == 1 else 's'} {fg(DIM, '·')} {busy} busy"
    if not sessions:
        return title, [fg(DIM, "none running")]
    phone = {s["pid"] for s in sessions if rc_pid is not None and s["ppid"] == rc_pid}
    names = [s["name"] for s in sessions]
    folders = [rel_folder(s["cwd"], repo) for s in sessions]
    ages = [duration(time.time() - s["started"]) for s in sessions]
    tag_w = 7 if phone else 0  # "  phone"
    age_w = max(len(a) for a in ages)
    room = inner - 3 - 2 - tag_w - 2 - 2 - 4 - 3 - age_w - 1  # dot, gaps, status, age
    nw, fw = max(len(x) for x in names), max(len(x) for x in folders)
    if nw + fw > room:
        nw = min(nw, max(room // 2, room - fw))
        fw = max(4, room - nw)
    rows = []
    for s, name, folder, age in zip(sessions, names, folders, ages, strict=True):
        if s["busy"]:
            dot, status = fg(GREEN if tick % 2 == 0 else 28, "◉"), fg(GREEN, "busy")
        else:
            dot, status = fg(DIM, "○"), fg(DIM, "idle")
        url = f"https://claude.ai/code/{s['bridge']}" if s["bridge"] else None
        tag = fg(CYAN, "  phone") if s["pid"] in phone else " " * tag_w
        rows.append(
            f"{dot} {link(url, fg(WHITE, fit(name, nw)))}{tag}  {fg(DIM, fit(folder, fw))}  {status}   {fg(DIM, age)}"
        )
    return title, rows


def mdv_name(server: dict, repo: str | None) -> str:
    return rel_folder(server["root"], repo)


def mdv_lines(mdv: MdViewers, repo: str | None, inner: int) -> tuple[str, list[str]]:
    """The divider title and the rows."""
    ago = "reading..." if mdv.busy or not mdv.read_at else f"{round(time.time() - mdv.read_at)}s ago"
    n = len(mdv.servers)
    title = f"md-viewer {fg(DIM, '·')} {n} server{'' if n == 1 else 's'} {fg(DIM, '· ' + ago)}"
    if mdv.error:
        return title, [fg(RED, mdv.error)]
    if mdv.missing:
        return "md-viewer", [fg(DIM, "md-viewer not found on PATH")]
    if not mdv.servers:
        return title, [fg(DIM, "none running")]
    names = [mdv_name(s, repo) for s in mdv.servers]
    longest_url = max(len(s["url"]) for s in mdv.servers)
    width = max(8, min(inner - 3 - 3 - 2 - longest_url - 1, max(len(x) for x in names)))
    rows = []
    for i, (s, name) in enumerate(zip(mdv.servers, names, strict=True), start=1):
        key = fg(ACCENT, str(i), True) if i <= 9 else " "
        rows.append(f"{key}  {fg(WHITE, fit(name, width))}  {link(s['url'], fg(CYAN, s['url']))}")
    return title, rows


def frame(
    state: dict | None, usage: Usage, sessions: list[dict], mdv: MdViewers, tick: int, note: str, cols: int
) -> str:
    w = max(40, cols - 1)  # outer width; one column spare so the border never wraps
    inner = w - 2
    repo = state["repo"] if state else None

    def b(s: str) -> str:
        return fg(ACCENT, s)

    def rule(left: str, title: str, right: str, end: str = "") -> str:
        head = b(left + "─ ") + title + " "
        tail = (" " + end + b(" ─") if end else "") + b(right)
        return clip(head + b("─" * max(0, w - visible(head) - visible(tail))) + tail, w)

    def row(text: str = "", pad: int = 3) -> str:
        body = clip(" " * pad + text, inner)
        return b("│") + body + " " * max(0, inner - visible(body)) + b("│")

    clock = fg(DIM, datetime.now().strftime("%H:%M:%S"))
    lines = [rule("╭", fg(WHITE, "claude-phone-server", True), "╮", clock), row()]
    face, words = mood(state, tick)
    lines += [row(f"{face}  {words}"), row()]
    if state:
        lines += [row(x) for x in part_lines(state, tick)]
        lines.append(row())
    lines += [row(x) for x in usage_lines(usage, inner)]
    lines.append(row())
    title, rows = session_lines(sessions, state["rc"]["pid"] if state else None, repo, inner, tick)
    lines += [rule("├", title, "┤"), *(row(x) for x in rows), row()]
    title, rows = mdv_lines(mdv, repo, inner)
    lines += [rule("├", title, "┤"), *(row(x) for x in rows), row()]
    if note:
        lines.append(row(fg(YELLOW, note)))
    keys = [("a", "awake"), ("r", "rc"), ("1-9", "open"), ("m", "refresh"), ("ctrl-c", "quit")]
    footer = f" {fg(DIM, '·')} ".join(f"{fg(ACCENT, k, True)} {fg(DIM, v)}" for k, v in keys)
    lines.append(rule("╰", footer, "╯"))
    return "\x1b[H" + "".join(line + "\x1b[K\r\n" for line in lines) + "\x1b[J"


def cmd_ui(args: argparse.Namespace) -> int:
    s = connect()
    if s is None:
        print(NOT_RUNNING, file=sys.stderr)
        return 1
    s.sendall(b'{"op": "watch"}\n')
    buf = b""
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    state: dict | None = None
    usage, mdv = Usage(), MdViewers()
    sessions: list[dict] = []
    sessions_at = 0.0
    note, note_until, tick = "", 0.0, 0
    # A resize writes a byte to this pipe, which wakes the select below at once.
    resized_r, resized_w = os.pipe()
    os.set_blocking(resized_w, False)
    signal.signal(signal.SIGWINCH, lambda *_: os.write(resized_w, b"x"))

    def say(text: str) -> None:
        nonlocal note, note_until
        note, note_until = text, time.time() + 4

    def draw() -> None:
        nonlocal sessions, sessions_at
        if time.monotonic() - sessions_at >= SESSIONS_SECONDS:
            sessions, sessions_at = read_sessions(skip_parent=os.getpid()), time.monotonic()
        cols = shutil.get_terminal_size((80, 24)).columns
        sys.stdout.write(frame(state, usage, sessions, mdv, tick, note if time.time() < note_until else "", cols))
        sys.stdout.flush()

    try:
        tty.setcbreak(fd)
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J")
        draw()
        next_tick = time.monotonic() + 1
        while True:
            ready, _, _ = select.select([s, fd, resized_r], [], [], max(0, next_tick - time.monotonic()))
            if resized_r in ready:
                os.read(resized_r, 1024)
                sys.stdout.write("\x1b[2J")
            if s in ready:
                chunk = s.recv(65536)
                if not chunk:
                    state = None
                    say("daemon went away")
                    draw()
                    return 1
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    reply = json.loads(line)
                    if reply.get("ok"):
                        state = reply["state"]
            if fd in ready:
                key = os.read(fd, 1).decode(errors="ignore").lower()
                if key == "\x1b":
                    # An arrow or other special key: drop the rest of its escape
                    # sequence, so "\x1b[A" does not read as "a" and toggle awake.
                    while select.select([fd], [], [], 0.02)[0]:
                        os.read(fd, 64)
                    key = ""
                if state and key in ("a", "r"):
                    part = "awake" if key == "a" else "rc"
                    say(f"turning {part} {'off' if state['wanted'][part] else 'on'}...")
                    draw()
                    reply = request({"op": "set", part: not state["wanted"][part]})
                    if reply and not reply["ok"]:
                        say(f"error: {reply['error']}")
                    else:
                        note_until = 0
                elif key == "m":
                    usage.refresh()
                    mdv.refresh()
                    sessions_at = 0.0
                elif key.isdigit() and key != "0":
                    i = int(key) - 1
                    if i < len(mdv.servers):
                        subprocess.run(["open", mdv.servers[i]["url"]], check=False)
                        say(f"opened {mdv_name(mdv.servers[i], state['repo'] if state else None)}")
            if time.monotonic() >= next_tick:
                tick += 1
                next_tick = time.monotonic() + 1
            draw()
    except KeyboardInterrupt:
        return 0
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        s.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="claude-phone-server",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("ui", help="live dashboard: toggles, md-viewer servers")
    sub.add_parser("status", help="status once, for agents")
    for part in ("awake", "rc"):
        p = sub.add_parser(part, help=f"turn {part} on or off")
        p.add_argument("value", choices=["on", "off"])
    sub.add_parser("on", help="both parts on")
    sub.add_parser("off", help="both parts off")
    sub.add_parser("logs", help="tail rc.log")
    p = sub.add_parser("daemon", help="run by launchd, not by hand")
    p.add_argument("--repo", required=True, help="folder where rc starts sessions; rc is named after it")
    args = parser.parse_args()

    match args.cmd:
        case None:
            parser.print_help()
            return 0
        case "awake" | "rc":
            return cmd_set({args.cmd: args.value == "on"})
        case "on" | "off":
            v = args.cmd == "on"
            return cmd_set({"awake": v, "rc": v})
        case "ui":
            return cmd_ui(args)
        case "status":
            return cmd_status(args)
        case "logs":
            return cmd_logs(args)
        case "daemon":
            return cmd_daemon(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
