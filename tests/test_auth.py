"""Family sign-in (auth.py), the .env file (envfile.py), and the routes they protect.

Most tests use FakeStore, an in-memory stand-in for the shared tables, so they need no
PostgreSQL. The last few run against a real one (PA_TEST_DATABASE_URL, by default the
sandbox's family database) and are skipped when it can't be reached.
"""

import json
import logging
import os
import secrets
import stat
import subprocess
import threading
import time
from datetime import timedelta

import pytest
import simple_websocket
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

import app as pa
import auth
import envfile
from test_app_access import DB
from test_app import core, server, connect, recv, send, go_live, wait_for, wait_line_free  # noqa: F401

_HASH = {pw: generate_password_hash(pw, method="pbkdf2:sha256:1000") for pw in
         ("alice-pw", "bob-pw", "ro-pw", "nope-pw", "chg-pw")}


def _user(uid, name, role="user", app_user=0, app_admin=0, ro=0, chg=0):
    return {"id": uid, "username": name, "password_hash": _HASH[f"{name}-pw"],
            "display_name": name.title(), "role": role, "must_change_password": chg,
            "is_readonly": ro, "is_app_user": app_user, "is_app_admin": app_admin}


class FakeStore:
    """The shared users / app_sessions tables, in memory."""

    def __init__(self):
        self.users = {u["id"]: u for u in (
            _user(1, "alice", "admin", 1, 1), _user(2, "bob", app_user=1),
            _user(3, "ro", app_user=1, ro=1), _user(4, "nope"), _user(5, "chg", app_user=1, chg=1))}
        self.sessions = {}
        self.down = False
        self.missing = []
        self.lock = threading.Lock()

    def _check(self):
        if self.down:
            raise auth.DatabaseDown("connection refused")

    def load_session(self, sid):
        self._check()
        with self.lock:
            row = self.sessions.get(sid)
            return (row["data"], row["expires_at"]) if row else None

    def delete_session(self, sid):
        self._check()
        with self.lock:
            self.sessions.pop(sid, None)

    def save_session(self, sid, user_id, data, now, expires):
        self._check()
        with self.lock:
            self.sessions[sid] = {"user_id": user_id, "data": data, "last_seen": now,
                                  "expires_at": expires}

    def user(self, field, value):
        self._check()
        for u in self.users.values():
            if u[field] == value:
                return dict(u)
        return None

    def problems(self):
        self._check()
        return list(self.missing)

    def data(self, sid):
        return json.loads(self.sessions[sid]["data"])


@pytest.fixture(autouse=True)
def _clean():
    auth._attempts.clear()
    auth._unavailable_logged.clear()
    yield
    auth.disable(pa.app)


@pytest.fixture
def store():
    s = FakeStore()
    auth.enable(pa.app, s)
    return s


@pytest.fixture
def client():
    return pa.app.test_client()


@pytest.fixture
def evts(caplog):
    caplog.set_level(logging.INFO, logger="pa.events")

    def found(name):
        return [r.getMessage() for r in caplog.records
                if r.name == "pa.events" and getattr(r, "event", None) == name]
    return found


def login(client, user, pw=None, nxt=None, **kw):
    data = {"username": user, "password": pw or f"{user}-pw"}
    if nxt is not None:
        data["next"] = nxt
    return client.post("/login", data=data, **kw)


def sid_of(client):
    c = client.get_cookie("session")
    return c.value if c else None


# ---- .env -----------------------------------------------------------------------------

def test_env_file_created_with_every_key_mode_600(tmp_path):
    path = tmp_path / ".env"
    added = envfile.ensure(str(path))
    assert added == ["AUTH_DB_SCHEMA", "DATABASE_URL", "SESSION_COOKIE_SECURE", "SESSION_COOKIE_DOMAIN",
                     "APP_ACCESS_ENFORCE", "APP_URL"]
    text = path.read_text()
    assert "\nAUTH_DB_SCHEMA=shared\n" in text and "\nDATABASE_URL=\n" in text
    assert "\n# SESSION_COOKIE_SECURE=1\n" in text and "\n# SESSION_COOKIE_DOMAIN=" in text
    assert "postgresql://" in text  # the example is in the comment
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert envfile.parse(text) == {"AUTH_DB_SCHEMA": "shared", "DATABASE_URL": "",
                                    "APP_ACCESS_ENFORCE": "0"}


