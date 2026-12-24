#!/usr/bin/env python3
"""One maintenance runner per machine.

Hooks only touch `.maintenance-wanted`. This runner, started every few minutes
by a LaunchAgent (or by a hook when no scheduler has run lately), turns any
number of marks into one run: text index, vectors of unchanged text, drift
check, vault export, and at most every few hours one load of the embedding
model. Conversations wait in `signals-queue/` and are read one at a time.

Files in the memory-system root:
  .maintenance-wanted      mark; its mtime is "work was last asked for"
  .maintenance-off         off switch; nothing runs while it exists
  .maintenance-on          its mtime is "last switched on again"
  .maintenance-heartbeat   mtime of the last scheduler start
  .maintenance-state.json  per step: last success, failures in a row, next try
  .maintenance.lock        held for a whole run
  .signals-off             no signal extraction and no M3, whatever is set
  .signals-state.json, .signals.lock   the same for the conversations, which
                           may take minutes and must not hold up the index

Settings (process environment, then `env` in settings.json, then local.env):
  EIDETIC_VAULT_DIR             export the vault there; unset = no export
  EIDETIC_VAULT_INTERVAL        seconds between exports (3600)
  EIDETIC_MAX_PRESSURE_LEVEL    macOS memory pressure level allowed (1)
  EIDETIC_MIN_FREE_PCT          free memory percent needed (20)
  EIDETIC_MAX_LOAD_PER_CORE     load average per core allowed, 0 = ignore (4); not for the model
  EIDETIC_VECTOR_MAX_LOAD_PER_CORE  the same for loading the model, 0 = ignore (1)
  EIDETIC_VECTOR_INTERVAL       least seconds between two model loads (10800)
  EIDETIC_VECTOR_MIN_FREE_PCT   free memory percent needed for the model (40)
  EIDETIC_VECTOR_QUIET          no model between these times, e.g. 03:00-06:45;
                                several with commas
  EIDETIC_VECTOR_COMMAND        gets the vectors from another machine of yours
                                (vector_remote.py); the model runs here only
                                after a day without an answer
  EIDETIC_NO_MODEL              1 = no model is loaded on this computer, whatever
                                else is set (model_gate.py)
  EIDETIC_SIGNALS               "on" = read conversations for signals and M3;
                                off by default; `maintenance.sh capture on|off`
  EIDETIC_SIGNAL_DELAY          seconds a conversation waits; answers in
                                between become one extraction (3600)
  EIDETIC_SIGNAL_PROBE_URL      asked before any extraction; no answer = wait
  EIDETIC_SCHEDULER             "hooks" = never load the LaunchAgent
"""

import argparse
import calendar
import fcntl
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from maintenance_hooks import capture_choice, free_name, local_capture
from model_gate import no_model

BIN = Path(__file__).resolve().parent
LABEL = "com.eidetic.maintenance"
BACKOFF = (300, 900, 3600, 21600)
LONGEST_STEP = 900
REMOTE_SECONDS = 120         # the other machine starts no new batch after this
REMOTE_WAIT = 600            # after it was away or busy
REMOTE_MOST = 400            # texts of one request (vector_remote.MOST)
REMOTE_SILENT = 86400        # then the model here may take the waiting texts
ACCESS_LIMIT = 5
NOTE = "note: "              # a last line that status should show
NO_ACCESS = 77                # EX_NOPERM: only a person can change it, so wait longest
INTERVAL = 300
INDEX_MAX_AGE = 6 * 3600     # catch edits made without any hook
DRIFT_INTERVAL = 6 * 3600    # drift_check.py keeps its own 24 h throttle
STALE_WARNING = 2 * 3600
TOO_LONG = 86400             # texts without a vector, or capture without a result
MODEL_SECONDS = 240          # a model run stops taking new work after this
SIGNAL_SECONDS = 600         # the same for one round of conversations
SIGNAL_LIMIT = 700           # one conversation
SIGNAL_WINDOWS = 4           # extractions of one conversation in one round
SIGNAL_TAIL = 2000000        # bytes read of a conversation seen for the first time
SEEN_DAYS = 30
SIGNAL_SHORTEST = 1000       # the hook does not look at anything shorter
UNREADABLE = 74              # EX_IOERR
SILENT = (75, 124)           # the model does not answer: end the round
SIGNAL_TRIES = 5             # failures of one conversation by itself, then *.failed
SIGNAL_WAIT = 1200           # an abandoned request can occupy a model server this long
STATE, SIGNAL_STATE = ".maintenance-state.json", ".signals-state.json"
LOCK, SIGNAL_LOCK = ".maintenance.lock", ".signals.lock"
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
    def empty():   # is no choice, as in the hook
        return not os.environ.get("EIDETIC_SIGNALS", "").strip()
    if empty():
        os.environ.pop("EIDETIC_SIGNALS", None)
    if isinstance(configured, dict):
        for key, setting in configured.items():
            if re.fullmatch(r"EIDETIC_[A-Z0-9_]+", key) and isinstance(setting, (str, int, float)):
                os.environ.setdefault(key, str(setting))
    unset = empty()
    load_local_env(str(root))
    if unset:
        os.environ.pop("EIDETIC_SIGNALS", None)   # capture_on() reads local.env each time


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

