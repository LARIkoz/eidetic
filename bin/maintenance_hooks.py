"""Idempotent registration of bounded maintenance, shared by install/update."""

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
                        _owned_command(str(h.get("command", "")), memory_system, SCRIPTS)[0])]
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


def rollback_settings(memory_system):
    """Write settings.json without our entries. Prints the scripts that a command of
    the user's own still names; those must stay on disk."""
    path = os.path.realpath(os.path.expanduser("~/.claude/settings.json"))
    try:
        with open(path, encoding="utf-8") as f:
            settings = json.load(f)
    except FileNotFoundError:
        return
    if not isinstance(settings, dict):
        raise ValueError("settings.json is not an object")
    if remove_hooks(settings, memory_system):
        shutil.copy2(path, path + ".before-rollback")
        fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix="settings.json.tmp.")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2, ensure_ascii=False)
        shutil.copymode(path, temporary)
        os.replace(temporary, path)
    left = json.dumps(settings, ensure_ascii=False)
    print("\n".join(name for name in SCRIPTS if "hooks/" + name in left))


if __name__ == "__main__" and sys.argv[1:2] == ["rollback"]:
    try:
        rollback_settings(sys.argv[2])
    except (OSError, ValueError) as exc:
        sys.exit("settings.json cannot be read or written: {}".format(exc))