def test_env_file_only_appends_missing_keys(tmp_path):
    path = tmp_path / ".env"
    path.write_text("DATABASE_URL='postgresql://u:p@db:5432/family'\nPORT=8443")
    os.chmod(path, 0o644)
    assert envfile.ensure(str(path)) == ["AUTH_DB_SCHEMA", "SESSION_COOKIE_SECURE",
                                         "SESSION_COOKIE_DOMAIN", "APP_ACCESS_ENFORCE", "APP_URL"]
    text = path.read_text()
    assert text.startswith("DATABASE_URL='postgresql://u:p@db:5432/family'\nPORT=8443\n")
    assert envfile.parse(text)["DATABASE_URL"] == "postgresql://u:p@db:5432/family"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert envfile.ensure(str(path)) == []          # idempotent
    assert path.read_text() == text


def test_env_file_never_overrides_the_environment(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("PORT=1\nPA_TEST_ONLY_KEY=from-file\n")
    monkeypatch.setenv("PORT", "7100")
    monkeypatch.delenv("PA_TEST_ONLY_KEY", raising=False)
    envfile.load(str(path))
    assert os.environ["PORT"] == "7100"
    assert os.environ.pop("PA_TEST_ONLY_KEY") == "from-file"


# ---- Configuration -------------------------------------------------------------------

def test_config_off_unless_both_set():
    assert auth.config_from_env({}) is None
    assert auth.config_from_env({"AUTH_DB_SCHEMA": "shared", "DATABASE_URL": ""}) is None
    assert auth.config_from_env({"AUTH_DB_SCHEMA": "", "DATABASE_URL": "postgresql://a@h/db"}) is None
    cfg = auth.config_from_env({"AUTH_DB_SCHEMA": "shared",
                                "DATABASE_URL": "postgresql://app:app@localhost:5432/family?sslmode=require",
                                "SESSION_COOKIE_SECURE": "1", "SESSION_COOKIE_DOMAIN": ".venue.lan"})
    assert cfg == {"schema": "shared", "url": "postgresql://app:app@localhost:5432/family?sslmode=require",
                   "secure": True, "domain": ".venue.lan"}
    assert auth.describe_url(cfg["url"]) == "localhost:5432/family"  # no password in the log


@pytest.mark.parametrize("env", [
    {"AUTH_DB_SCHEMA": 'shared"; DROP', "DATABASE_URL": "postgresql://h/db"},
    {"AUTH_DB_SCHEMA": "1shared", "DATABASE_URL": "postgresql://h/db"},
    {"AUTH_DB_SCHEMA": "shared", "DATABASE_URL": "mysql://h/db"},
    {"AUTH_DB_SCHEMA": "shared", "DATABASE_URL": "postgresql://h/"},
    {"AUTH_DB_SCHEMA": "shared", "DATABASE_URL": "postgresql://h:99999/db"},
    {"AUTH_DB_SCHEMA": "shared", "DATABASE_URL": "postgresql://h/db name"},
    {"AUTH_DB_SCHEMA": "shared", "DATABASE_URL": "postgresql://h/db?options=-c%20x"},
    {"AUTH_DB_SCHEMA": "shared", "DATABASE_URL": "postgresql://h/db",
     "SESSION_COOKIE_DOMAIN": "bad domain"},
])
def test_bad_config_is_refused(env):
    with pytest.raises(ValueError):
        auth.config_from_env(env)


def test_setup_off_keeps_todays_behaviour(client, caplog):
    assert auth.setup(pa.app, "requirements.txt", env={"AUTH_DB_SCHEMA": "shared",
                                                       "DATABASE_URL": ""}) == "off"
    assert "sign-in is OFF" in caplog.text
    assert client.get("/").status_code == 200
    assert client.get("/api/settings").status_code == 200
    assert client.get("/login").status_code == 302
    assert client.get("/api/me").get_json()["auth"] is False
    assert client.get_cookie("session") is None


def test_setup_with_bad_config_fails_closed(client, evts):
    assert auth.setup(pa.app, "requirements.txt", env={"AUTH_DB_SCHEMA": "shared",
                                                       "DATABASE_URL": "nonsense"}) == "broken"
    assert "where=startup" in evts("auth_unavailable")[0]
    assert client.get("/").status_code == 503
    assert client.get("/api/settings").status_code == 503
    assert client.get("/api/health").status_code == 200


def test_missing_driver_is_installed_with_pip(monkeypatch, evts):
    import builtins
    real_import = builtins.__import__
    calls = []

    def no_psycopg2(name, *a, **k):
        if name.startswith("psycopg2"):
            raise ImportError("no psycopg2")
        return real_import(name, *a, **k)

    def fake_run(args, **kw):
        calls.append((args, kw))
        return subprocess.CompletedProcess(args, 1, "", "network down")

    monkeypatch.setattr(builtins, "__import__", no_psycopg2)
    monkeypatch.setattr(auth.subprocess, "run", fake_run)
    assert auth.load_driver("/app/requirements.txt") is None
    args, kw = calls[0]
    assert isinstance(args, list) and args[1:5] == ["-m", "pip", "install", "--quiet"]
    assert args[-2:] == ["-r", "/app/requirements.txt"]
    assert kw["timeout"] == auth.PIP_TIMEOUT_S and "shell" not in kw
    assert "result=failed" in evts("pip_install")[0] and "network down" in evts("pip_install")[0]


# ---- Signing in ----------------------------------------------------------------------

def test_signed_out_page_goes_to_login(store, client):
    r = client.get("/")
    assert r.status_code == 302 and r.headers["Location"] == "/login?next=/"
    page = client.get("/login?next=/")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "Same account as 321Theater and the other apps." in html
    assert "/static/logo.svg" in html and "--brand: #f4b740" in html
    assert "width=device-width" in html
    assert "form-action 'self'" in page.headers["Content-Security-Policy"]
    assert client.get_cookie("session") is None   # nothing stored for anonymous visitors
    assert store.sessions == {}


def test_signed_out_api_and_health(store, client, evts):
    r = client.get("/api/settings")
    assert r.status_code == 401 and r.get_json() == {"error": "sign in required"}
    assert client.post("/api/announce/stop").status_code == 401
    assert client.get("/api/announce").status_code == 401
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/health").status_code == 200
    assert "reason=\"sign in required\"" in evts("auth_refused")[0]


def test_login_stores_the_family_session(store, client, evts):
    r = login(client, "alice", nxt="/")
    assert r.status_code == 302 and r.headers["Location"] == "/"
    sid = sid_of(client)
    assert auth._SID_RE.fullmatch(sid)
    cookie = r.headers["Set-Cookie"]
    assert cookie.startswith(f"session={sid};") and "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie and "Path=/" in cookie and "Secure" not in cookie
    row = store.sessions[sid]
    assert row["user_id"] == 1
    assert timedelta(hours=11, minutes=59) < row["expires_at"] - auth.utcnow() <= timedelta(hours=12)
    data = store.data(sid)
    for key, value in {"user_id": 1, "username": "alice", "display_name": "Alice", "role": "admin",
                       "user_role": "admin", "is_readonly": False, "is_app_user": True,
                       "is_app_admin": True}.items():
        assert data[key] == value
    assert isinstance(data["_role_checked_at"], float)
    assert data["pawblic"]["uid"] == 1 and data["pawblic"]["admin"] is True
    assert "user=alice" in evts("login")[0] and "client=127.0.0.1" in evts("login")[0]
    page = client.get("/").get_data(as_text=True)
    assert "Signed in as <strong>Alice</strong>" in page and 'href="/logout"' in page
    assert 'data-auth="1" data-operate="1" data-admin="1"' in page
    assert client.get("/login").status_code == 302       # already signed in


def test_wrong_password_and_unknown_user_look_the_same(store, client, evts):
    a = login(client, "alice", "wrong")
    b = login(client, "nobody", "wrong")
    assert a.status_code == b.status_code == 401
    assert "Invalid username or password." in a.get_data(as_text=True)
    assert "Invalid username or password." in b.get_data(as_text=True)
    assert store.sessions == {} and sid_of(client) is None
    failed = evts("login_failed")
    assert len(failed) == 2 and "user=alice" in failed[0] and "wrong" not in failed[0].split("reason=")[0]
    assert "alice-pw" not in " ".join(failed)


@pytest.mark.parametrize("user, text, reason", [
    ("nope", "does not have access to Pawblic Address", "no access"),
    ("chg", "must change your password in 321Theater", "must change password"),
])
def test_login_refused(store, client, evts, user, text, reason):
    r = login(client, user)
    assert r.status_code == 403 and text in r.get_data(as_text=True)
    assert store.sessions == {}
    assert f'reason="{reason}"' in evts("login_refused")[0]


def test_login_rate_limited(store, client, evts):
    for _ in range(auth.LOGIN_LIMIT):
        assert login(client, "alice", "wrong").status_code == 401
    r = login(client, "alice")
    assert r.status_code == 429 and "Too many" in r.get_data(as_text=True)
    assert "user=alice" in evts("login_rate_limited")[0]


def test_login_from_another_site_is_refused(store, client, evts):
    r = login(client, "alice", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and store.sessions == {}
    assert "another site" in evts("login_failed")[0]


@pytest.mark.parametrize("nxt, where", [("/", "/"), ("//evil.example/x", "/"),
                                        ("https://evil.example", "/"), ("/\\evil", "/")])
def test_next_stays_on_this_site(store, client, nxt, where):
    assert login(client, "bob", nxt=nxt).headers["Location"] == where


def test_unknown_sid_is_not_adopted(store, client):
    planted = secrets.token_urlsafe(32)
    client.set_cookie("session", planted)
    assert client.get("/api/me").status_code == 401
    login(client, "bob")
    assert sid_of(client) != planted and planted not in store.sessions


def test_login_mints_a_new_sid(store, client):
    login(client, "bob")
    first = sid_of(client)
    login(client, "alice")
    assert sid_of(client) != first


def test_session_made_by_a_sister_app_is_adopted(store, client):
    sid = secrets.token_urlsafe(32)
    now = auth.utcnow()
    store.save_session(sid, 2, json.dumps({"user_id": 2, "username": "bob", "kennel": {"x": 1},
                                           "is_app_admin": True}), now, now + timedelta(hours=1))
    client.set_cookie("session", sid)
    me = client.get("/api/me").get_json()
    assert me == {"auth": True, "user": "Bob", "username": "bob", "operate": True, "admin": False}
    data = store.data(sid)
    assert data["kennel"] == {"x": 1} and data["pawblic"]["uid"] == 2   # other apps' keys kept
    assert client.get("/api/settings").status_code == 403   # its is_app_admin isn't trusted


def test_verdict_for_another_uid_is_rechecked(store, client):
    sid = secrets.token_urlsafe(32)
    now = auth.utcnow()
    forged = {"uid": 1, "at": 9e12, "deny": None, "name": "x", "operate": True, "admin": True}
    store.save_session(sid, 3, json.dumps({"user_id": 3, "username": "ro", "pawblic": forged}),
                       now, now + timedelta(hours=1))
    client.set_cookie("session", sid)
    assert client.get("/api/me").get_json()["admin"] is False


def test_stale_verdict_is_rechecked(store, client, monkeypatch):
    login(client, "bob")
    store.users[2]["is_app_user"] = 0
    assert client.get("/api/me").status_code == 200        # cached for 5 minutes
    real = auth.time.time
    monkeypatch.setattr(auth.time, "time", lambda: real() + auth.RECHECK_S + 1)
    r = client.get("/api/me")
    assert r.status_code == 403 and "does not have access" in r.get_json()["error"]
    page = client.get("/")
    assert page.status_code == 403 and 'href="/logout"' in page.get_data(as_text=True)


def test_deleted_user_is_signed_out(store, client, monkeypatch):
    login(client, "bob")
    sid = sid_of(client)
    del store.users[2]
    real = auth.time.time
    monkeypatch.setattr(auth.time, "time", lambda: real() + auth.RECHECK_S + 1)
    assert client.get("/api/me").status_code == 401
    assert sid not in store.sessions


def test_expired_session_is_deleted(store, client):
    sid = secrets.token_urlsafe(32)
    old = auth.utcnow() - timedelta(hours=13)
    store.save_session(sid, 2, json.dumps({"user_id": 2, "username": "bob"}), old,
                       old + timedelta(hours=12))
    client.set_cookie("session", sid)
    assert client.get("/api/me").status_code == 401
    assert sid not in store.sessions


def test_logout_deletes_the_row_and_cookie(store, client, evts):
    login(client, "bob")
    sid = sid_of(client)
    r = client.get("/logout")
    assert r.status_code == 302 and r.headers["Location"] == "/login"
    assert sid not in store.sessions and sid_of(client) is None
    assert "user=bob" in evts("logout")[0]
    assert client.get("/api/me").status_code == 401


def test_post_logout_from_another_site_is_refused(store, client):
    login(client, "bob")
    sid = sid_of(client)
    assert client.post("/logout", headers={"Origin": "https://evil.example"}).status_code == 403
    assert sid in store.sessions


def test_cookie_options(client):
    auth.enable(pa.app, FakeStore(), secure=True, domain="venue.lan")
    r = login(client, "bob")
    cookie = r.headers["Set-Cookie"]
    assert "Secure" in cookie and "Domain=venue.lan" in cookie


# ---- Who may do what -----------------------------------------------------------------

def test_read_only_user_can_watch_but_not_page(store, client, evts):
    login(client, "ro")
    page = client.get("/").get_data(as_text=True)
    assert 'data-operate="0" data-admin="0"' in page and "(view only)" in page
    assert client.get("/api/announce").status_code == 200
    r = client.post("/api/announce", data=b"\0" * 48000, content_type="application/octet-stream")
    assert r.status_code == 403 and "read-only" in r.get_json()["error"]
    assert client.post("/api/announce/stop").status_code == 403
    assert client.get("/api/settings").status_code == 403
    assert client.post("/api/settings", json={"port": 5000}).status_code == 403
    assert client.post("/api/syslog/test").status_code == 403
    assert 'reason=read-only' in evts("auth_refused")[0] and "user=ro" in evts("auth_refused")[0]


def test_user_can_page_but_not_change_settings(store, client):
    login(client, "bob")
    page = client.get("/").get_data(as_text=True)
    assert 'data-operate="1" data-admin="0"' in page
    assert 'id="tabSettings" role="tab" hidden' in page
    r = client.post("/api/announce", data=b"\0" * 48000, content_type="application/octet-stream")
    assert r.status_code == 409   # past the sign-in check; no destination saved yet
    assert client.post("/api/announce/stop").status_code == 200
    r = client.get("/api/settings")
    assert r.status_code == 403 and "administrators" in r.get_json()["error"]
    assert client.post("/api/syslog/test").status_code == 403


def test_admin_can_change_settings(store, client, evts):
    login(client, "alice")
    assert client.get("/api/settings").status_code == 200
    assert client.post("/api/settings", json={"max_talk_min": 2}).status_code == 200
    assert "user=alice" in evts("settings_changed")[0]


# ---- Fail closed ---------------------------------------------------------------------

def test_database_down_fails_closed(store, client, evts):
    login(client, "alice")
    store.down = True
    r = client.get("/")
    assert r.status_code == 503 and "can&#39;t be reached" in r.get_data(as_text=True)
    assert client.get("/api/settings").status_code == 503
    assert client.get("/api/health").status_code == 200
    assert client.get("/login").status_code == 503
    assert evts("auth_unavailable")


def test_database_down_at_sign_in(client, evts):
    s = FakeStore()
    auth.enable(pa.app, s)
    s.down = True
    r = login(client, "alice")
    assert r.status_code == 503 and sid_of(client) is None


def test_missing_shared_tables_refuse_sign_in(store, client, evts):
    store.missing = ['GRANT SELECT ON "shared".users TO "app";']
    r = client.get("/login")
    assert r.status_code == 503 and "can&#39;t use the shared user tables" in r.get_data(as_text=True)
    assert login(client, "alice").status_code == 503
    assert "GRANT SELECT" in evts("auth_unavailable")[0]


# ---- 321Theater's answer (APP_ACCESS_ENFORCE) -------------------------------------------

NO, USER, ADMIN = (0, 0, "no_access", 0), (1, 0, "ok", 0), (1, 1, "ok", 0)


def _gated(enforce, **rows):
    """Sign-in on with a gate; `rows` is 321Theater's answer by username."""
    s, db = FakeStore(), DB()
    ids = {u["username"]: uid for uid, u in s.users.items()}
    db.rows = {ids[name]: row for name, row in rows.items()}
    gate = auth.AppAccess(db.connect, auth.REGISTRY_KEY, auth.APP_NAME, enforce=enforce,
                          notify=auth._access_event)
    auth.enable(pa.app, s, gate=gate)
    gate.start()
    return s, db, gate


def test_observe_changes_nothing_but_the_log(client, evts):
    _gated(False, alice=USER, bob=NO)
    assert login(client, "alice").status_code == 302
    assert client.get("/api/settings").status_code == 200      # the old rule: still an admin
    assert "reason=not_app_admin" in evts("access_would_lose_admin")[0]
    assert login(client, "bob").status_code == 302
    assert client.get("/api/me").status_code == 200
    assert evts("access_would_refuse") == ["event=access_would_refuse user=bob uid=2 reason=no_access"]
    assert login(client, "nope").status_code == 403 and not evts("access_refused")


def test_observe_with_no_answer_keeps_signing_in(client, evts):
    _, db, _ = _gated(False)
    db.down = True
    assert login(client, "bob").status_code == 302
    assert client.get("/").status_code == 200
    assert len(evts("access_unavailable")) == 1


def test_enforce_at_sign_in(client, evts):
    s, db, _ = _gated(True, alice=NO, bob=ADMIN, ro=ADMIN, chg=(1, 1, "ok", 1))
    r = login(client, "alice")                                 # role admin alone isn't enough
    assert r.status_code == 403 and "does not have access" in r.get_data(as_text=True)
    assert "user=alice uid=1 reason=no_access" in evts("access_refused")[0]
    r = login(client, "chg")
    assert r.status_code == 403 and "change your password in 321Theater" in r.get_data(as_text=True)
    assert s.sessions == {}
    assert login(client, "alice", "wrong").status_code == 401  # says nothing about the account
    assert login(client, "bob").status_code == 302
    assert client.get("/api/settings").status_code == 200
    assert login(client, "ro").status_code == 302              # read-only still can't page
    me = client.get("/api/me").get_json()
    assert me["operate"] is False and me["admin"] is True
    db.down = True
    assert login(client, "bob").status_code == 503


def test_enforce_on_each_request(client):
    s, db, gate = _gated(True, alice=USER)
    gate.access._ttl = 0
    sid = _session_for(s, 1, "alice")                          # made by a sister app
    client.set_cookie("session", sid)
    me = client.get("/api/me").get_json()
    assert me["operate"] is True and me["admin"] is False
    assert client.get("/api/settings").status_code == 403
    assert 'data-admin="0"' in client.get("/").get_data(as_text=True)
    db.rows[1] = NO
    r = client.get("/")
    assert r.status_code == 403 and "does not have access" in r.get_data(as_text=True)
    assert client.get("/api/me").status_code == 403
    assert client.get("/login").status_code == 200             # no redirect loop
    assert sid in s.sessions                                   # still signed in to the other apps
    db.rows[1] = ADMIN
    assert client.get("/api/settings").status_code == 200
    db.down = True
    assert client.get("/").status_code == client.get("/api/me").status_code == 503
    assert client.get("/api/health").status_code == 200


@pytest.mark.parametrize("name, operate", [("nope", True), ("ro", False)])
def test_enforce_overrules_an_old_refusal_in_the_session(client, name, operate):
    s, _, _ = _gated(True, **{name: USER})
    uid = next(u["id"] for u in s.users.values() if u["username"] == name)
    s.users[uid]["is_app_user"] = 0
    old = auth.verdict(s.users[uid])
    assert old["deny"] == auth.NO_ACCESS
    now = auth.utcnow()
    sid = secrets.token_urlsafe(32)
    s.save_session(sid, uid, json.dumps({"user_id": uid, "username": name, "pawblic": old}),
                   now, now + timedelta(hours=1))
    client.set_cookie("session", sid)
    assert client.get("/api/me").get_json()["operate"] is operate


def test_enforce_at_the_websocket_handshake(ws_base, evts):
    s, _, _ = _gated(True, bob=NO, ro=USER)
    with pytest.raises(Exception):
        _ws(ws_base, "/ws/audio", _session_for(s, 2, "bob"))
    assert 'reason="no access"' in evts("ws_refused")[0]
    _ws(ws_base, "/ws/ping", _session_for(s, 3, "ro")).close()


def test_enforce_reaches_a_phone_that_is_live(server, evts, monkeypatch):  # noqa: F811
    monkeypatch.setattr(auth, "WATCH_S", 0.2)
    s, db, _ = _gated(True, bob=USER)
    ws = _ws(server, "/ws/audio", _session_for(s, 2, "bob"))
    send(ws, type="hello", sampleRate=48000)
    assert recv(ws)["type"] == "ready"
    send(ws, type="talk")
    assert recv(ws)["type"] == "live"
    db.down = True                                             # no answer: carries on...
    wait_for(lambda: evts("access_unavailable"))
    assert pa._page is not None
    send(ws, type="mute")
    assert recv(ws)["type"] == "muted"
    send(ws, type="talk")                                      # ...but can't go live
    assert recv(ws)["type"] == "refused"
    db.down = False
    time.sleep(0.9)
    send(ws, type="talk")
    assert recv(ws)["type"] == "live"
    db.rows[2] = NO
    m = recv(ws)
    assert m["type"] == "error" and "does not have access" in m["msg"]
    wait_line_free()
    assert "reason=no_access" in evts("page_stop")[-1]


def test_setup_reads_the_mode(monkeypatch, caplog, evts):
    pytest.importorskip("psycopg2")
    env = {"AUTH_DB_SCHEMA": "shared", "DATABASE_URL": "postgresql://app:app@127.0.0.1:1/family"}
    assert auth.setup(pa.app, "requirements.txt", env=env) == "on"    # no database: still starts
    assert not auth._gate.enforce and evts("access_not_registered")
    auth.setup(pa.app, "requirements.txt", env={**env, "APP_ACCESS_ENFORCE": "maybe"})
    assert not auth._gate.enforce and "is not 0 or 1" in caplog.text
    auth.setup(pa.app, "requirements.txt", env={**env, "APP_ACCESS_ENFORCE": "1"})
    assert auth._gate.enforce and "mode=enforce" in evts("access_mode")[-1]


# ---- WebSockets ----------------------------------------------------------------------

@pytest.fixture
def ws_base():
    srv = make_server("127.0.0.1", 0, pa.app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"ws://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


def _ws(base, path, sid=None):
    return simple_websocket.Client.connect(base + path,
                                           headers={"Cookie": f"session={sid}"} if sid else None)


def _session_for(store, uid, name):
    sid = secrets.token_urlsafe(32)
    now = auth.utcnow()
    store.save_session(sid, uid, json.dumps({"user_id": uid, "username": name}), now,
                       now + timedelta(hours=1))
    return sid


def test_websockets_refused_without_a_session(store, ws_base, evts):
    for path in ("/ws/audio", "/ws/ping"):
        with pytest.raises(Exception):
            _ws(ws_base, path)
    assert pa._page is None
    refused = evts("ws_refused")
    assert len(refused) == 2 and "path=/ws/audio" in refused[0]


def test_read_only_user_cannot_open_the_audio_websocket(store, ws_base, evts):
    sid = _session_for(store, 3, "ro")
    with pytest.raises(Exception):
        _ws(ws_base, "/ws/audio", sid)
    assert "reason=read-only" in evts("ws_refused")[0]
    ws = _ws(ws_base, "/ws/ping", sid)                      # watching is fine
    send(ws, type="ping", t=1)
    assert recv(ws) == {"type": "pong", "t": 1}
    ws.close()


def test_websocket_refused_while_the_database_is_down(store, ws_base):
    sid = _session_for(store, 2, "bob")
    store.down = True
    with pytest.raises(Exception):
        _ws(ws_base, "/ws/ping", sid)


def test_signed_in_phone_goes_live(server, evts):  # noqa: F811
    s = FakeStore()
    auth.enable(pa.app, s)
    sid = _session_for(s, 2, "bob")
    with pytest.raises(Exception):
        go_live(server)
    ws = simple_websocket.Client.connect(server + "/ws/audio", headers={"Cookie": f"session={sid}"})
    send(ws, type="hello", sampleRate=48000)
    assert recv(ws)["type"] == "ready"
    send(ws, type="talk")
    assert recv(ws)["type"] == "live"
    send(ws, type="mute")
    assert recv(ws)["type"] == "muted"
    ws.close()
    wait_line_free()
    assert "user=bob" in evts("page_start")[0]


# ---- A real PostgreSQL (skipped when it can't be reached) -----------------------------

PG_URL = os.environ.get("PA_TEST_DATABASE_URL", "postgresql://app:app@localhost:5432/family")
PG_SCHEMA = os.environ.get("PA_TEST_AUTH_DB_SCHEMA", "shared")


@pytest.fixture
def pg():
    psycopg2 = pytest.importorskip("psycopg2")
    try:
        psycopg2.connect(PG_URL, connect_timeout=2).close()
    except psycopg2.Error as e:
        pytest.skip(f"no test database: {e}")
    store = auth.PgStore(PG_URL, PG_SCHEMA, psycopg2)
    if store.problems():
        pytest.skip(f"test database not set up: {store.problems()}")
    auth.enable(pa.app, store)
    made = []
    yield store, made
    conn = psycopg2.connect(PG_URL, connect_timeout=2)
    with conn, conn.cursor() as cur:
        for sid in made:
            cur.execute(f'DELETE FROM "{PG_SCHEMA}".app_sessions WHERE sid = %s', (sid,))
    conn.close()


def _row(sid):
    import psycopg2
    conn = psycopg2.connect(PG_URL, connect_timeout=2)
    try:
        with conn.cursor() as cur:
            cur.execute(f'SELECT user_id, data, expires_at FROM "{PG_SCHEMA}".app_sessions '
                        f'WHERE sid = %s', (sid,))
            return cur.fetchone()
    finally:
        conn.close()


def test_pg_login_and_logout(pg, client):
    store, made = pg
    r = login(client, "alice")
    assert r.status_code == 302
    sid = sid_of(client)
    made.append(sid)
    user_id, data, expires = _row(sid)
    assert user_id == 1 and json.loads(data)["username"] == "alice"
    assert expires.tzinfo is None and expires > auth.utcnow() + timedelta(hours=11)
    assert client.get("/api/settings").status_code == 200
    client.get("/logout")
    assert _row(sid) is None


def test_pg_refused_users(pg, client):
    assert login(client, "nope").status_code == 403
    assert login(client, "alice", "wrong").status_code == 401
    assert sid_of(client) is None


def test_pg_session_from_a_sister_app(pg, client):
    store, made = pg
    sid = secrets.token_urlsafe(32)
    made.append(sid)
    now = auth.utcnow()
    store.save_session(sid, 2, json.dumps({"user_id": 2, "username": "bob", "spot": {"k": 1}}),
                       now, now + timedelta(hours=1))
    client.set_cookie("session", sid)
    assert client.get("/api/me").get_json()["username"] == "bob"
    data = json.loads(_row(sid)[1])
    assert data["spot"] == {"k": 1} and data["pawblic"]["uid"] == 2
    client.get("/logout")
    assert _row(sid) is None


def test_pg_websocket_refused_without_a_session(pg, ws_base):
    store, made = pg
    with pytest.raises(Exception):
        _ws(ws_base, "/ws/ping")
    sid = _session_for(store, 3, "ro")
    made.append(sid)
    with pytest.raises(Exception):
        _ws(ws_base, "/ws/audio", sid)
    ws = _ws(ws_base, "/ws/ping", sid)
    send(ws, type="ping", t=2)
    assert recv(ws) == {"type": "pong", "t": 2}
    ws.close()


def test_pg_unreachable_database_fails_closed(client):
    psycopg2 = pytest.importorskip("psycopg2")
    auth.enable(pa.app, auth.PgStore("postgresql://app:app@127.0.0.1:1/family", "shared", psycopg2))
    assert client.get("/").status_code == 302           # no cookie: nothing to look up
    assert client.get("/login").status_code == 503      # says so before a password is typed
    assert login(client, "alice").status_code == 503
    client.set_cookie("session", secrets.token_urlsafe(32))
    assert client.get("/").status_code == 503
    assert client.get("/api/announce").status_code == 503