def load_state(root, name=STATE):
    try:
        state = json.loads((root / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(state, dict):
        return {}
    return {k: v for k, v in state.items() if isinstance(v, dict)}


def save_state(root, state, name=STATE):
    fd, temporary = tempfile.mkstemp(prefix=".maintenance-state.", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=1)
        os.replace(temporary, root / name)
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


def busy_reason(model=False):
    """Why optional work must wait now; empty when it may run."""
    try:
        level, free, load = pressure()
    except Exception as exc:
        return "memory state unreadable ({})".format(type(exc).__name__)
    if level > (1 if model else number("EIDETIC_MAX_PRESSURE_LEVEL", 1)):
        return "memory pressure level {}".format(level)
    if free < (number("EIDETIC_VECTOR_MIN_FREE_PCT", 40) if model
               else number("EIDETIC_MIN_FREE_PCT", 20)):
        return "{:.0f}% memory free".format(free)
    # Its own limit: a computer that is always busy may ignore the load for the text
    # index, and that must not start the model in the middle of somebody's work.
    limit = number("EIDETIC_VECTOR_MAX_LOAD_PER_CORE", 1) if model else number("EIDETIC_MAX_LOAD_PER_CORE", 4)
    if limit and load > limit:
        return "load {:.1f} per core".format(load)
    return ""


def model_limits():
    """When the model may start on this computer, for doctor.sh."""
    load = number("EIDETIC_VECTOR_MAX_LOAD_PER_CORE", 1)
    quiet = os.environ.get("EIDETIC_VECTOR_QUIET", "").strip()
    return "the model starts here only with {:g} % of memory free, {}{}".format(
        number("EIDETIC_VECTOR_MIN_FREE_PCT", 40),
        "at most {:g} load per core".format(load) if load else "AT ANY LOAD (EIDETIC_VECTOR_MAX_LOAD_PER_CORE=0)",
        ", not at " + quiet if quiet else "")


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


def run_command(command, timeout, environment=None, text=None, log=None):
    """(return code, last output line). `text` goes to stdin, the whole output
    also to `log`. A run that is cut short takes its whole
    process group with it. The alarm survives exec and ends the step even if
    this runner was killed and can no longer enforce the limit."""
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as given:
        given.write((text or "").encode("utf-8", "surrogateescape"))
        given.seek(0)
        process = subprocess.Popen(command, stdin=given, stdout=output,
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
        if log is not None:
            output.seek(0)
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "ab") as f:
                f.write(output.read())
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


WAITS = {"EIDETIC_INDEX_LOCK_TIMEOUT": "30", "EIDETIC_RESOURCE_WAIT_SECONDS": "30"}


def linked_notes_readable():
    """Some notes are links into other folders, or lie in a folder of the user's own. macOS may
    block whoever opens them behind a permission window (see vault_reachable), a network disk
    may not answer. The index step then leaves them out and goes on with everything else."""
    import note_paths
    own = bool(note_paths.configured(os.environ["EIDETIC_MEMORY_SYSTEM"]))
    if sys.platform != "darwin" and not own:
        return True
    probe = ("import sys; sys.path.insert(0, sys.argv[1]); import index_impl as i\n"
             "for p in i.collect_files(sys.argv[2]):\n"
             "    if i._linked(p) or i.note_paths.names(p, sys.argv[2]): open(p, 'rb').read(1)")
    return run_command([sys.executable, "-c", probe, str(BIN), os.environ["EIDETIC_MEMORY_SYSTEM"]],
                       ACCESS_LIMIT * 2, WAITS)[0] == 0


def run_index(root):
    # Not through index.sh: the alarm ends one process, so a step must be one.
    readable = linked_notes_readable()
    code, line = run_command([sys.executable, str(BIN / "index_impl.py"), "--lexical-only",
                              str(root / "db" / "index.db")], 300,
                             WAITS if readable else dict(WAITS, EIDETIC_SKIP_LINKED="1"))
    return code, line if readable or code else NOTE + "linked notes not readable, last version kept"


def run_reuse(root):
    return run_command([sys.executable, str(BIN / "embed.py"), str(root / "db" / "index.db"),
                        str(root / "db" / "vectors.db"), "--reuse"], 300, WAITS)


def semantic_queue(root):
    """Cards waiting for the semantic checks."""
    try:
        conn = sqlite3.connect((root / "db" / "index.db").resolve().as_uri() + "?mode=ro",
                               uri=True, timeout=2)
        try:
            row = conn.execute("SELECT value FROM schema_meta WHERE key = "
                               "'pending_ingest_paths_v1'").fetchone()
        finally:
            conn.close()
        return len(json.loads(row[0])) if row else 0
    except (sqlite3.Error, ValueError, TypeError):
        return 0


def remote_command():
    return os.environ.get("EIDETIC_VECTOR_COMMAND", "").strip()


def model_wanted(root, state):
    from evidence import events_enabled
    if events_enabled() and semantic_queue(root):
        return True   # needs the model here; it takes waiting texts along
    since = stored(state.get("remote", {}), "failing_since")
    if remote_command():
        return bool(since and time.time() - since >= REMOTE_SILENT and texts_waiting(root))
    gap = vector_gap(root)
    return bool(gap and gap[1])


def quiet_now(now):
    """Inside EIDETIC_VECTOR_QUIET (local time, a range may pass midnight)."""
    clock = time.localtime(now)
    minute = clock.tm_hour * 60 + clock.tm_min
    for part in os.environ.get("EIDETIC_VECTOR_QUIET", "").split(","):
        match = re.fullmatch(r"(\d\d):(\d\d)-(\d\d):(\d\d)", part.strip())
        if match:
            a, b, c, d = map(int, match.groups())
            begin, end = a * 60 + b, c * 60 + d
            if begin <= minute < end if begin <= end else minute >= begin or minute < end:
                return True
    return False


def run_model(root):
    return run_command([sys.executable, str(BIN / "model_run.py"), str(root / "db" / "index.db"),
                        str(root / "db" / "vectors.db"), str(MODEL_SECONDS)], LONGEST_STEP // 2,
                       dict(WAITS, EIDETIC_COMPUTE_BURST="1"))


def run_remote(root):
    return run_command([sys.executable, str(BIN / "vector_remote.py"), str(root / "db" / "index.db"),
                        str(root / "db" / "vectors.db"), str(REMOTE_SECONDS)], REMOTE_SECONDS + 120, WAITS)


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


def attempt(root, state, name, action, on_success=None, least_wait=0, file=STATE, refused_wait=0):
    """Book the try as failed first, so a killed run also waits before the next."""
    record = state.setdefault(name, {})
    started = time.time()
    failures = int(stored(record, "failures")) + 1
    wait = max(least_wait, BACKOFF[min(failures, len(BACKOFF)) - 1])
    if not stored(record, "failing_since"):
        record["failing_since"] = started
    record.update(failures=failures, last_try=started, error="interrupted",
                  next_try=started + LONGEST_STEP + wait)
    record.pop("waiting", None)
    save_state(root, state, file)
    try:
        code, line = action()
    except Exception as exc:
        code, line = 1, "{}: {}".format(type(exc).__name__, exc)[:160]
    if code == 0:
        record.pop("doubted", None)
        record.update(failures=0, next_try=0, error="", covers=started, last_ok=time.time(),
                      note=line[len(NOTE):] if line.startswith(NOTE) else "", failing_since=0)
        record.update(on_success or {})
    else:
        if code == NO_ACCESS:
            wait = BACKOFF[-1]
        if "different vectors" in line:   # vector_remote.DIFFERENT; doubted() reads this
            record["doubted"] = True
        if code == 75 and refused_wait:
            wait = refused_wait
            record["refused"] = line
        else:
            record.pop("refused", None)
        record.update(error="exit {}: {}".format(code, line), next_try=time.time() + wait)
    save_state(root, state, file)
    return code == 0


def calm(root, state, name, reason=None, file=STATE):
    reason = busy_reason() if reason is None else reason
    record = state.setdefault(name, {})
    if reason != record.get("waiting", ""):
        record["waiting"] = reason
        save_state(root, state, file)
    return not reason


def forget_vector_error(root):
    old_error = root / "embed-last.log"   # doctor.sh reports what it holds
    if old_error.exists():
        old_error.write_text("")


def run_all(root):
    state = load_state(root)

    def ready(name):
        return (not (root / ".maintenance-off").exists()
                and may_try(state.get(name, {}), time.time()))

    # Reading changed notes takes seconds and no model, so it runs under
    # pressure too. Everything below waits for a calm moment.
    if ready("index") and index_due(root, state.get("index", {}), time.time()):
        attempt(root, state, "index", lambda: run_index(root))

    # Needs no model either: most edits leave most texts of a note as they were.
    if (ready("reuse") and (root / "db" / "vectors.db").exists()
            and stored(state.get("index", {}), "last_ok") > stored(state.get("reuse", {}), "covers")):
        attempt(root, state, "reuse", lambda: run_reuse(root))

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

    # Another machine does the work, so nothing here has to be calm, and the quiet
    # hours are not meant for it.
    if remote_command() and ready("remote"):
        waiting = texts_waiting(root)
        rest = number("EIDETIC_VECTOR_INTERVAL", 10800) if waiting <= REMOTE_MOST else REMOTE_WAIT
        # In doubt about the other machine every question gets words only, so the
        # comparison is repeated by time and does not wait for a new text.
        doubted = state.get("remote", {}).get("doubted")
        if (waiting or doubted) and older_than(state.get("remote", {}), "last_ok", rest, time.time()):
            if attempt(root, state, "remote", lambda: run_remote(root), refused_wait=REMOTE_WAIT):
                forget_vector_error(root)

    # Counted from the last try, not the last success: a run that fails or is
    # killed has loaded the model too.
    if (ready("model") and not no_model() and older_than(state.get("model", {}), "last_try",
                                      number("EIDETIC_VECTOR_INTERVAL", 10800), time.time())
            and not quiet_now(time.time()) and model_wanted(root, state)
            and calm(root, state, "model", busy_reason(model=True))):
        if attempt(root, state, "model", lambda: run_model(root)):
            forget_vector_error(root)
    note_waiting(root, state)


def note_waiting(root, state):
    """Since when some text has been without a vector, asked after the vector steps,
    and since when capture is on: the doctor measures both from here."""
    record, before = state.setdefault("texts", {}), dict(state.get("texts", {}))
    known = vector_gap(root) is not None or bool(remote_command() and texts_waiting(root))
    for key, holds in (("waiting_since", bool(texts_waiting(root)) if known else None),
                       ("capture_since", not switched_off(root))):
        if holds is not None and holds != bool(stored(record, key)):
            record[key] = time.time() if holds else 0
    if record != before:
        save_state(root, state)


# --- conversations -----------------------------------------------------------

def gateway_reason():
    """Why no extraction can be answered now; empty when it can, or when no
    address is configured. A tunnel can accept a connection with nothing behind
    it, so only an HTTP answer counts."""
    url = os.environ.get("EIDETIC_SIGNAL_PROBE_URL", "").strip()
    if not url:
        return ""
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=5).close()
    except urllib.error.HTTPError as exc:
        return "model server answers {}".format(exc.code) if exc.code >= 500 else ""
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return "model server not reachable ({})".format(type(exc).__name__)
    return ""


def ripe_marks(queue, now):
    """Marks old enough, oldest first. The hook sets one per conversation and
    leaves an existing one alone, so its mtime is the first unread answer.

    <name>.mark  has unread text          <name>.seen  offset read so far
    <name>.m3    read, M3 still to come   *.work       in progress
    *.failed     given up after several tries, kept for a person"""
    delay = number("EIDETIC_SIGNAL_DELAY", 3600)
    found = [(mtime(path) or 0, path) for path in queue.iterdir() if path.suffix in (".mark", ".m3")]
    return [path for made, path in sorted(found) if not 0 <= now - made < delay]


def signal_environment():
    """One conversation may cost only a few requests, and an answer may take
    longer than usual: giving up early leaves the request in the server's queue.
    No step here may load the embedding model for one line of text."""
    return {"EIDETIC_SIGNALS_NOW": "1", "EIDETIC_SIGNALS_INSIDE": "",
            "EIDETIC_VECTOR_GATE": "off", "EIDETIC_M3_DRAIN_CAP": "1",
            "EIDETIC_SIGNAL_LOCAL_TIMEOUT": os.environ.get("EIDETIC_SIGNAL_LOCAL_TIMEOUT", "300")}


def extract(transcript, project, start, following):
    """Exit code of one extraction, reading from `start`. The hook writes the
    offset behind the last turn it used to `following`."""
    hook = Path("~/.claude/hooks/session-signals.sh").expanduser()
    return run_command(["/bin/bash", str(hook)], SIGNAL_LIMIT,
                       dict(signal_environment(), EIDETIC_PROJECT_DIR=project,
                            EIDETIC_SIGNAL_FROM=str(start), EIDETIC_SIGNAL_NEXT=str(following)),
                       json.dumps({"transcript_path": transcript}))[0]


def read_offset(path):
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


def capture_on(root):
    """Asked before every request, so `capture off` also ends a round under way."""
    return capture_choice(os.environ.get("EIDETIC_SIGNALS") or local_capture(root)) is True


def switched_off(root):
    return not capture_on(root) or (root / ".signals-off").exists() or (root / ".maintenance-off").exists()


def read_conversation(transcript, project, base, end):
    """(exit code, everything read). An extraction sees a few turns, so a busy
    hour needs several; the offset is kept after each one."""
    seen, following = base.with_name(base.name + ".seen"), base.with_name(base.name + ".next")
    try:
        size = os.path.getsize(transcript)
    except OSError:
        return UNREADABLE, False
    start = read_offset(seen)
    if start is None or start > size:
        start = max(0, size - SIGNAL_TAIL)
    for _ in range(SIGNAL_WINDOWS):
        if start >= size:
            return 0, True
        if time.time() >= end or switched_off(base.parent.parent):
            break
        following.write_text("")
        code = extract(transcript, project, start, following)
        if code:
            return code, False
        reached = read_offset(following)
        if reached is None and switched_off(base.parent.parent):
            break   # the hook saw the switch and read nothing: no failure
        if reached is None and size >= SIGNAL_SHORTEST:
            return UNREADABLE, False
        if reached is None or reached <= start:
            return 0, True   # too short yet, or a line still being written: with the next answer
        start = reached
        following.write_text(str(start))
        os.replace(following, seen)
    return 0, start >= size


def mine_conversation(root, transcript):
    if os.environ.get("EIDETIC_M3_DRIVER", "").strip().lower() not in ("1", "on", "true", "yes"):
        return 0
    return run_command([sys.executable, str(BIN / "m3_hook.py"), transcript], SIGNAL_LIMIT,
                       signal_environment(), log=root / "events" / "m3_driver.log")[0]


def run_conversations(root, marks):
    """One request at a time for the whole machine; a silent model ends the round."""
    end, done, failed = time.time() + SIGNAL_SECONDS, 0, 0
    for mark in marks:
        if time.time() >= end or switched_off(root):
            break
        if not mark.exists():
            continue   # an .m3 that went along with its .mark in this round
        work = take(mark)
        transcript, project = (work.read_text(encoding="utf-8").splitlines() + ["", ""])[:2]
        try:
            os.stat(transcript)
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) and os.path.isdir(os.path.dirname(transcript)):
                work.unlink()   # deleted, not just out of reach
            else:
                put_back(work, UNREADABLE)
                failed += 1
            continue
        if mark.suffix == ".mark":
            code, complete = read_conversation(transcript, project, mark.with_suffix(""), end)
            if code or not complete:
                put_back(work, code)
                if code in SILENT:
                    return code, "extraction failed after {} conversations".format(done)
                failed += bool(code)
                continue
            # M3 is owed from here on, also if this process dies.
            mark = mark.with_suffix(".m3")
            os.replace(work, mark)
            if switched_off(root):
                break
            work = take(mark)
        code = mine_conversation(root, transcript)
        if code:
            put_back(work, code)
            if code in SILENT:
                return code, "M3 failed after {} conversations".format(done)
            failed += 1
            continue
        work.unlink()
        done += 1
    line = "{} conversations read, {} failed".format(done, failed)
    return (1 if failed and not done else 0), NOTE + line if failed else line


