"""Per-machine settings in a .env file next to app.py (sign-in's database, cookie options).

Updates are `git pull` and a service restart, so on every start the app adds the keys it
knows about to .env itself: only the missing ones, appended with a comment each, never
changing a value that's there. Values already in the environment (the systemd unit's
Environment= lines) win over the file.
"""

import logging
import os
import re
import stat

log = logging.getLogger("pa.envfile")

PATH = os.environ.get(
    "ENV_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
)

_KEY = re.compile(r"[A-Z][A-Z0-9_]*")

# (key, line written when missing, comment above it). A line starting "#" is a commented-out
# example: the key counts as present once the comment is there, so it's added only once.
KNOWN = (
    ("AUTH_DB_SCHEMA", "AUTH_DB_SCHEMA=shared",
     "Sign-in: the PostgreSQL schema holding the family's users and app_sessions tables "
     "(321Theater's). Empty turns sign-in off."),
    ("DATABASE_URL", "DATABASE_URL=",
     "Sign-in: the family database, e.g. postgresql://user:password@db-host:5432/family . "
     "Sign-in is on once this is filled in (and AUTH_DB_SCHEMA is set); empty = no login."),
    ("SESSION_COOKIE_SECURE", "# SESSION_COOKIE_SECURE=1",
     "Sign-in: uncomment to mark the session cookie Secure (HTTPS only), as the other apps do."),
    ("SESSION_COOKIE_DOMAIN", "# SESSION_COOKIE_DOMAIN=example.lan",
     "Sign-in: uncomment to share the session cookie across hosts under this domain."),
    ("APP_ACCESS_ENFORCE", "APP_ACCESS_ENFORCE=0",
     "Sign-in: 1 = 321Theater (Settings, Connected Apps) decides who may use this app and who is "
     "an administrator. 0 = the old rule decides and the log says who would be refused."),
    ("APP_URL", "# APP_URL=https://pa.example.lan:7100",
     "Sign-in: uncomment to show this app's address in 321Theater's list of apps."),
)


def parse(text: str) -> dict:
    """KEY=value lines; blank lines and # comments are skipped. Quotes around a value are removed."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not _KEY.fullmatch(key):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


def _mentioned(text: str) -> set:
    """Keys set or present as a commented-out example."""
    keys = set()
    for line in text.splitlines():
        line = line.strip().lstrip("#").strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        key = line.partition("=")[0].strip()
        if "=" in line and _KEY.fullmatch(key):
            keys.add(key)
    return keys


def ensure(path: str = None) -> list:
    """Append the known keys missing from .env (creating it, mode 600). Returns the keys added."""
    path = path or PATH
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        text = None
    have = _mentioned(text or "")
    missing = [(k, line, why) for k, line, why in KNOWN if k not in have]
    if missing:
        block = "".join(f"\n# {why}\n{line}\n" for _, line, why in missing)
        if text is None:
            block = "# Pawblic Address: per-machine settings. The app adds new keys here itself.\n" + block
        elif text and not text.endswith("\n"):
            block = "\n" + block
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(block)
        log.info("%s: added %s", path, ", ".join(k for k, _, _ in missing))
    try:
        if stat.S_IMODE(os.stat(path).st_mode) != 0o600:
            os.chmod(path, 0o600)  # it holds the database password
    except OSError as e:
        log.warning("%s: can't set mode 600 (%s)", path, e)
    return [k for k, _, _ in missing]


def load(path: str = None) -> dict:
    """Read .env into os.environ, without overriding what's already set. Returns the file's values."""
    path = path or PATH
    try:
        with open(path, "r", encoding="utf-8") as f:
            values = parse(f.read())
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as e:
        log.warning("%s is unreadable (%s); ignoring it", path, e)
        return {}
    for key, value in values.items():
        os.environ.setdefault(key, value)
    return values
