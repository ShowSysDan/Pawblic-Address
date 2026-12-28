"""Sign-in shared with the family of apps (321Theater, QSYSRadio, Leash, ...).

On when AUTH_DB_SCHEMA and DATABASE_URL are both set (.env or the environment); with
either empty Pawblic Address works as before, with no login.

Sessions live in "<schema>".app_sessions (the `session` cookie holds only a random id),
users are READ from "<schema>".users (321Theater owns writes), passwords are checked with
Werkzeug. Signing in here signs you in to the sister apps; signing out signs you out of all
of them. Nothing in the shared schema is ever created or altered here: if the tables are
missing or not granted, sign-in answers 503 and the log names the GRANT that's missing.

A session may have been made by a sister app, so PA never trusts its flags: it re-reads
the user and keeps its own verdict under the session key 'pawblic', refreshed every 5 min.

  sign in   allowed in (and no pending password change)
  view      everyone allowed in: the page, the announcement status, the latency link
  operate   allowed in and not is_readonly: record/announce, go live, stop announcements
  admin     settings and the syslog test

Who is allowed in, and who is an admin, depends on APP_ACCESS_ENFORCE (app_access.py):

  0 (default)  the old rule: is_app_user OR is_app_admin OR role 'admin'; admin is
               is_app_admin OR role 'admin'. The log says whom 321Theater would refuse.
  1            321Theater's answer for this app ("<schema>".app_access_check), asked at
               sign-in and on each request, remembered for 30 s in memory, never in the session.

The database being unreachable while sign-in is on refuses everything (503): fail closed.
Every wait has a timeout: connect 5 s, each statement 5 s.
"""

import importlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlsplit

from flask import g, has_app_context, request, session
from flask.sessions import SessionInterface, SessionMixin
from werkzeug.datastructures import CallbackDict
from werkzeug.security import check_password_hash

import events
from app_access import ENFORCE_KEY, AccessUnavailable, AppAccess, parse_enforce
from version import VERSION

log = logging.getLogger("pa.auth")

APP_KEY = "pawblic"                 # this app's own verdict in the shared session row
APP_NAME = "Pawblic Address"
REGISTRY_KEY = "pawblic-address"    # this app in 321Theater's list. Permanent: a new key has no users
DESCRIPTION = "Turns any phone's web browser into a paging mic for a Q-SYS system."
RECHECK_S = 300
WATCH_S = 20                        # enforce: how often a connected phone's access is asked again
LIFETIME = timedelta(hours=12)
LOGIN_LIMIT, LOGIN_WINDOW_S = 15, 60
CONNECT_TIMEOUT_S = 5
STATEMENT_TIMEOUT_MS = 5000
PIP_TIMEOUT_S = 180
PROBLEMS_RECHECK_S = 60
NO_SESSION_PATHS = ("/static/", "/api/health")

_SID_RE = re.compile(r"[A-Za-z0-9_-]{20,128}")
_SCHEMA_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")
_DBNAME_RE = re.compile(r"[A-Za-z0-9_.$-]{1,63}")
_QUERY_KEYS = {"sslmode", "sslrootcert", "sslcert", "sslkey", "target_session_attrs"}
_LABEL = re.compile(r"(?!-)[A-Za-z0-9-]{1,63}(?<!-)")
_DUMMY_HASH = "scrypt:32768:8:1$dummy$" + "0" * 64   # same work as a real check: no user enumeration
_USER_COLS = ("id", "username", "password_hash", "display_name", "role", "must_change_password",
              "is_readonly", "is_app_user", "is_app_admin")
SHARED_NEEDS = {"users": ("SELECT",), "app_sessions": ("SELECT", "INSERT", "UPDATE", "DELETE")}

SIGNIN_UNAVAILABLE = ("Sign-in is not available: Pawblic Address can't use the shared user "
                      "tables. An administrator should check the server log.")
DB_DOWN = "Sign-in is not available: the user database can't be reached. Try again in a moment."
NO_ACCESS = f"Your account does not have access to {APP_NAME}. Ask an administrator to enable it."
CHANGE_PASSWORD = f"You must change your password in 321Theater before using {APP_NAME}."


