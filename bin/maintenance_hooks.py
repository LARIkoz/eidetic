"""Our hooks in ~/.claude: registration by install/update, and the way back.

A hook that only mentions one of our names belongs to the user: a longer command
line, a wrapper, a script of the same name. Such things are never changed.

Usage: maintenance_hooks.py check | register [memory system] | rollback [memory system]
"""

import json
import os
import re
import shlex
import shutil
import sys
import tempfile

SCRIPTS = ("smart-memory-inject.sh", "session-signals.sh", "semantic-maintenance.sh", "lifecycle-signals.sh")

CAPTURE_NOTICE = """
   Automatic capture is OFF. Eidetic no longer reads your conversations for decisions,
   rules and lessons by itself; earlier versions did so after every answer. Why: that
   overloaded machines with many sessions, and the new way (once an hour, one
   conversation at a time) is not yet proven in daily use. Your notes, search and the
   context at session start work as before. Switch it on with one line:
     bash {0} capture on
   To keep it off without this message:
     bash {0} capture off"""


def capture_choice(text):
    """True, False, or None when nothing valid is chosen. hooks/session-signals.sh
    reads EIDETIC_SIGNALS the same way."""
    word = re.sub(r"[\s\"']", "", str(text)).lower()
    return {"1": True, "on": True, "true": True, "yes": True,
            "0": False, "off": False, "false": False, "no": False}.get(word)


def local_capture(root):
    """The first EIDETIC_SIGNALS line of local.env, as the hook reads it, or ""."""
    try:
        with open(os.path.join(str(root), "local.env"), encoding="utf-8", errors="replace") as f:
            return (re.findall(r"^EIDETIC_SIGNALS=(.*)$", f.read(), re.M) or [""])[0]
    except OSError:
        return ""


def capture_notice(settings, memory_system=""):
    """The text for an install that has not chosen yet, else "". Updaters of
    earlier versions import this module from the new files, so it reaches them too."""
    root = os.path.abspath(os.path.expanduser(memory_system or "~/.claude/memory-system"))
    environment = settings.get("env")
    settings_value = environment.get("EIDETIC_SIGNALS") if isinstance(environment, dict) else None
    counts = next((text for text in (os.environ.get("EIDETIC_SIGNALS"), settings_value, local_capture(root))
                   if text is not None and str(text).strip()), None)
    if os.path.exists(os.path.join(root, ".signals-off")) or capture_choice(counts) is not None:
        return ""
    return CAPTURE_NOTICE.format(shlex.quote(os.path.join(root, "bin", "maintenance.sh")))


def _owned_command(command, memory_system, scripts=("semantic-maintenance.sh",)):
    """Recognize executable positions, never incidental text or foreign paths."""
    try:
        words = shlex.split(command)
    except ValueError:
        return False, []
    overrides = []
    while words:
        word = words[0]
        if word.startswith("EIDETIC_") and "=" in word:
            key, value = words.pop(0).split("=", 1)
            if not key.replace("_", "").isalnum():
                return False, []
            overrides.append(key + "=" + shlex.quote(os.path.expandvars(value)))
        elif word in ("nohup", "/usr/bin/nohup", "env", "/usr/bin/env"):
            words.pop(0)
        else:
            break
    if not words:
        return False, []
    expanded = [os.path.expanduser(os.path.expandvars(w)) for w in words]
    owned = {os.path.expanduser("~/.claude/hooks/" + name) for name in scripts}
    if expanded[0] in owned:
        return True, overrides
    if expanded[0] in ("bash", "/bin/bash") and len(expanded) > 1 and expanded[1] in owned:
        return True, overrides
    roots = {os.path.expanduser("~/.claude/memory-system"),
             os.path.abspath(os.path.expanduser(memory_system)) if memory_system else ""}
    if os.path.basename(expanded[0]) in ("taskpolicy", "nice", "python3", "python"):
        for root in roots - {""}:
            if all(os.path.join(root, item) in expanded for item in
                   ("bin/lock_runner.py", ".m2-background.lock", "bin/index.sh")):
                return True, overrides
    return False, []


