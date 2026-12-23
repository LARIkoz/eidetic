#!/usr/bin/env python3
"""One maintenance runner per machine.

Hooks only touch `.maintenance-wanted`. This runner, started every few minutes
by a LaunchAgent (or by a hook when no scheduler has run lately), turns any
number of marks into one run: text index, drift check, vault export.

Files in the memory-system root:
  .maintenance-wanted      mark; its mtime is "work was last asked for"
  .maintenance-off         off switch; nothing runs while it exists
  .maintenance-heartbeat   mtime of the last scheduler start
  .maintenance-state.json  per step: last success, failures in a row, next try
  .maintenance.lock        held for a whole run

Settings (process environment, then `env` in settings.json, then local.env):
  EIDETIC_VAULT_DIR             export the vault there; unset = no export
  EIDETIC_VAULT_INTERVAL        seconds between exports (3600)
  EIDETIC_MAX_PRESSURE_LEVEL    macOS memory pressure level allowed (1)
  EIDETIC_MIN_FREE_PCT          free memory percent needed (20)
  EIDETIC_MAX_LOAD_PER_CORE     load average per core allowed, 0 = ignore (4)
"""

import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import plistlib
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

BIN = Path(__file__).resolve().parent
LABEL = "com.eidetic.maintenance"
BACKOFF = (300, 900, 3600, 21600)
LONGEST_STEP = 900
ACCESS_LIMIT = 5
NO_ACCESS = 77                # EX_NOPERM: only a person can change it, so wait longest
INTERVAL = 300
INDEX_MAX_AGE = 6 * 3600     # catch edits made without any hook
DRIFT_INTERVAL = 6 * 3600    # drift_check.py keeps its own 24 h throttle
STALE_WARNING = 2 * 3600
HELD_LOCK = []               # descriptors a step inherits, see command_run


def memory_root():
    configured = os.environ.get("EIDETIC_MEMORY_SYSTEM")
    if configured:
        return Path(configured).expanduser()
    if (BIN.parent / ".installed.json").exists():
        return BIN.parent
    return Path("~/.claude/memory-system").expanduser()


def load_settings(root):
    """A scheduler does not inherit the hook environment, so rebuild it with the
    same precedence. An index run without these switches would silently not
    queue semantic work."""
    from assemble_context import load_local_env
    os.environ["EIDETIC_MEMORY_SYSTEM"] = str(root)
    try:
        with open(os.path.expanduser("~/.claude/settings.json"), encoding="utf-8") as f:
            configured = json.load(f).get("env", {})
    except (OSError, ValueError, AttributeError):
        configured = {}
    if isinstance(configured, dict):
        for key, setting in configured.items():
            if re.fullmatch(r"EIDETIC_[A-Z0-9_]+", key) and isinstance(setting, (str, int, float)):
                os.environ.setdefault(key, str(setting))
    load_local_env(str(root))


def number(name, default):
    try:
        setting = float(os.environ.get(name, default))
    except ValueError:
        return float(default)
    return setting if math.isfinite(setting) and setting >= 0 else float(default)


def mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


# --- state -------------------------------------------------------------------