class Unavailable(RuntimeError):
    """Sign-in can't be checked; the request is refused with 503 (fail closed)."""


class DatabaseDown(Unavailable):
    pass


class SharedMissing(Unavailable):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)   # app_sessions holds naive UTC


# ---- Configuration -----------------------------------------------------------------------

def _schema(value: str) -> str:
    if not _SCHEMA_RE.fullmatch(value):
        raise ValueError("AUTH_DB_SCHEMA must be a plain schema name (letters, digits, _)")
    return value


def _database_url(value: str) -> str:
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("DATABASE_URL must not contain spaces or control characters")
    try:
        u = urlsplit(value)
        port = u.port
    except ValueError:
        raise ValueError("DATABASE_URL has a bad port")
    if u.scheme not in ("postgresql", "postgres"):
        raise ValueError("DATABASE_URL must start with postgresql://")
    host = u.hostname or ""
    labels = host.split(".")
    if not host or not (re.fullmatch(r"[0-9A-Fa-f:.]+", host) or all(_LABEL.fullmatch(x) for x in labels)):
        raise ValueError("DATABASE_URL needs a host name or IP address")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("DATABASE_URL has a bad port")
    if not _DBNAME_RE.fullmatch(u.path[1:] if u.path.startswith("/") else ""):
        raise ValueError("DATABASE_URL must name the database: postgresql://user:password@host:5432/dbname")
    if u.fragment:
        raise ValueError("DATABASE_URL must not have a #fragment")
    try:
        query = parse_qsl(u.query, keep_blank_values=True, strict_parsing=bool(u.query))
    except ValueError:
        raise ValueError("DATABASE_URL has a bad ?query")
    for k, v in query:
        if k not in _QUERY_KEYS or not re.fullmatch(r"[A-Za-z0-9_./-]*", v):
            raise ValueError(f"DATABASE_URL: option {k!r} isn't allowed here")
    return value


def _cookie_domain(value: str):
    if not value:
        return None
    host = value[1:] if value.startswith(".") else value
    if len(host) > 253 or not all(_LABEL.fullmatch(x) for x in host.split(".")):
        raise ValueError("SESSION_COOKIE_DOMAIN must be a domain name")
    return value


def config_from_env(env=None):
    """{url, schema, secure, domain}, or None when sign-in is off. ValueError when it's set but bad."""
    env = os.environ if env is None else env
    schema = (env.get("AUTH_DB_SCHEMA") or "").strip()
    url = (env.get("DATABASE_URL") or "").strip()
    if not schema or not url:
        return None
    return {
        "schema": _schema(schema),
        "url": _database_url(url),
        "secure": (env.get("SESSION_COOKIE_SECURE") or "").strip().lower() in ("1", "true", "yes"),
        "domain": _cookie_domain((env.get("SESSION_COOKIE_DOMAIN") or "").strip()),
    }


def describe_url(url: str) -> str:
    """host:port/db for the log, never the password."""
    u = urlsplit(url)
    return f"{u.hostname}:{u.port or 5432}{u.path}"


def load_driver(requirements: str):
    """Import psycopg2; after a plain `git pull` it may not be installed yet, so install
    requirements.txt into the running Python once (no shell, with a time limit)."""
    try:
        import psycopg2
        import psycopg2.errors  # noqa: F401
        return psycopg2
    except ImportError:
        pass
    log.warning("psycopg2 isn't installed: installing %s into %s (one time)", requirements,
                sys.prefix)
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet",
                            "--disable-pip-version-check", "-r", requirements],
                           capture_output=True, text=True, timeout=PIP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        events.emit("pip_install", level=logging.ERROR, result="timeout",
                    error=f"pip took longer than {PIP_TIMEOUT_S} s")
        return None
    except OSError as e:
        events.emit("pip_install", level=logging.ERROR, result="failed", error=str(e))
        return None
    if r.returncode != 0:
        events.emit("pip_install", level=logging.ERROR, result="failed", exit=r.returncode,
                    error=(r.stderr or r.stdout).strip()[-300:])
        return None
    importlib.invalidate_caches()
    try:
        import psycopg2
        import psycopg2.errors  # noqa: F401
    except ImportError as e:
        events.emit("pip_install", level=logging.ERROR, result="failed", exit=0,
                    error=f"installed, but psycopg2 still can't be imported: {e}")
        return None
    events.emit("pip_install", result="ok", exit=0)
    return psycopg2