def ours_alone(command, memory_system=""):
    """True when the command starts one of our scripts and does nothing else."""
    if not _owned_command(command, memory_system, SCRIPTS)[0] or re.search(r"[\n;|`]|&&|\$\(", command):
        return False
    words = shlex.split(command)
    if "&" in words[:-1]:
        return False
    at = [i for i, word in enumerate(words) if os.path.basename(word) in SCRIPTS]
    # without one: the launcher of an early version. After it only output or "&" may follow.
    return not at or all(re.fullmatch(r"&|\d?>>?(&\d|/dev/null)?|/dev/null", word) for word in words[at[0] + 1:])


def _commands(entries):
    for entry in entries if isinstance(entries, list) else []:
        hooks = entry.get("hooks") if isinstance(entry, dict) else None
        for hook in hooks if isinstance(hooks, list) else []:
            if isinstance(hook, dict):
                yield hook, str(hook.get("command", ""))


def ensure_hook(settings, event, script, extra, memory_system="", beside=False):
    """Our entry for one script, once. `beside`: into the first entry of the event."""
    default = os.path.expanduser("~/.claude/memory-system")
    prefix = ""
    if memory_system and os.path.abspath(os.path.expanduser(memory_system)) != default:
        prefix = "EIDETIC_MEMORY_SYSTEM={} ".format(shlex.quote(memory_system))
    wanted = dict(extra, type="command", command=prefix + "~/.claude/hooks/" + script)
    entries = settings.setdefault("hooks", {}).setdefault(event, [])
    known = False
    for hook, command in _commands(entries):
        if "hooks/" + script in command:
            known = True   # as part of a longer command of the user it runs already
            if ours_alone(command, memory_system):
                hook.update(wanted)
    if not known:
        first = entries[0] if entries and isinstance(entries[0], dict) else {}
        if beside and isinstance(first.get("hooks"), list):
            first["hooks"].append(wanted)
        else:
            entries.append({"hooks": [wanted]})


def register(memory_system=""):
    from lifecycle_signals import ensure_lifecycle_hook
    path, settings = read_settings()
    # Claude Code counts these timeouts in seconds
    ensure_hook(settings, "SessionStart", "smart-memory-inject.sh", {"timeout": 60}, memory_system)
    ensure_hook(settings, "Stop", "session-signals.sh", {"timeout": 300, "async": True}, memory_system, beside=True)
    ensure_lifecycle_hook(settings, memory_system)
    ensure_maintenance_hook(settings, memory_system)
    write_settings(path, settings)


def read_settings():
    """(path behind a link, settings)"""
    path = os.path.realpath(os.path.expanduser("~/.claude/settings.json"))
    try:
        with open(path, encoding="utf-8") as f:
            settings = json.load(f)
    except FileNotFoundError:
        return path, {}
    if not isinstance(settings, dict):
        raise ValueError("it is not an object")
    return path, settings


def write_settings(path, settings):
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix="settings.json.tmp.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
    if os.path.exists(path):
        shutil.copymode(path, temporary)
    os.replace(temporary, path)