def load_state(root):
    try:
        state = json.loads((root / ".maintenance-state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(state, dict):
        return {}
    return {k: v for k, v in state.items() if isinstance(v, dict)}


def save_state(root, state):
    fd, temporary = tempfile.mkstemp(prefix=".maintenance-state.", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=1)
        os.replace(temporary, root / ".maintenance-state.json")
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def stored(record, key):
    v = record.get(key)
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    return v if ok else 0


def may_try(record, now):
    """A next_try further away than the longest wait means the clock was set back."""
    return not now < stored(record, "next_try") <= now + BACKOFF[-1] + LONGEST_STEP


def older_than(record, key, seconds, now):
    age = now - stored(record, key)
    return age >= seconds or age < 0


# --- machine -----------------------------------------------------------------

def _sysctl(name):
    return int(subprocess.run(["/usr/sbin/sysctl", "-n", name], capture_output=True,
                              text=True, timeout=10, check=True).stdout)


def pressure():
    """(pressure level, free percent, load per core)."""
    load = os.getloadavg()[0] / (os.cpu_count() or 1)
    if sys.platform == "darwin":
        return (_sysctl("kern.memorystatus_vm_pressure_level"),
                _sysctl("kern.memorystatus_level"), load)
    fields = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
    free = 100 * int(fields["MemAvailable"].split()[0]) / int(fields["MemTotal"].split()[0])
    return 1, free, load


def busy_reason():
    """Why optional work must wait now; empty when it may run."""
    try:
        level, free, load = pressure()
    except Exception as exc:
        return "memory state unreadable ({})".format(type(exc).__name__)
    if level > number("EIDETIC_MAX_PRESSURE_LEVEL", 1):
        return "memory pressure level {}".format(level)
    if free < number("EIDETIC_MIN_FREE_PCT", 20):
        return "{:.0f}% memory free".format(free)
    limit = number("EIDETIC_MAX_LOAD_PER_CORE", 4)
    if limit and load > limit:
        return "load {:.1f} per core".format(load)
    return ""


def _stop_group(process):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            continue


def run_command(command, timeout, environment=None):
    """(return code, last output line). A run that is cut short takes its whole
    process group with it. The alarm survives exec and ends the step even if
    this runner was killed and can no longer enforce the limit."""
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output,
                                   stderr=subprocess.STDOUT, start_new_session=True,
                                   pass_fds=tuple(HELD_LOCK),
                                   preexec_fn=lambda: signal.alarm(int(timeout) + 30),
                                   env=dict(os.environ, **(environment or {})))
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _stop_group(process)
            return 124, "timed out after {:g} s".format(timeout)
        except BaseException:
            _stop_group(process)
            raise
        output.seek(max(0, output.seek(0, os.SEEK_END) - 4096))
        lines = output.read().decode("utf-8", "replace").strip().splitlines()
        return code, lines[-1].strip()[:160] if lines else ""


# --- steps -------------------------------------------------------------------

def index_due(root, record, now):
    asked = mtime(root / ".maintenance-wanted")
    # `covers` is the START of the last good run: a mark set while the indexer
    # was reading may belong to a file it had already passed.
    return ((asked is not None and asked >= stored(record, "covers"))
            or older_than(record, "covers", INDEX_MAX_AGE, now))


def run_index(root):
    # Not through index.sh: the alarm ends one process, so a step must be one.
    return run_command([sys.executable, str(BIN / "index_impl.py"), "--lexical-only",
                        str(root / "db" / "index.db")], 300,
                       {"EIDETIC_INDEX_LOCK_TIMEOUT": "30", "EIDETIC_RESOURCE_WAIT_SECONDS": "30"})


def run_drift(root):
    return run_command([sys.executable, str(BIN / "drift_check.py"),
                        str(root / "db" / "index.db")], 300)


def vault_target():
    target = os.environ.get("EIDETIC_VAULT_DIR", "").strip()
    return os.path.expanduser(target) if target else ""


def vault_signature():
    """Changes when a source note is added, removed or edited; reads no file."""
    from export_vault import discover
    digest = hashlib.sha256()
    for path, _ in sorted(discover()):
        try:
            info = os.stat(path)
        except OSError:
            continue
        digest.update("{}\0{}\0{}\n".format(path, info.st_size, info.st_mtime_ns).encode(
            "utf-8", "surrogateescape"))
    return digest.hexdigest()


def vault_reachable(target):
    """Whether this process may write the vault. macOS can refuse a folder, or
    block the opening process behind a permission window, depending on which
    application started it; the short limit takes both off the screen."""
    probe = ("import os, sys; os.makedirs(sys.argv[1], exist_ok=True); os.listdir(sys.argv[1]);"
             "open(os.path.join(sys.argv[1], '.export.lock'), 'a').close()")
    return run_command([sys.executable, "-c", probe, target], ACCESS_LIMIT)[0] == 0


def run_vault(target):
    if not vault_reachable(target):
        return NO_ACCESS, "no access to the vault folder"
    return run_command([sys.executable, str(BIN / "export_vault.py"), target, "--delta",
                        "--no-polish", "--no-synthesize"], LONGEST_STEP)


def attempt(root, state, name, action, on_success=None):
    """Book the try as failed first, so a killed run also waits before the next."""
    record = state.setdefault(name, {})
    started = time.time()
    failures = int(stored(record, "failures")) + 1
    wait = BACKOFF[min(failures, len(BACKOFF)) - 1]
    record.update(failures=failures, last_try=started, error="interrupted",
                  next_try=started + LONGEST_STEP + wait)
    record.pop("waiting", None)
    save_state(root, state)
    try:
        code, line = action()
    except Exception as exc:
        code, line = 1, "{}: {}".format(type(exc).__name__, exc)[:160]
    if code == 0:
        record.update(failures=0, next_try=0, error="", covers=started, last_ok=time.time())
        record.update(on_success or {})
    else:
        if code == NO_ACCESS:
            wait = BACKOFF[-1]
        record.update(error="exit {}: {}".format(code, line), next_try=time.time() + wait)
    save_state(root, state)
    return code == 0


def calm(root, state, name):
    reason = busy_reason()
    record = state.setdefault(name, {})
    if reason != record.get("waiting", ""):
        record["waiting"] = reason
        save_state(root, state)
    return not reason


def run_all(root):
    state = load_state(root)

    def ready(name):
        return (not (root / ".maintenance-off").exists()
                and may_try(state.get(name, {}), time.time()))

    # Reading changed notes takes seconds and no model, so it runs under
    # pressure too. Everything below waits for a calm moment.
    if ready("index") and index_due(root, state.get("index", {}), time.time()):
        attempt(root, state, "index", lambda: run_index(root))

    if (ready("drift") and (root / "db" / "index.db").exists()
            and older_than(state.get("drift", {}), "last_ok", DRIFT_INTERVAL, time.time())
            and calm(root, state, "drift")):
        attempt(root, state, "drift", lambda: run_drift(root))

    target = vault_target()
    vault = state.get("vault", {})
    if (target and ready("vault") and older_than(
            vault, "last_ok", number("EIDETIC_VAULT_INTERVAL", 3600), time.time())):
        signature = vault_signature()
        changed = (signature != vault.get("signature")
                   or not os.path.exists(os.path.join(target, "HOME.md")))
        if changed and calm(root, state, "vault"):
            attempt(root, state, "vault", lambda: run_vault(target), {"signature": signature})


def command_run(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / ".maintenance-heartbeat").touch()
    if (root / ".maintenance-off").exists():
        return 0
    with open(root / ".maintenance.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        # A step holds the lock too: if this process is killed, no second run
        # starts beside the step that is still finishing.
        HELD_LOCK[:] = [lock.fileno()]
        # SystemExit lets run_command stop its child before this process ends.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        load_settings(root)
        try:
            os.nice(max(0, 10 - os.nice(0)))
        except OSError:
            pass
        try:
            run_all(root)
        finally:
            HELD_LOCK.clear()
    return 0


# --- status ------------------------------------------------------------------

def age_text(seconds):
    if seconds < 3600:
        return "{} min".format(max(0, int(seconds // 60)))
    if seconds < 2 * 86400:
        return "{:.1f} h".format(seconds / 3600)
    return "{} days".format(int(seconds // 86400))


def vector_gap(root):
    """(chunks, chunks without a vector), or None when there is nothing to compare."""
    ids = []
    for name, query in (("index.db", "SELECT id FROM memory_chunks"),
                        ("vectors.db", "SELECT chunk_id FROM vectors")):
        path = root / "db" / name
        if not path.exists():
            return None
        try:
            conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
            try:
                ids.append({row[0] for row in conn.execute(query)})
            finally:
                conn.close()
        except sqlite3.Error:
            return None
    return len(ids[0]), len(ids[0] - ids[1])


def status(root, now=None):
    """(one line, something needs attention)."""
    now = time.time() if now is None else now
    state = load_state(root)
    asked = mtime(root / ".maintenance-wanted")
    covers = stored(state.get("index", {}), "covers")
    parts, warn = [], False
    if (root / ".maintenance-off").exists():
        parts.append("maintenance is OFF (bin/maintenance.sh on)")
        warn = True
    if covers:
        text = "text index {} old".format(age_text(now - covers))
        behind = asked is not None and asked >= covers and now - covers > STALE_WARNING
    else:
        text = "text index: no run yet"
        behind = asked is not None and now - asked > STALE_WARNING
    if behind:
        text += ", new notes are waiting"
        warn = True
    parts.append(text)
    gap = vector_gap(root)
    if gap:
        parts.append("{} of {} chunks without vector".format(gap[1], gap[0]))
        warn = warn or gap[1] > gap[0] * 0.1
    vault = state.get("vault", {})
    if stored(vault, "last_ok"):
        parts.append("vault {} old".format(age_text(now - stored(vault, "last_ok"))))
    for name, record in sorted(state.items()):
        failures = int(stored(record, "failures"))
        if failures:
            parts.append("{} failed {}x ({}), next try in {}".format(
                name, failures, record.get("error", ""),
                age_text(max(0, stored(record, "next_try") - now))))
            warn = warn or failures >= 3
        elif record.get("waiting"):
            parts.append("{} waits: {}".format(name, record["waiting"]))
    return "Eidetic: " + "; ".join(parts), warn


# --- scheduler ---------------------------------------------------------------

def agent_path():
    return Path("~/Library/LaunchAgents").expanduser() / (LABEL + ".plist")


def real_home():
    """An install into another HOME (tests, trials) must not touch the user's launchd."""
    import pwd
    return (os.path.realpath(os.path.expanduser("~"))
            == os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))


def agent_definition(root):
    return {"Label": LABEL,
            "ProgramArguments": ["/bin/bash", str(BIN / "maintenance.sh"), "run"],
            "EnvironmentVariables": {"EIDETIC_MEMORY_SYSTEM": str(root)},
            "StartInterval": INTERVAL, "RunAtLoad": True, "Nice": 10,
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": str(root / "maintenance-last.err")}


def launchctl(*arguments):
    return subprocess.run(["/bin/launchctl", *arguments], capture_output=True,
                          text=True, timeout=30)


def command_agent(root, install):
    if sys.platform != "darwin" or not real_home():
        print("no LaunchAgent here; hooks start the runner when it is due")
        return 0
    domain, path = "gui/{}".format(os.getuid()), agent_path()
    content = plistlib.dumps(agent_definition(root))
    if (install and path.exists() and path.read_bytes() == content
            and launchctl("print", domain + "/" + LABEL).returncode == 0):
        print("LaunchAgent already loaded")
        return 0
    launchctl("bootout", domain + "/" + LABEL)
    if not install:
        if path.exists():
            path.unlink()
        print("LaunchAgent removed")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=LABEL + ".", dir=path.parent)
    with os.fdopen(fd, "wb") as f:
        f.write(content)
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)
    result = None
    for _ in range(5):   # bootout finishes asynchronously
        result = launchctl("bootstrap", domain, str(path))
        if result.returncode == 0:
            print("LaunchAgent loaded")
            return 0
        time.sleep(1)
    print("LaunchAgent not loaded: " + result.stderr.strip()[:200], file=sys.stderr)
    return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="Eidetic maintenance")
    parser.add_argument("command", choices=("run", "status", "warn", "on", "off",
                                            "install-agent", "remove-agent"))
    command = parser.parse_args(argv).command
    root = memory_root()
    if command == "run":
        return command_run(root)
    if command in ("status", "warn"):
        line, attention = status(root)
        if command == "status" or attention:
            print(line)
        return 0
    if command == "off":
        root.mkdir(parents=True, exist_ok=True)
        (root / ".maintenance-off").touch()
        print("Eidetic maintenance is off. Search and session context use the last index.")
        return 0
    if command == "on":
        if (root / ".maintenance-off").exists():
            (root / ".maintenance-off").unlink()
        (root / ".maintenance-wanted").touch()
        print("Eidetic maintenance is on; the next run catches up.")
        return 0
    return command_agent(root, command == "install-agent")


if __name__ == "__main__":
    sys.exit(main())