# ---- The database ------------------------------------------------------------------------

class PgStore:
    """The shared tables, through psycopg2. One short connection per request, closed after it."""

    def __init__(self, url: str, schema: str, driver):
        self.url, self.pg = url, driver
        self.schema = _schema(schema)
        self.users = f'"{self.schema}".users'
        self.sessions = f'"{self.schema}".app_sessions'
        self._missing = (driver.errors.UndefinedTable, driver.errors.InsufficientPrivilege,
                         driver.errors.InvalidSchemaName)

    def _connect(self):
        try:
            return self.pg.connect(
                self.url, connect_timeout=CONNECT_TIMEOUT_S, application_name="pawblic-address",
                options=f"-c statement_timeout={STATEMENT_TIMEOUT_MS} "
                        f"-c lock_timeout={STATEMENT_TIMEOUT_MS}")
        except self.pg.Error as e:
            raise DatabaseDown(_first_line(e)) from None

    @contextmanager
    def _cursor(self):
        own = not has_app_context()
        conn = None if own else g.get("_pa_auth_db")
        if conn is None or conn.closed:
            conn = self._connect()
            if not own:
                g._pa_auth_db = conn
        try:
            with conn.cursor() as cur:
                yield cur
            conn.commit()
        except self._missing as e:
            _rollback(conn)
            raise SharedMissing(_first_line(e)) from None
        except (self.pg.OperationalError, self.pg.InterfaceError) as e:
            own = True   # broken or timed out: don't reuse it
            if has_app_context():
                g.pop("_pa_auth_db", None)
            raise DatabaseDown(_first_line(e)) from None
        except BaseException:
            _rollback(conn)
            raise
        finally:
            if own:
                try:
                    conn.close()
                except Exception:
                    pass

    def release(self):
        conn = g.pop("_pa_auth_db", None) if has_app_context() else None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def load_session(self, sid):
        with self._cursor() as cur:
            cur.execute(f"SELECT data, expires_at FROM {self.sessions} WHERE sid = %s", (sid,))
            return cur.fetchone()

    def delete_session(self, sid):
        with self._cursor() as cur:
            cur.execute(f"DELETE FROM {self.sessions} WHERE sid = %s", (sid,))

    def save_session(self, sid, user_id, data: str, now, expires):
        with self._cursor() as cur:
            cur.execute(f"""INSERT INTO {self.sessions} (sid, user_id, data, last_seen, expires_at)
                            VALUES (%s, %s, %s, %s, %s)
                            ON CONFLICT (sid) DO UPDATE SET user_id = EXCLUDED.user_id,
                                data = EXCLUDED.data, last_seen = EXCLUDED.last_seen,
                                expires_at = EXCLUDED.expires_at""",
                        (sid, user_id, data, now, expires))

    def user(self, field: str, value):
        if field not in ("id", "username"):
            raise ValueError(field)
        with self._cursor() as cur:
            cur.execute(f"SELECT {', '.join(_USER_COLS)} FROM {self.users} "
                        f"WHERE {field} = %s LIMIT 1", (value,))
            row = cur.fetchone()
        return dict(zip(_USER_COLS, row)) if row else None

    def problems(self) -> list:
        """What's missing in the shared schema for sign-in, as readable lines (with the GRANT)."""
        s = self.schema
        with self._cursor() as cur:
            cur.execute("SELECT current_user")
            role = cur.fetchone()[0]
            cur.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (s,))
            if not cur.fetchone():
                return [f'schema "{s}" does not exist (321Theater creates it; check AUTH_DB_SCHEMA)']
            cur.execute("SELECT has_schema_privilege(%s, %s, 'USAGE')", (role, s))
            if not cur.fetchone()[0]:
                return [f'no USAGE on schema "{s}": GRANT USAGE ON SCHEMA "{s}" TO "{role}";']
            problems = []
            for table, privileges in SHARED_NEEDS.items():
                cur.execute("SELECT 1 FROM pg_tables WHERE schemaname = %s AND tablename = %s",
                            (s, table))
                if not cur.fetchone():
                    problems.append(f'"{s}".{table} does not exist (321Theater creates it)')
                    continue
                missing = []
                for priv in privileges:
                    cur.execute("SELECT has_table_privilege(%s, %s, %s)", (role, f'"{s}".{table}', priv))
                    if not cur.fetchone()[0]:
                        missing.append(priv)
                if missing:
                    problems.append(f'GRANT {", ".join(missing)} ON "{s}".{table} TO "{role}";')
            return problems


