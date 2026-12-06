"""Minimal .env loader (no external dependency).

Reads simple KEY=VALUE lines from a `.env` file sitting next to this module and
copies them into ``os.environ`` *without* overriding variables that are already
set in the real environment. Lines that are blank, start with ``#``, or have no
``=`` are ignored. Surrounding single/double quotes on the value are stripped.

Recognised keys (see ``.env.sample``):
    REOLINK_IP        camera IP, used when the IP argument is omitted
    REOLINK_USER      camera username (default: admin)
    REOLINK_PASSWORD  camera admin password, used when -p/--password is omitted
"""

import os
import stat
import sys

ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def load_env(path: str = ENV_PATH) -> None:
    """Populate os.environ from `path` if it exists (does not override existing)."""
    if not os.path.exists(path):
        return
    values = _parse(path)
    if values.get("REOLINK_PASSWORD") and os.name == "posix":
        mode = stat.S_IMODE(os.stat(path).st_mode)
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            print(
                f"WARNING: {path} holds a password but is accessible to other "
                f"users (mode {mode:04o}). Run: chmod 600 {path}",
                file=sys.stderr,
            )
    for key, val in values.items():
        os.environ.setdefault(key, val)


def _parse(path: str) -> dict[str, str]:
    """Return the KEY=VALUE pairs found in `path`."""
    values: dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key:
                values[key] = val
    return values