def take(mark):
    """Out of the hook's sight: an answer given from now on sets a new mark."""
    work = mark.with_name(mark.name + ".work")
    os.replace(mark, work)
    return work


def put_back(work, code=0):
    """To the end of the queue: one unreadable conversation must not block the
    rest. Failures of its own are counted as lines behind the two of the mark; a
    silent model or a killed process (negative, or 128 and more) is not its fault."""
    target = work.with_suffix("")
    if 0 < code < 128 and code not in SILENT:
        with open(work, "a", encoding="utf-8") as f:
            f.write("failed {}\n".format(code))
        if work.read_text(encoding="utf-8").count("\nfailed ") >= SIGNAL_TRIES:
            target = work.with_suffix(".failed")
    work.touch()
    os.replace(work, target)


def run_signals(root):
    queue = root / "signals-queue"
    if not queue.is_dir() or switched_off(root):
        return
    for work in queue.glob("*.work"):   # left by a run that was killed
        put_back(work)
    state = load_state(root, SIGNAL_STATE)
    now = time.time()
    owed = {path.name.split(".jsonl")[0] for path in queue.iterdir()
            if path.suffix not in (".seen", ".next")}
    for seen in queue.glob("*.seen"):   # offsets of conversations long over
        if (now - (mtime(seen) or now) > SEEN_DAYS * 86400
                and seen.name.split(".jsonl")[0] not in owed):
            seen.unlink()
    marks = ripe_marks(queue, now)
    if (marks and may_try(state.get("signals", {}), now)
            and calm(root, state, "signals", busy_reason() or gateway_reason(), SIGNAL_STATE)):
        attempt(root, state, "signals", lambda: run_conversations(root, marks),
                least_wait=SIGNAL_WAIT, file=SIGNAL_STATE)