def _first_line(exc) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0]


def _rollback(conn):
    try:
        conn.rollback()
    except Exception:
        pass


# ---- State -------------------------------------------------------------------------------

_store = None         # PgStore (or a test fake) while sign-in is on
_gate = None          # AppAccess: 321Theater's answer (None: the old rule alone)
_broken = None        # sign-in is configured but can't work (bad setting, no driver): refuse all
_on = False
_saved_interface = None
_problems = {"at": -1e9, "list": []}
_problems_lock = threading.Lock()


def enabled() -> bool:
    return _on


def enable(app, store=None, broken: str = None, secure: bool = False, domain=None,
           gate=None):
    """Turn sign-in on: `store` for the shared tables, or `broken` (why not) to refuse everything.
    `gate` asks 321Theater who may use this app."""
    global _store, _gate, _broken, _on, _saved_interface
    if not _on:
        _saved_interface = app.session_interface
    _store, _gate, _broken, _on = store, gate, broken, True
    _problems.update(at=-1e9, list=[])
    app.config.update(SESSION_COOKIE_NAME="session", SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_PATH="/",
                      SESSION_COOKIE_SECURE=bool(secure), SESSION_COOKIE_DOMAIN=domain or None,
                      PERMANENT_SESSION_LIFETIME=LIFETIME)
    # The only `session` cookie this app sets is the shared sid (no Flask signed cookie).
    app.session_interface = DBSessionInterface()


def disable(app):
    global _store, _gate, _broken, _on
    if _on and _saved_interface is not None:
        app.session_interface = _saved_interface
    _store, _gate, _broken, _on = None, None, None, False


def _access_event(event, **fields):
    """app_access.py's log lines, as events."""
    level = logging.WARNING
    if event == "access_mode":
        level = logging.INFO
    elif event in ("access_unavailable", "access_not_registered") and _gate and _gate.enforce:
        level = logging.ERROR
    events.emit(event, level=level, **fields)


def _make_gate(store, env) -> AppAccess:
    enforce, problem = parse_enforce(env.get(ENFORCE_KEY))
    if problem:
        log.warning("%s", problem)
    return AppAccess(store._connect, REGISTRY_KEY, APP_NAME, description=DESCRIPTION,
                     url=env.get("APP_URL"), version=VERSION, shared_schema=store.schema,
                     enforce=enforce, notify=_access_event)


def setup(app, requirements: str, env=None) -> str:
    """Read the config and turn sign-in on if it's set. Returns 'off', 'on' or 'broken'."""
    try:
        cfg = config_from_env(env)
    except ValueError as e:
        unavailable(f"invalid setting: {e}. Every request is refused until .env is fixed",
                    where="startup")
        enable(app, broken=SIGNIN_UNAVAILABLE)
        return "broken"
    if cfg is None:
        if not (env or os.environ).get("DATABASE_URL", "").strip():
            log.warning("sign-in is OFF: anyone who can reach the page can use it. Set "
                        "DATABASE_URL in .env (and AUTH_DB_SCHEMA) and restart to turn it on.")
        return "off"
    driver = load_driver(requirements)
    if driver is None:
        unavailable(f"psycopg2 can't be loaded; every request is refused. Run: {sys.executable} "
                    f"-m pip install -r {requirements}, then restart", where="startup")
        enable(app, broken=SIGNIN_UNAVAILABLE, secure=cfg["secure"], domain=cfg["domain"])
        return "broken"
    store = PgStore(cfg["url"], cfg["schema"], driver)
    enable(app, store, secure=cfg["secure"], domain=cfg["domain"],
           gate=_make_gate(store, os.environ if env is None else env))
    log.info("sign-in is ON: users from %s, schema %s", describe_url(cfg["url"]), cfg["schema"])
    try:
        shared_problems(where="startup")
    except Unavailable as e:
        unavailable(f"the user database can't be reached yet ({e}); requests get 503 until it can",
                    where="startup")
    _gate.start()   # puts the app in 321Theater's list; never stops the start
    return "on"


