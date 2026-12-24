#!/usr/bin/env python3
"""Which folder under ~/.claude/projects belongs to a working directory.

Claude Code names a folder by turning every character of the path that is not a
letter or a digit into "-", and keeps one memory folder per git repository: all
its worktrees and subfolders share the one of the main checkout. Outside a
repository it is the folder of the directory itself.

Other tools (handoff scripts, earlier versions of Eidetic) also write to the
folder of a worktree, and to names in which only "/" was replaced. Those notes
belong to the project too, so names() has them all. Names are compared whole:
`app` is not `app-two`.

Usage: project_names.py memory-md [directory]   prints the project's MEMORY.md, if any
"""

import os
import re
import subprocess
import sys


def folder_name(path):
    return re.sub(r"[^A-Za-z0-9]", "-", path.rstrip("/"))


def roots(cwd):
    """[main checkout, this checkout, the directory itself], without repeats."""
    cwd = cwd.rstrip("/") or "/"
    found = []
    try:
        out = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel", "--git-common-dir"],
                             capture_output=True, text=True, timeout=3)
        lines = out.stdout.splitlines()
        if out.returncode == 0 and len(lines) == 2:
            # relative to cwd; Git before 2.31 has no option for an absolute path
            common = os.path.normpath(os.path.join(os.path.realpath(cwd), lines[1]))
            if os.path.basename(common) == ".git":   # else a submodule or a bare repository
                found.append(os.path.dirname(common))
            found.append(lines[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return list(dict.fromkeys(found + [cwd, os.path.realpath(cwd)]))


def names(cwd):
    """Every name the notes of this project may be filed under, the one of Claude Code first."""
    found = []
    for path in roots(cwd):
        path = path.rstrip("/")
        for name in (folder_name(path), path.replace("/", "-")):
            found += [name, name.lstrip("-")]
    return [name for name in dict.fromkeys(found) if name]


def memory_dir(cwd):
    """The project's memory folder that exists, or None."""
    for name in names(cwd):
        candidate = os.path.join(os.path.expanduser("~/.claude/projects"), name, "memory")
        if os.path.isdir(candidate):
            return candidate
    return None


if __name__ == "__main__":
    if sys.argv[1:2] != ["memory-md"]:
        sys.exit(__doc__)
    for project in names(sys.argv[2] if len(sys.argv) > 2 else os.getcwd()):
        card = os.path.join(os.path.expanduser("~/.claude/projects"), project, "memory", "MEMORY.md")
        if os.path.isfile(card):
            print(card)
            break