def command_run(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / ".maintenance-heartbeat").touch()
    if (root / ".maintenance-off").exists():
        return 0
    # SystemExit lets run_command stop its child before this process ends.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    locked_run(root, LOCK, run_all)
    locked_run(root, SIGNAL_LOCK, run_signals)
    return 0


def locked_run(root, name, work):
    with open(root / name, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        # A step holds the lock too: if this process is killed, no second run
        # starts beside the step that is still finishing.
        HELD_LOCK[:] = [lock.fileno()]
        load_settings(root)
        try:
            os.nice(max(0, 10 - os.nice(0)))
        except OSError:
            pass
        try:
            work(root)
        finally:
            HELD_LOCK.clear()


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


def never_vectors():
    """Nobody computes vectors for this computer, and that is what its owner set."""
    return no_model() and not remote_command()


def texts_waiting(root):
    """Like vector_gap(), but where another machine computes them, a store that is
    not there yet or cannot be read lacks every text: the next run makes one or says
    why it cannot. Elsewhere it means search by words only."""
    gap = vector_gap(root)
    if gap is None and remote_command() and (root / "db" / "index.db").exists():
        return REMOTE_MOST + 1
    return gap[1] if gap else 0


def is_locked(path):
    try:
        with open(path) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def status(root, now=None):
    """(one line, something needs attention)."""
    now = time.time() if now is None else now
    state = load_state(root)
    running = is_locked(root / LOCK)
    given_up = len(list((root / "signals-queue").glob("*.failed")))
    signals = load_state(root, SIGNAL_STATE).get("signals")
    if signals:
        state["signals"] = signals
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
        warn = warn or gap[1] > gap[0] * 0.1 and not never_vectors()
        when, where = max((stored(state.get("model", {}), "last_ok"), "on this machine"),
                          (stored(state.get("remote", {}), "last_ok"), "on the other machine"))
        if when:
            parts.append("last vector run {} ago {}".format(age_text(now - when), where))
    asked, refused = questions(root, now)
    if asked:
        lost = sum(refused.values())
        parts.append("questions in 24 h: {} asked, {} answered by the other machine, {} refused{}".format(
            asked, asked - lost, lost, " ({})".format(", ".join(
                "{} x {}".format(count, why) for why, count in sorted(refused.items()))) if refused else ""))
    asked, refused = questions(root, now, "question-checks.log")
    if asked:
        parts.append("second checks: {} asked, {} refused{}".format(asked, sum(refused.values()), " ({})".format(
            ", ".join("{} x {}".format(count, why) for why, count in sorted(refused.items()))) if refused else ""))
    if no_model():
        parts.append("no model on this computer (EIDETIC_NO_MODEL)")
    vault = state.get("vault", {})
    if stored(vault, "last_ok"):
        parts.append("vault {} old".format(age_text(now - stored(vault, "last_ok"))))
    if given_up:
        parts.append("{} conversations given up (signals-queue/*.failed)".format(given_up))
    for name, record in sorted(state.items()):
        failures = int(stored(record, "failures"))
        if record.get("error") == "interrupted" and (
                is_locked(root / SIGNAL_LOCK) if name == "signals" else running):
            parts.append("{} is running".format(name))
        elif failures and record.get("refused"):
            parts.append("vectors: the other machine refuses since {} ({}), next try in {}".format(
                age_text(now - stored(record, "failing_since")), record["refused"],
                age_text(max(0, stored(record, "next_try") - now))))
            warn = warn or now - stored(record, "failing_since") >= REMOTE_SILENT
        elif failures:
            parts.append("{} failed {}x ({}), next try in {}".format(
                name, failures, record.get("error", ""),
                age_text(max(0, stored(record, "next_try") - now))))
            warn = warn or failures >= 3
        elif record.get("waiting"):
            parts.append("{} waits: {}".format(name, record["waiting"]))
        elif record.get("note"):
            parts.append("{}: {}".format(name, record["note"]))
    return "Eidetic: " + "; ".join(parts), warn


def last_capture(root, since=0):
    """(time of the last extraction that found something, answers without any since then
    and since `since`)"""
    empty = 0
    try:
        with open(root / "events" / "session-signals.log", "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 65536))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        lines = []
    for line in reversed(lines):
        match = re.match(r"(\S+Z) route=\S+ lines=(\d+)$", line)
        if match and " route=none " not in line and " route=skipped" not in line:
            when = calendar.timegm(time.strptime(match[1], "%Y-%m-%dT%H:%M:%SZ"))
            if int(match[2]):
                return when, empty
            empty += when >= since
    return 0, empty


def questions(root, now, log="question-vectors.log"):
    """(asked, {why there was no vector: how often}) of the last 24 hours; the same
    for the second check with its log."""
    asked, refused = 0, {}
    try:
        with open(root / "events" / log, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 262144))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return 0, {}
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 86400))
    for line in lines:
        parts = line.split(" ", 2)
        if len(parts) == 3 and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", parts[0]) and parts[0] >= since:
            asked += 1
            if parts[2] != "answered":
                refused[parts[2]] = refused.get(parts[2], 0) + 1
    return asked, refused