_unavailable_logged = {}
UNAVAILABLE_EVERY_S = 60


def unavailable(reason: str, where: str = "request", client=None):
    """Emit auth_unavailable: always at startup, then at most once a minute per reason."""
    t = time.monotonic()
    with _problems_lock:
        if where != "startup" and t - _unavailable_logged.get(reason, -1e9) < UNAVAILABLE_EVERY_S:
            return
        if len(_unavailable_logged) > 100:
            _unavailable_logged.clear()
        _unavailable_logged[reason] = t
    events.emit("auth_unavailable", level=logging.ERROR, reason=reason, where=where, client=client)


def release():
    """Close this request's database connection now (a WebSocket mustn't hold one open)."""
    if _store is not None and hasattr(_store, "release"):
        _store.release()


def shared_problems(where: str = "request") -> list:
    """Missing tables or grants in the shared schema (checked at most once a minute)."""
    with _problems_lock:
        if time.monotonic() - _problems["at"] < PROBLEMS_RECHECK_S:
            return _problems["list"]
    found = _store.problems()
    if found:
        unavailable("shared tables missing or not granted: " + "; ".join(found), where=where)
    with _problems_lock:
        _problems.update(at=time.monotonic(), list=found)
    return found


def _shared_failed(exc):
    unavailable(f"shared tables missing or not granted ({exc})")
    with _problems_lock:
        _problems["at"] = -1e9    # re-check, and log the GRANT, on the next sign-in
    return SharedMissing(SIGNIN_UNAVAILABLE)


# ---- Server-side sessions in <schema>.app_sessions ----------------------------------------

class DBSession(CallbackDict, SessionMixin):
    def __init__(self, initial=None, sid=None, new=False, skip=False, problem=None):
        def on_update(s):
            s.modified = True
        CallbackDict.__init__(self, initial, on_update)
        self.sid, self.new, self.modified = sid, new, False
        self.skip = skip
        self.problem = problem       # Unavailable: why this request can't be checked


class DBSessionInterface(SessionInterface):
    def open_session(self, app, req):
        if req.path.startswith(NO_SESSION_PATHS):
            return DBSession(skip=True)
        if _broken:
            unavailable("sign-in is configured but can't work; see the startup log")
            return DBSession(skip=True, problem=Unavailable(_broken))
        sid = req.cookies.get(app.config["SESSION_COOKIE_NAME"])
        if not sid or not _SID_RE.fullmatch(sid):
            return DBSession(sid=secrets.token_urlsafe(32), new=True)
        try:
            row = _store.load_session(sid)
            if row and row[1] < utcnow():
                _store.delete_session(sid)     # expired: gone, and treated as no session
                row = None
        except SharedMissing as e:
            return DBSession(skip=True, problem=_shared_failed(e))
        except Unavailable as e:
            unavailable(f"user database unreachable ({e})")
            return DBSession(skip=True, problem=DatabaseDown(DB_DOWN))
        if not row:   # never adopt an unknown client-supplied sid (session fixation)
            return DBSession(sid=secrets.token_urlsafe(32), new=True)
        try:
            data = json.loads(row[0] or "{}")
        except ValueError:
            data = {}
        return DBSession(data if isinstance(data, dict) else {}, sid=sid)

    def save_session(self, app, sess, response):
        if sess is None or getattr(sess, "skip", True):
            return
        domain, path = self.get_cookie_domain(app), self.get_cookie_path(app)
        name = app.config["SESSION_COOKIE_NAME"]
        try:
            if not sess:
                if sess.modified:   # cleared (logout): drop the shared row and the cookie
                    _store.delete_session(sess.sid)
                    response.delete_cookie(name, domain=domain, path=path,
                                           secure=self.get_cookie_secure(app),
                                           samesite=self.get_cookie_samesite(app), httponly=True)
                return
            if not sess.modified and not sess.new:
                return
            now = utcnow()
            expires = now + app.permanent_session_lifetime    # slid forward on every save
            _store.save_session(sess.sid, sess.get("user_id"), json.dumps(dict(sess), default=str),
                                now, expires)
        except SharedMissing as e:
            _shared_failed(e)
            return
        except Unavailable as e:
            unavailable(f"session not saved: user database unreachable ({e})")
            return
        finally:
            release()
        response.set_cookie(name, sess.sid, expires=expires, httponly=True, domain=domain,
                            path=path, secure=self.get_cookie_secure(app),
                            samesite=self.get_cookie_samesite(app))


