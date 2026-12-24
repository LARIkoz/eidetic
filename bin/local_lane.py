"""Settings of the experimental route to a model of your own (extraction and M3 judge).

  EIDETIC_SHARED_ROOT     folder that holds the `shared_api_cache` package and the
                          helper repositories; unset = this route does not work
  EIDETIC_LOCAL_URL       address of the model gateway (http://127.0.0.1:18080)
  EIDETIC_LOCAL_TOKEN     its token
  EIDETIC_SIGNAL_LOCAL, EIDETIC_M3_JUDGE_PROVIDER   "local" chooses the route

SHIMNACHI_LOCAL_URL, SHIMNACHI_LOCAL_TOKEN and the choice "shimnachi" are the earlier
names of the same settings and go on working. The route itself is still called
shimnachi/local in requests, logs and records: the gateway knows it by that name.
"""

import os

ROUTE = "shimnachi"
NAMES = ("local", ROUTE)


def shared_root():
    """The setting, also for a program started without the environment of the hooks."""
    if not os.environ.get("EIDETIC_SHARED_ROOT", "").strip():
        from maintenance_runner import memory_root
        try:
            with open(memory_root() / "local.env", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("EIDETIC_SHARED_ROOT="):
                        os.environ["EIDETIC_SHARED_ROOT"] = line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
    # never "": as an import path that would be the current directory
    return os.path.expanduser(os.environ.get("EIDETIC_SHARED_ROOT", "").strip() or "/nonexistent")


def use_names():
    """The client library reads the earlier names only."""
    for name in ("URL", "TOKEN"):
        given = os.environ.get("EIDETIC_LOCAL_" + name, "").strip()
        if given:
            os.environ["SHIMNACHI_LOCAL_" + name] = given