def concerns(root, now=None):
    """[(level, a plain sentence)]: what a person should know, also when every part
    does as it was told. "fail" is tried again soon and shown by the doctor only,
    "warn" also at the start of a session, "note" is no fault."""
    now = time.time() if now is None else now
    state, found = load_state(root), []
    index = state.get("index", {})
    if stored(index, "failures") and not (index.get("error") == "interrupted" and is_locked(root / LOCK)):
        good = stored(index, "last_ok")
        found.append(("fail", "The last refresh of the text index failed ({}). New notes are not found yet; {}.".format(
            index.get("error", ""), "the last good refresh was {} ago".format(age_text(now - good)) if good
            else "there has been no good one")))
    since = stored(state.get("texts", {}), "waiting_since")
    if no_model():
        found.append(("note", "No model is loaded on this computer (EIDETIC_NO_MODEL is set): {}.".format(
            "another machine computes the vectors" if remote_command() else
            "search by words only, no new vectors, no semantic checks")))
    if since and now - since > TOO_LONG and texts_waiting(root) and not never_vectors():
        gap = vector_gap(root)
        found.append(("warn", "{} without a vector, and there have been some for {}. Search by words finds them, "
                      "search by meaning does not.".format(
                          "{} texts are".format(gap[1]) if gap else "All texts are", age_text(now - since))))
    asked, refused = questions(root, now)
    if asked >= 20 and sum(refused.values()) * 20 > asked:
        found.append(("warn", "{} of {} searches in the last 24 hours had no search by meaning: the other machine "
                      "gave no vector for the question.".format(sum(refused.values()), asked)))
    if switched_off(root):
        why = [name for name in (".maintenance-off", ".signals-off") if (root / name).exists()]
        found.append(("note", "Automatic capture is off ({}): conversations give no lessons.".format(
            " and ".join(why) + " is there" if why else "it was not switched on")))
        return found
    # Switched on a moment ago is not a day without a result, nor is a pause.
    since = stored(state.get("texts", {}), "capture_since")
    if since:
        since = max(since, mtime(root / ".maintenance-on") or 0)
    last, empty = last_capture(root, since)
    begin = max(last, since)
    if since and now - begin > TOO_LONG:
        waiting = len(list((root / "signals-queue").glob("*.m*")))
        if not waiting and not empty:
            found.append(("note", "Automatic capture is on, but there was no conversation to read."))
        else:
            error = load_state(root, SIGNAL_STATE).get("signals", {})
            reason = error.get("error") or error.get("waiting")
            found.append(("warn", "Automatic capture is on, but has found nothing for {}: {} answers without a "
                          "lesson, {} conversations waiting{}.".format(
                              age_text(now - begin), empty, waiting, " (" + reason + ")" if reason else "")))
    return found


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


