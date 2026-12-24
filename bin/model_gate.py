"""EIDETIC_NO_MODEL=1: no model is loaded on this computer, whatever else is set.

Asked at every place that loads one, so it does not matter who started the program or
which environment it got. One of the three places that can say so is enough: the
environment, "env" in ~/.claude/settings.json, local.env.
"""

import json
import os
import re

NAME = "EIDETIC_NO_MODEL"
WHY = "no model may be loaded on this computer (EIDETIC_NO_MODEL)"


class ModelForbidden(RuntimeError):
    pass


def _said():
    yield os.environ.get(NAME, "")
    home = os.path.expanduser("~/.claude")
    try:
        with open(os.path.join(home, "settings.json"), encoding="utf-8") as f:
            yield str(json.load(f)["env"][NAME])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    roots = (os.environ.get("EIDETIC_MEMORY_SYSTEM") or "", os.path.join(home, "memory-system"),
             os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for root in filter(None, roots):
        try:
            with open(os.path.join(os.path.expanduser(root), "local.env"), encoding="utf-8", errors="replace") as f:
                yield from re.findall(r"^{}=(.*)$".format(NAME), f.read(), re.M)
        except OSError:
            pass


def no_model():
    return any(value.strip().strip("\"'").lower() in ("1", "on", "true", "yes") for value in _said())


def allow_model():
    """Before every load."""
    if no_model():
        raise ModelForbidden(WHY)
