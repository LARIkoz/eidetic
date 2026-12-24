"""Settings of the experimental route to a model of your own (extraction and M3 judge).

  EIDETIC_SHARED_ROOT     folder that holds the `shared_api_cache` package and the
                          helper repositories; unset = this route does not work
  EIDETIC_LOCAL_URL       address of the model gateway (http://127.0.0.1:18080)
  EIDETIC_LOCAL_TOKEN     its token
  EIDETIC_SIGNAL_LOCAL, EIDETIC_M3_JUDGE_PROVIDER   "local" chooses the route

  EIDETIC_LOCAL_ROUTE     the name your gateway and its client library give the route, if
                          it is not "local". It goes into requests as <name>/local, and the
                          settings are read under its names as well: <NAME>_LOCAL_URL,
                          <NAME>_LOCAL_TOKEN, and <name> as the choice of the route
"""

import os
import re


def _setting(name):
    """Also for a program started without the environment of the hooks."""
    if not os.environ.get(name, "").strip():
        from maintenance_runner import memory_root
        try:
            with open(memory_root() / "local.env", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith(name + "="):
                        os.environ[name] = line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
    return os.environ.get(name, "").strip()


def route():
    """EIDETIC_LOCAL_ROUTE; an older setup named its route in EIDETIC_SIGNAL_LOCAL only."""
    chosen = _setting("EIDETIC_LOCAL_ROUTE") or _setting("EIDETIC_SIGNAL_LOCAL")
    return chosen if chosen not in ("", "0", "off", "no", "false") else "local"


def names():
    return ("local", route())


def model():
    """What the gateway is asked for."""
    return "local" if route() == "local" else route() + "/local"


def variable(name):
    """URL or TOKEN under the name the client library reads."""
    return re.sub(r"[^A-Z0-9]", "_", route().upper()) + "_LOCAL_" + name


def shared_root():
    # never "": as an import path that would be the current directory
    return os.path.expanduser(_setting("EIDETIC_SHARED_ROOT") or "/nonexistent")


def use_names():
    """The client library reads the names of its route only."""
    for name in ("URL", "TOKEN"):
        given = os.environ.get("EIDETIC_LOCAL_" + name, "").strip()
        if given:
            os.environ[variable(name)] = given