def our_agent(path):
    try:
        found = plistlib.loads(path.read_bytes())
        program = found["ProgramArguments"]
        return found["Label"] == LABEL and program[0] == "/bin/bash" and program[1].endswith("/bin/maintenance.sh")
    except Exception:   # unreadable, or another shape: not provably ours
        return False


def launchctl(*arguments):
    return subprocess.run(["/bin/launchctl", *arguments], capture_output=True,
                          text=True, timeout=30)


def command_agent(root, install):
    if sys.platform != "darwin" or not real_home():
        print("no LaunchAgent here; hooks start the runner when it is due")
        return 0
    load_settings(root)
    if install and os.environ.get("EIDETIC_SCHEDULER", "").strip().lower() == "hooks":
        print("EIDETIC_SCHEDULER=hooks: no LaunchAgent, hooks start the runner")
        return 0
    domain, path = "gui/{}".format(os.getuid()), agent_path()
    content = plistlib.dumps(agent_definition(root))
    if (install and path.exists() and path.read_bytes() == content
            and launchctl("print", domain + "/" + LABEL).returncode == 0):
        print("LaunchAgent already loaded")
        return 0
    if os.path.lexists(path) and not our_agent(path):
        print("{} is not from Eidetic and stays as it is; no LaunchAgent of Eidetic".format(path))
        return 0
    if path.exists() and plistlib.loads(path.read_bytes()) != agent_definition(root):
        # Changed by hand, or from another version: it goes aside, launchd reads only *.plist.
        aside = free_name(str(path), ".before-eidetic")
        if aside:
            shutil.copy2(path, aside)
            print("{} was changed or is from another version; a copy stays: {}".format(path, os.path.basename(aside)))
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