# ---- Users and PA's own verdict -----------------------------------------------------------

def _get_user(field, value):
    try:
        return _store.user(field, value)
    except SharedMissing as e:
        raise _shared_failed(e)


def verdict(u: dict) -> dict:
    """The old rule's answer, kept in the session. See _decide() for who has the last word."""
    allowed = bool(u.get("is_app_user") or u.get("is_app_admin") or u.get("role") == "admin")
    deny = None
    if not allowed:
        deny = NO_ACCESS
    elif u.get("must_change_password"):
        deny = CHANGE_PASSWORD
    return {"uid": u["id"], "at": time.time(), "deny": deny,
            "name": u.get("display_name") or u["username"],
            "operate": allowed and not u.get("is_readonly"),
            "readonly": bool(u.get("is_readonly")),
            "admin": bool(u.get("is_app_admin") or u.get("role") == "admin")}


def _decide(v: dict, uid, username, fresh: bool = False) -> tuple:
    """(deny, admin, operate) for a user with the old rule's verdict `v`. With
    APP_ACCESS_ENFORCE=1 321Theater's answer replaces the old rule's, and only is_readonly is
    kept from `v`. Raises Unavailable when it gives none. Never store the result in the session."""
    deny, admin, operate = v["deny"], bool(v["admin"]), bool(v["operate"])
    if _gate is None or (deny and not _gate.enforce):
        return deny, admin, operate
    try:
        answer = _gate.decide(uid, username, old_admin=admin, fresh=fresh)
    except AccessUnavailable as e:   # already logged as access_unavailable
        if isinstance(e.__cause__, DatabaseDown):
            raise DatabaseDown(DB_DOWN) from None
        raise SharedMissing(SIGNIN_UNAVAILABLE) from None
    if answer is None:
        return deny, admin, operate
    deny = None
    if not answer.allowed:
        deny = CHANGE_PASSWORD if answer.reason == "must_change_password" else NO_ACCESS
    return deny, answer.is_admin, not v["readonly"]


def current_user():
    """The signed-in user with PA's permissions, or None. Raises Unavailable (fail closed)."""
    if not _on:
        return None
    if "_pa_user" in g:
        return g._pa_user
    problem = getattr(session, "problem", None)
    if problem is not None:
        raise problem
    user = None
    uid = session.get("user_id")
    if uid is not None:
        v = session.get(APP_KEY)
        if (not isinstance(v, dict) or v.get("uid") != uid
                or not isinstance(v.get("at"), (int, float)) or time.time() - v["at"] > RECHECK_S
                or (_gate is not None and _gate.enforce and "readonly" not in v)):   # from before 0.10
            try:
                u = _get_user("id", uid) if isinstance(uid, int) and not isinstance(uid, bool) else None
            except DatabaseDown as e:
                unavailable(f"user database unreachable ({e})")
                raise DatabaseDown(DB_DOWN)
            if u is None:          # account deleted: the shared session is void everywhere
                session.clear()
                v = None
            else:
                v = session[APP_KEY] = verdict(u)
        if v is not None:
            deny, admin, operate = _decide(v, uid, session.get("username"))
            user = {"user_id": uid, "username": session.get("username"), "name": v["name"],
                    "deny": deny, "operate": operate and not deny, "admin": admin and not deny}
    g._pa_user = user
    return user