def foreign(path):
    """A script of the user that has the name of one of ours. Every version of ours says what it belongs to."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return not re.search(r"eidetic|memory-system|AI Memory System", f.read(), re.I)
    except FileNotFoundError:
        return False


def check():
    """Before anything is installed: the scripts of the user that ours would replace."""
    read_settings()
    return [name for name in SCRIPTS if foreign(os.path.expanduser("~/.claude/hooks/" + name))]


def ensure_maintenance_hook(settings, memory_system=""):
    prefix = ""
    default = os.path.expanduser("~/.claude/memory-system")
    if memory_system and os.path.abspath(os.path.expanduser(memory_system)) != default:
        prefix = "EIDETIC_MEMORY_SYSTEM={} ".format(shlex.quote(memory_system))
    command = prefix + '/bin/bash "$HOME/.claude/hooks/semantic-maintenance.sh"'
    replacement = {"type": "command", "command": command, "timeout": 30, "async": True}
    stop = settings.setdefault("hooks", {}).setdefault("Stop", [])
    registered = False
    for entry in stop:
        if not isinstance(entry, dict):
            continue
        kept = []
        for hook in entry.get("hooks", []):
            old = str(hook.get("command", "")) if isinstance(hook, dict) else ""
            # Recognize only our named hook or the historical single-flight
            # launcher. Other index commands and user Stop hooks are not ours.
            owned, overrides = _owned_command(old, memory_system)
            if not owned:
                kept.append(hook)
                registered = registered or "hooks/semantic-maintenance.sh" in old
            elif not ours_alone(old, memory_system):
                kept.append(hook)   # it runs as part of a command of the user
                registered = True
            elif not registered:
                migrated = dict(replacement)
                if prefix:
                    overrides = [v for v in overrides if not v.startswith("EIDETIC_MEMORY_SYSTEM=")]
                migrated["command"] = " ".join(overrides + [command])
                kept.append(migrated)
                registered = True
        if "hooks" in entry:
            entry["hooks"] = kept
    if not registered:
        stop.append({"hooks": [replacement]})
    notice = capture_notice(settings, memory_system)
    if notice:
        print(notice)


def remove_hooks(settings, memory_system=""):
    """Take out the hook entries install and update made, and nothing else. Returns their number."""
    removed = 0
    events = settings.get("hooks")
    if not isinstance(events, dict):
        return 0
    for event in list(events):
        if not isinstance(events[event], list):
            continue
        before, entries = removed, []
        for entry in events[event]:
            hooks = entry.get("hooks") if isinstance(entry, dict) else None
            if isinstance(hooks, list):
                kept = [h for h in hooks if not (isinstance(h, dict) and
                        ours_alone(str(h.get("command", "")), memory_system))]
                if len(kept) != len(hooks):
                    removed += len(hooks) - len(kept)
                    if not kept:
                        continue
                    entry = dict(entry, hooks=kept)
            entries.append(entry)
        if removed != before:
            events[event] = entries
            if not entries:
                del events[event]
    if removed and not events:
        del settings["hooks"]
    return removed


def rollback(memory_system=""):
    path, settings = read_settings()
    # The entries first: one without its script would fail in every session.
    if remove_hooks(settings, memory_system):
        shutil.copy2(path, path + ".before-rollback")
        write_settings(path, settings)
        print("  Took the entries of Eidetic out of settings.json; the file as it was: {}.before-rollback".format(path))
    left = json.dumps(settings, ensure_ascii=False)
    for name in SCRIPTS:
        script = os.path.expanduser("~/.claude/hooks/" + name)
        if not os.path.lexists(script):
            continue
        if foreign(script):
            print("  Kept ~/.claude/hooks/{}: it is not ours".format(name))
        elif name in left:
            print("  Kept ~/.claude/hooks/{}: a command of your own in settings.json names it".format(name))
        elif os.path.isfile(script + ".bak") and foreign(script + ".bak"):
            os.replace(script + ".bak", script)
            print("  Your own ~/.claude/hooks/{} is back; an earlier version of Eidetic had replaced it. "
                  "If it had an entry in settings.json, add that again".format(name))
        else:
            os.unlink(script)


def main(argv):
    if argv[:1] not in (["check"], ["register"], ["rollback"]):
        sys.exit(__doc__)
    try:
        if argv[0] == "check":
            taken = check()
            if taken:
                sys.exit("ERROR: these scripts in ~/.claude/hooks/ are your own and have the name of one of Eidetic's: "
                         + ", ".join(taken) + ". Rename them, also in settings.json, and run this again. Nothing was changed.")
        else:
            {"register": register, "rollback": rollback}[argv[0]]((argv + [""])[1])
    except (OSError, ValueError) as exc:
        sys.exit("ERROR: ~/.claude/settings.json or ~/.claude/hooks/ cannot be read or written: {}".format(exc))


if __name__ == "__main__":
    main(sys.argv[1:])
