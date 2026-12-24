"""Folders and files of your own notes, named in a setting. Eidetic reads them, never writes them.

  EIDETIC_NOTE_PATHS   folders and .md files, separated by ":". Of a folder the .md files directly
                       in it are read, not the folders below. A file named by itself is read
                       whatever it is called; if it is a list, every item is found by itself.
  EIDETIC_NOTE_CUT     a text; in these files a line ends where it begins (in the index only)

A program started without the environment of the hooks reads both from local.env: an index run
that did not know the setting would drop these notes from the index.
"""

import hashlib
import os
import re

SOURCE = "note-folder"        # memory_chunks.source of every chunk of these files
NAMES = ("EIDETIC_NOTE_PATHS", "EIDETIC_NOTE_CUT")
_ITEM = re.compile(r"^[-*+] +\S")
_DATE = re.compile(r"^[-*+] +(?:\[[ xX]\] +)?[\[(*_]*(\d{4}-\d{2}-\d{2})(?:[ T]+~?(\d{1,2}:\d{2}))?")


class Unreadable(OSError):
    """local.env is there and cannot be read: nobody knows which files are the user's own."""


def _root():
    given = os.environ.get("EIDETIC_MEMORY_SYSTEM", "").strip()
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if not given and os.path.exists(os.path.join(here, ".installed.json")):
        return here
    return os.path.expanduser(given or "~/.claude/memory-system")


def _setting(name, memory_system=None):
    if name in os.environ:
        return os.environ[name]
    found = ""
    try:
        with open(os.path.join(memory_system or _root(), "local.env"), encoding="utf-8", errors="replace") as f:
            for line in f.read().splitlines():
                if line.startswith(name + "="):
                    found = line.split("=", 1)[1]
                    if len(found) >= 2 and found[0] == found[-1] == '"':
                        found = found[1:-1]
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as exc:
        raise Unreadable(str(exc)) from exc
    return found


def configured(memory_system=None):
    """The named folders and files as absolute paths, in the order of the setting."""
    out = []
    for item in _setting(NAMES[0], memory_system).split(":"):
        path = os.path.expanduser(item.strip())
        if path and os.path.isabs(path):
            path = os.path.normpath(path)
            if path not in out:
                out.append(path)
    return out


def wrong(memory_system=None):
    """Parts of the setting that name nothing readable, for doctor.sh."""
    out = []
    for item in _setting(NAMES[0], memory_system).split(":"):
        path = os.path.expanduser(item.strip())
        if path and not (os.path.isabs(path) and os.access(path, os.R_OK)
                         and (os.path.isdir(path) or path.endswith(".md"))):
            out.append(item.strip())
    return out


def files(memory_system=None, exclude=()):
    """The .md files of the setting. In a folder `exclude` stays out, as in the memory folders."""
    out = []
    for path in configured(memory_system):
        if os.path.isdir(path):
            try:
                names = sorted(os.listdir(path))
            except OSError:
                continue
            found = [os.path.join(path, n) for n in names
                     if n.endswith(".md") and not n.startswith(".") and n not in exclude]
        else:
            found = [path] if path.endswith(".md") else []
        out.extend(p for p in found if os.path.isfile(p) and p not in out)
    return out


def names(path, memory_system=None):
    """True when the setting names this file or its folder."""
    if not path:
        return False
    wanted = configured(memory_system)
    if not wanted:
        return False
    here = os.path.normpath(os.path.expanduser(path))
    real, wanted_real = os.path.realpath(here), {os.path.realpath(p) for p in wanted}
    return bool({here, os.path.dirname(here)} & set(wanted)
                or {real, os.path.dirname(real)} & wanted_real)


def read_only(path, memory_system=None):
    """True for a file that is read only because of the setting. A card in one of Eidetic's own
    folders stays a card, also when the setting names that folder."""
    if not path:
        return False
    try:
        if not names(path, memory_system):
            return False
    except Unreadable:
        return True             # rather no write than one into a file of the user
    import index_impl
    return not index_impl.own_card(path, memory_system)


def stamp(memory_system=None):
    """Changes with the settings: files indexed under other settings are read again."""
    return hashlib.sha256("\0".join(_setting(n, memory_system) for n in NAMES).encode()).hexdigest()[:16]


def cut(text, memory_system=None):
    marker = _setting(NAMES[1], memory_system)
    if not marker.strip():
        return text
    return "\n".join(line.split(marker, 1)[0] for line in text.split("\n"))


def items(body):
    """[(heading, text, date)] when the text is a list, else None. A list: at least three items
    (or fewer, if each has a date), no heading below the title, and at least half of the lines at
    the margin are items."""
    lines = body.split("\n")
    margin = [ln for ln in lines if ln.strip() and not ln[0].isspace()]
    count = sum(1 for ln in margin if _ITEM.match(ln))
    dated = count and all(_DATE.match(ln) for ln in margin if _ITEM.match(ln))
    if (count < 3 and not dated) or count * 2 < len(margin) or any(re.match(r"#{2,6} |```|~~~", ln) for ln in margin):
        return None
    out, intro = [], []
    for ln in lines:
        if _ITEM.match(ln):
            out.append([ln])
        elif out and (not ln.strip() or ln[0].isspace()):
            out[-1].append(ln)
        elif out:
            out.append([ln])        # a line of its own between the items
        else:
            intro.append(ln)
    found = [("", "\n".join(intro).strip(), "")] if "".join(intro).strip() else []
    for block in out:
        text = "\n".join(block).strip()
        date = _DATE.match(block[0])
        words = re.sub(r"^[-*+] +", "", block[0]).strip()
        heading = " ".join(x for x in date.groups() if x) if date else words[:60]
        found.append((heading, text, date.group(1) if date else ""))
    return found