def choose_capture(root, choice):
    """One EIDETIC_SIGNALS line in local.env; every other line stays as it is."""
    path = Path(os.path.realpath(root / "local.env"))
    try:
        old, mode = path.read_bytes(), path.stat().st_mode & 0o777
    except FileNotFoundError:
        old, mode = b"", 0o600
    kept = [line for line in old.splitlines() if not line.startswith(b"EIDETIC_SIGNALS=")]
    fd, temporary = tempfile.mkstemp(prefix=".local.env.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(b"\n".join(kept + [b"EIDETIC_SIGNALS=" + choice.encode(), b""]))
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def command_capture(root, choice):
    if choice:
        choose_capture(root, choice)
    load_settings(root)
    state = "off" if switched_off(root) else "on"
    print(state)
    if choice and state != choice:
        stops = [str(root / name) for name in (".signals-off", ".maintenance-off") if (root / name).exists()]
        print("The line is written, but {}.".format(
            " and ".join(stops) + " stops it" if stops
            else "EIDETIC_SIGNALS in the environment or in settings.json says otherwise"), file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Eidetic maintenance")
    parser.add_argument("command", choices=("run", "status", "warn", "on", "off", "capture", "health",
                                            "install-agent", "remove-agent"))
    parser.add_argument("choice", nargs="?", choices=("on", "off"), help="with capture: switch it")
    arguments = parser.parse_args(argv)
    command = arguments.command
    if arguments.choice and command != "capture":
        parser.error("only capture takes on or off")
    root = memory_root()
    if command == "run":
        return command_run(root)
    if command in ("status", "warn"):
        load_settings(root)
        line, attention = status(root)
        worries = [text for level, text in concerns(root) if level == "warn"]
        if command == "status" or attention or worries:
            print(" ".join([line] + worries))
        return 0
    if command == "health":
        load_settings(root)
        for level, text in concerns(root):
            print(level + "|" + text)
        return 0
    if command == "capture":
        return command_capture(root, arguments.choice)
    if command == "off":
        root.mkdir(parents=True, exist_ok=True)
        (root / ".maintenance-off").touch()
        print("Eidetic maintenance is off. Search and session context use the last index.")
        return 0
    if command == "on":
        if (root / ".maintenance-off").exists():
            (root / ".maintenance-on").touch()
            (root / ".maintenance-off").unlink()
        (root / ".maintenance-wanted").touch()
        print("Eidetic maintenance is on; the next run catches up.")
        return 0
    return command_agent(root, command == "install-agent")


if __name__ == "__main__":
    sys.exit(main())