class PhoneWatch:
    """Asks 321Theater again, every WATCH_S, about somebody whose audio WebSocket is open.
    The question runs in its own thread, so the WebSocket thread never waits for it."""

    def __init__(self, uid, username):
        self.uid, self.username, self.gate = uid, username, _gate
        self.refused = None        # why this phone must go, or None
        self.unknown = False       # the last question got no answer: nobody new goes live
        self._next = time.monotonic() + WATCH_S
        self._thread = None

    def poll(self):
        if time.monotonic() < self._next or (self._thread and self._thread.is_alive()):
            return
        self._next = time.monotonic() + WATCH_S
        self._thread = threading.Thread(target=self._ask, name="phone-access", daemon=True)
        self._thread.start()

    def _ask(self):
        try:
            answer = self.gate.decide(self.uid, self.username, fresh=True)
        except AccessUnavailable:        # already logged as access_unavailable
            self.unknown = True
            return
        self.unknown = False
        if not answer.allowed:
            self.refused = CHANGE_PASSWORD if answer.reason == "must_change_password" else NO_ACCESS


def watch_phone():
    """A PhoneWatch for this request's user; None when 321Theater doesn't decide."""
    u = current_user()
    return PhoneWatch(u["user_id"], u["username"]) if u and _gate and _gate.enforce else None


_attempts, _attempts_lock = {}, threading.Lock()


def _rate_limited(ip) -> bool:
    t = time.monotonic()
    with _attempts_lock:
        if len(_attempts) > 5000:
            _attempts.clear()
        recent = [x for x in _attempts.get(ip, []) if t - x < LOGIN_WINDOW_S] + [t]
        _attempts[ip] = recent
        return len(recent) > LOGIN_LIMIT


def attempt_login(username: str, password: str):
    """(ok, message, reason). On success the session holds the user, under a new sid."""
    if _rate_limited(request.remote_addr or "-"):
        return False, "Too many sign-in attempts. Wait a minute and try again.", "rate limited"
    problem = getattr(session, "problem", None)
    if problem is not None:
        return False, str(problem), "unavailable"
    try:
        if shared_problems():
            return False, SIGNIN_UNAVAILABLE, "unavailable"
        user = _get_user("username", username) if username else None
    except DatabaseDown as e:
        unavailable(f"user database unreachable ({e})")
        return False, DB_DOWN, "unavailable"
    except Unavailable as e:
        return False, str(e), "unavailable"
    ok = check_password_hash(user["password_hash"] if user else _DUMMY_HASH, password) and user is not None
    if not ok:
        return False, "Invalid username or password.", "bad password"
    v = verdict(user)
    try:
        deny = _decide(v, user["id"], user["username"], fresh=True)[0]
    except Unavailable as e:
        return False, str(e), "unavailable"
    if deny:
        return False, deny, "no access" if deny == NO_ACCESS else "must change password"
    session.clear()                                   # fresh sid: session-fixation defence
    session.sid, session.new = secrets.token_urlsafe(32), True
    session.update(user_id=user["id"], username=user["username"], display_name=v["name"],
                   user_role=user["role"], role=user["role"],     # both: the family reads either
                   is_readonly=bool(user.get("is_readonly")), is_app_user=bool(user.get("is_app_user")),
                   is_app_admin=bool(user.get("is_app_admin")), _role_checked_at=time.time())
    session[APP_KEY] = v
    session.permanent = True
    g.pop("_pa_user", None)
    return True, "", ""


def logout() -> str:
    """Drop the shared row and the cookie (signs out of every family app). Returns the username."""
    name = session.get("username") if _on else None
    if _on and getattr(session, "problem", None) is None:
        session.clear()
        session.modified = True
    return name or ""


def safe_next(value) -> str:
    value = value or ""
    if not value.startswith("/") or value.startswith("//") or "\\" in value \
            or any(ord(c) < 32 for c in value):
        return "/"
    return value
