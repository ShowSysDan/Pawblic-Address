"""Pawblic Address (PA): phone mic -> Flask -> ffmpeg -> Q-SYS Media Stream Receiver.

The stream to the Core runs all the time (stream.py). Mostly, a phone records an
announcement, the talker checks it, and it's uploaded whole and played into the stream.
For live paging, a phone connects once, keeps the mic open while the page is showing, and
the button just takes or gives up the talk floor.

Sign-in (optional) is the family's shared login; see auth.py. Per-machine settings are in
.env next to this file (envfile.py).

Run:  python app.py
Open: https://<this-machine-ip>:7100 on the phone (HTTPS is required for mic access).
"""

import atexit
import json
import logging
import math
import os
import re
import signal
import socket
import ssl
import sys
import threading
import time
from urllib.parse import quote, urlsplit

from flask import Flask, jsonify, redirect, render_template, request
from flask_sock import Sock
from simple_websocket import ConnectionClosed
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.serving import ThreadedWSGIServer

import auth
import envfile
import events
import relay
import settings
import stream
from version import VERSION

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("pa.app")

HELLO_TIMEOUT_S = 5            # the phone must say hello this soon after connecting
IDLE_TIMEOUT_S = 5             # live with no audio for this long: the phone is muted (locked, Wi-Fi gone)
SILENT_TIMEOUT_S = 10          # nothing at all from a phone for this long: it's gone (it pings every 2 s)
POLL_S = 0.5                   # how often a connection wakes up when nothing is arriving
CLOSE_GRACE_S = 1.0            # how long a phone gets to acknowledge a WebSocket close
HANDSHAKE_TIMEOUT_S = 10       # a connection gets this long to finish its TLS handshake
TLS_HANDSHAKE = 0x16           # first byte of every TLS connection; anything else is plain HTTP
MAX_MESSAGE_BYTES = 64 * 1024  # one 10.7 ms audio chunk is 1 KB
STREAM_KEYS = ("ip", "port", "codec", "bitrate")  # settings the stream is built from
PCM_BYTES_PER_S = 2 * stream.RATE                 # 48 kHz 16-bit mono
MAX_ANNOUNCE_BYTES = stream.MAX_ANNOUNCE_S * PCM_BYTES_PER_S

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self'; connect-src 'self' ws: wss:; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'none'")
LOGIN_CSP = CSP.replace("form-action 'none'", "form-action 'self'")
REQUIREMENTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "requirements.txt")

# Who may use what while sign-in is on (auth.py). None: public. Anything not listed needs
# a signed-in user, so a new route is closed until it's added here.
ACCESS = {
    "static": None, "health": None, "login": None, "logout": None,
    "index": "view", "me": "view", "announce_status": "view", "ping": "view",
    "announce": "operate", "announce_stop": "operate", "audio": "operate",
    "get_settings": "admin", "save_settings": "admin", "syslog_test": "admin",
}
PAGES = ("index",)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
app.config["SOCK_SERVER_OPTIONS"] = {"max_message_size": MAX_MESSAGE_BYTES}
sock = Sock(app)

_stream = stream.Stream()

# One phone talks at a time: whoever holds the floor.
_floor_lock = threading.Lock()
_page = None        # the live page, see _Page
_started = time.monotonic()


class _Refused(Exception):
    pass


class _Page:
    """One talk: from Go live to Mute (or however it ends). Holds the floor while it lasts."""

    def __init__(self, client: str, limit_s: float):
        self.client = client
        self.limit_s = limit_s  # 0: no limit
        self.started = time.monotonic()
        self.received = 0
        self.ended = False
        self.token = _stream.buffer.open()

    def push(self, data: bytes):
        self.received += len(data)
        _stream.buffer.push(self.token, data)

    def end(self, reason: str):
        global _page
        with _floor_lock:
            if self.ended:
                return
            self.ended = True
            if _page is self:
                _page = None
            dropped, gaps = _stream.buffer.close(self.token)
            # Queued announcements play once what's left of this talk has played out.
            _stream.announcements.release()
        per_s = 2 * stream.RATE  # 16-bit mono
        events.emit("page_stop", client=self.client, reason=reason,
                    duration_s=round(time.monotonic() - self.started, 1),
                    audio_s=round(self.received / per_s, 1),
                    dropped_s=round(dropped / per_s, 1),
                    gap_s=round(gaps / per_s, 1))


def _who():
    """The signed-in username for event fields (None, so left out, when sign-in is off)."""
    try:
        u = auth.current_user()
    except auth.Unavailable:
        return None
    return u["username"] if u else None


def _refuse(status: int, msg: str, reason: str, user=None):
    endpoint = request.endpoint
    if endpoint in PAGES and status == 401:
        return redirect("/login?next=" + _quote_next(request.full_path))
    fields = dict(level=logging.WARNING, client=request.remote_addr, user=user,
                  path=request.path, reason=reason)
    if request.path.startswith("/ws/"):
        events.emit("ws_refused", **fields)
    elif status != 503:  # 503s are logged as auth_unavailable or access_unavailable
        events.emit("auth_refused", **fields)
    if endpoint in PAGES:
        return _auth_page(status, message=msg, signed_in=user is not None)
    return jsonify(error=msg), status


def _quote_next(path: str) -> str:
    return quote(auth.safe_next(path.rstrip("?")), safe="/")


@app.before_request
def _check_access():
    """Sign-in gate. For the WebSockets this runs in the handshake, before the upgrade, so a
    refused phone never takes the floor or touches the stream."""
    if not auth.enabled():
        return None
    level = ACCESS.get(request.endpoint, "view") if request.endpoint else None
    if level is None:
        return None
    try:
        u = auth.current_user()
    except auth.Unavailable as e:  # already logged (auth_unavailable, access_unavailable)
        return _refuse(503, str(e), "sign-in unavailable")
    finally:
        if request.path.startswith("/ws/"):
            auth.release()  # don't hold a database connection for the life of a WebSocket
    if u is None:
        return _refuse(401, "sign in required", "sign in required")
    if u["deny"]:
        reason = "no access" if u["deny"] == auth.NO_ACCESS else "must change password"
        return _refuse(403, u["deny"], reason, u["username"])
    if level == "operate" and not u["operate"]:
        return _refuse(403, "Your account is read-only: you can watch, but not page or "
                            "announce.", "read-only", u["username"])
    if level == "admin" and not u["admin"]:
        return _refuse(403, "Only administrators can see or change the settings.",
                       "admins only", u["username"])
    return None


@app.teardown_appcontext
def _release_db(_exc):
    auth.release()


def _auth_page(status: int, message: str = None, error: str = None, username: str = "",
               next_url: str = "/", signed_in: bool = False):
    resp = app.make_response((render_template(
        "login.html", version=VERSION, message=message, error=error, username=username,
        next=next_url, signed_in=signed_in), status))
    resp.headers["Content-Security-Policy"] = LOGIN_CSP
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/login", methods=["GET", "POST"])
def login():
    nxt = auth.safe_next(request.values.get("next"))
    if not auth.enabled():
        return redirect(nxt)
    try:
        u = auth.current_user()
    except auth.Unavailable as e:
        return _auth_page(503, error=str(e), next_url=nxt)
    if request.method == "GET":
        if u and not u["deny"]:
            return redirect(nxt)
        error = None
        try:
            if auth.shared_problems():
                error = auth.SIGNIN_UNAVAILABLE   # say so before anyone types a password
        except auth.Unavailable:
            error = auth.DB_DOWN
        return _auth_page(503 if error else 200, error=error, next_url=nxt)
    client = request.remote_addr
    username = request.form.get("username", "").strip()[:100]
    if not _same_origin():   # login CSRF: another site signing this phone in as someone else
        events.emit("login_failed", level=logging.WARNING, user=username, client=client,
                    reason="request from another site", origin=request.headers.get("Origin"))
        return _auth_page(403, error="Sign in from the Pawblic Address page.", next_url=nxt)
    ok, error, reason = auth.attempt_login(username, request.form.get("password", ""))
    if ok:
        events.emit("login", user=username, client=client)
        return redirect(nxt)
    if reason == "rate limited":
        events.emit("login_rate_limited", level=logging.WARNING, user=username, client=client)
        status = 429
    elif reason in ("no access", "must change password"):
        events.emit("login_refused", level=logging.WARNING, user=username, client=client,
                    reason=reason)
        status = 403
    elif reason == "unavailable":
        status = 503   # already logged (auth_unavailable, access_unavailable)
    else:
        events.emit("login_failed", level=logging.WARNING, user=username, client=client,
                    reason="wrong username or password")
        status = 401
    return _auth_page(status, error=error, username=username, next_url=nxt)


@app.route("/logout", methods=["GET", "POST"])
def logout():
    if request.method == "POST" and not _same_origin():
        return jsonify(error="Refused: request came from another site"), 403
    if auth.enabled():
        name = auth.logout()
        if name:
            events.emit("logout", user=name, client=request.remote_addr)
        return redirect("/login")
    return redirect("/")


@app.get("/api/me")
def me():
    """Who this is and what they may do; the page asks after a WebSocket is refused."""
    if not auth.enabled():
        return jsonify(auth=False, user=None, operate=True, admin=True)
    u = auth.current_user()  # the gate has already checked it
    return jsonify(auth=True, user=u["name"], username=u["username"], operate=u["operate"],
                   admin=u["admin"])


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Permissions-Policy", "microphone=(self), camera=(), geolocation=()")
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def _same_origin() -> bool:
    """Browsers send Origin on WebSockets and cross-site POSTs; refuse other sites' pages.

    Without this, any web page a staff member opens could stream audio onto the PA or
    change the destination, using their browser on the venue network.
    """
    origin = request.headers.get("Origin")
    if origin is None:
        return True  # not a browser (curl, scripts), so not driven by another site
    return urlsplit(origin).netloc.lower() == request.host.lower()


@app.get("/")
def index():
    u = auth.current_user() if auth.enabled() else None
    events.emit("console_open", client=request.remote_addr, user=u and u["username"])
    return render_template("index.html", version=VERSION, auth_on=auth.enabled(),
                           user_name=u["name"] if u else "",
                           can_operate=u["operate"] if u else True,
                           is_admin=u["admin"] if u else True)


@app.get("/api/health")
def health():
    return jsonify(ok=True, version=VERSION, live=_page is not None, stream=_stream.state(),
                   announcements=len(_stream.announcements))


@app.get("/api/settings")
def get_settings():
    return jsonify(settings.load())


def _shown(value) -> str:
    return "none" if value == "" else str(value)


@app.post("/api/settings")
def save_settings():
    client = request.remote_addr
    if not _same_origin():
        events.emit("settings_rejected", level=logging.WARNING, client=client,
                    error="request from another site", origin=request.headers.get("Origin"))
        return jsonify(error="Refused: request came from another site"), 403
    if not request.is_json:
        return jsonify(error="Send settings as application/json"), 415
    try:
        cfg, changes = settings.save(request.get_json(silent=True))
    except ValueError as e:
        events.emit("settings_rejected", level=logging.WARNING, client=client, error=str(e))
        return jsonify(error=str(e)), 400
    if changes:
        # Logged before syslog is re-pointed, so the old server sees it was moved.
        events.emit("settings_changed", client=client, user=_who(),
                    **{k: f"{_shown(old)} -> {_shown(new)}" for k, (old, new) in changes.items()})
    events.configure(cfg["syslog_host"], cfg["syslog_port"])
    if any(k in changes for k in STREAM_KEYS) or _stream.state() != "up":
        _stream.restart()  # returns at once; the feeder thread swaps ffmpeg over
    return jsonify(cfg)


@app.post("/api/syslog/test")
def syslog_test():
    if not _same_origin():
        return jsonify(error="Refused: request came from another site"), 403
    target = events.active_target()
    if target is None:
        return jsonify(error="Syslog is off, or its server name didn't resolve. "
                             "Check the server and save."), 400
    events.emit("syslog_test", client=request.remote_addr, user=_who(), version=VERSION)
    return jsonify(sent_to=target)


def _refuse_announce(client: str, status: int, reason: str, msg: str):
    events.emit("announce_rejected", level=logging.WARNING, client=client, reason=reason,
                origin=request.headers.get("Origin"))
    return jsonify(error=msg), status


@app.post("/api/announce")
def announce():
    """A recorded announcement: the body is 48 kHz s16le mono PCM, played whole, in turn."""
    client = request.remote_addr
    if not _same_origin():
        return _refuse_announce(client, 403, "request from another site",
                                "Refused: request came from another site")
    if request.mimetype != "application/octet-stream":
        # Other sites can't send this type without the server agreeing to it first.
        return _refuse_announce(client, 415, "wrong content type",
                                "Send the recording as application/octet-stream")
    if not settings.is_configured():
        return _refuse_announce(client, 409, "no destination saved",
                                "Set the Core's IP under Destination and save first.")
    if _stream.state() != "up":
        return _refuse_announce(client, 503, "stream not running",
                                "The stream to the Core isn't running. See the server log.")
    request.max_content_length = MAX_ANNOUNCE_BYTES
    try:
        pcm = request.get_data(cache=False)
    except RequestEntityTooLarge:
        return _refuse_announce(client, 413, "too long", f"Recordings can be at most "
                                f"{stream.MAX_ANNOUNCE_S // 60} minutes.")
    if len(pcm) < stream.MIN_ANNOUNCE_S * PCM_BYTES_PER_S:
        return _refuse_announce(client, 400, "too short", "That recording is too short.")
    try:
        a, ahead = _stream.announcements.add(client, pcm)
    except stream.QueueFull:
        return _refuse_announce(client, 429, "queue full", "Too many announcements are "
                                "waiting to play. Try again in a moment.")
    return jsonify(id=a.id, audio_s=a.audio_s, ahead=ahead, live=_page is not None)


@app.get("/api/announce")
def announce_status():
    return jsonify(**_stream.announcements.status(), live=_page is not None)


@app.post("/api/announce/stop")
def announce_stop():
    """Stop the announcement playing now and drop any waiting (a wrong one went out)."""
    if not _same_origin():
        return _refuse_announce(request.remote_addr, 403, "request from another site",
                                "Refused: request came from another site")
    return jsonify(stopped=_stream.announcements.stop_all("stopped", by=request.remote_addr))


def _send(ws, **msg):
    try:
        ws.send(json.dumps(msg))
    except Exception:
        pass


def _close(ws):
    """Close the WebSocket and make sure its reader thread and socket are gone.

    simple-websocket's reader thread sits in recv() until the phone answers the close.
    A phone that dropped off the network never answers, which would leak a thread and
    a socket per lost phone, so after a grace period the socket is shut down regardless.
    Shutting it down also stops Werkzeug's dev server writing a stray HTTP response
    after the last frame, which browsers report as "Invalid frame header".
    """
    try:
        ws.close()
    except Exception:
        pass
    ws.thread.join(CLOSE_GRACE_S)
    try:
        ws.sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    ws.thread.join(CLOSE_GRACE_S)


def _hello(ws):
    """First message: JSON {"type": "hello", "sampleRate": 48000}."""
    msg = ws.receive(timeout=HELLO_TIMEOUT_S)
    if msg is None:
        raise _Refused("The phone didn't start the stream in time")
    try:
        hello = json.loads(msg)
        kind, rate = hello.get("type"), hello.get("sampleRate")
    except (ValueError, TypeError, AttributeError):
        raise _Refused("The phone sent a bad start message")
    if kind != "hello":
        # Pages from before 0.6.0 sent {"sampleRate": N} and expected to be live at once.
        raise _Refused("This page is out of date. Reload it.")
    if rate != stream.RATE:
        raise _Refused(f"Unsupported sample rate {rate}")


def _dest() -> str:
    cfg = _stream.cfg or settings.load()
    return f"{cfg['codec'].upper()} to {cfg['ip']}:{cfg['port']}"


def _quickack(ws):
    """Ask Linux to acknowledge what the phone sent straight away.

    Linux delays ACKs by up to 40 ms. A phone whose TCP stack holds small writes until the
    last one is acknowledged (Nagle's algorithm) would then send audio in lumps. Setting
    TCP_QUICKACK sends any pending ACK now; it wears off, so it's set after every message.
    """
    try:
        ws.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK, 1)
    except (AttributeError, OSError):
        pass


def _pong(ws, msg: dict):
    t = msg.get("t")
    if isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(t):
        _send(ws, type="pong", t=t)


@sock.route("/ws/ping")
def ping(ws):
    """Link latency: echoes {"type": "ping", "t": T} as {"type": "pong", "t": T}.

    The page keeps this open while it's showing and pings every 2 s, mic or not, to show
    the round trip to the server (Wi-Fi, VPN) next to the connection dot. It's the same
    kind of connection as the audio, so it sees the same delays. Ends when the pings stop.
    """
    try:
        if not _same_origin():
            return
        while True:
            msg = ws.receive(timeout=SILENT_TIMEOUT_S)
            if msg is None:
                return
            _quickack(ws)
            try:
                _pong(ws, json.loads(msg))
            except (ValueError, AttributeError):
                return
    finally:
        _close(ws)


@sock.route("/ws/audio")
def audio(ws):
    """See _run_phone for the protocol."""
    try:
        _run_phone(ws, request.remote_addr, request.headers.get("User-Agent", ""), _who(),
                   auth.watch_phone())
    finally:
        _close(ws)


def _take_floor(ws, client: str, user_agent: str, user=None):
    """Make this phone the talker, or tell it why not. Returns the _Page or None."""
    global _page
    if not settings.is_configured():
        events.emit("page_rejected", level=logging.WARNING, client=client,
                    reason="no destination saved")
        _send(ws, type="refused", msg="Set the Core's IP under Destination and save first.")
        return None
    limit_s = settings.load()["max_talk_min"] * 60
    with _floor_lock:
        live = _page
        playing = live is None and not _stream.announcements.hold()
        if live is None and not playing:
            page = _page = _Page(client, limit_s)
    if live is not None:
        events.emit("page_busy", level=logging.WARNING, client=client, live_client=live.client)
        _send(ws, type="refused", msg="Another phone is live. Try again when it mutes.")
        return None
    if playing:
        events.emit("page_busy", level=logging.WARNING, client=client, live_client="announcement")
        _send(ws, type="refused", msg="An announcement is playing. Try again when it ends.")
        return None
    cfg = _stream.cfg or settings.load()
    events.emit("page_start", client=client, user=user, codec=cfg["codec"],
                dest=f"{cfg['ip']}:{cfg['port']}", sample_rate=stream.RATE,
                ffmpeg_pid=_stream.pid, ua=user_agent[:160])
    _send(ws, type="live", msg=_dest())
    return page


def _run_phone(ws, client: str, user_agent: str, user=None, watch=None):
    """One phone, from opening the mic to leaving the page.

    Phone -> server: {"type": "hello", "sampleRate": 48000} first, then any of
      {"type": "talk"}  take the floor; audio sent after it is played if the floor was free
      {"type": "mute"}  give the floor up
      {"type": "ping", "t": T}  every 2 s, so a phone that vanished can be told from a
                        quiet one; answered with {"type": "pong", "t": T} to time the round trip
      binary            48 kHz s16le mono PCM, only played while this phone holds the floor
    Server -> phone: {"type": "ready" | "live" | "muted" | "refused" | "error", "msg": ...}
    and pongs.
    """
    if not _same_origin():
        events.emit("page_rejected", level=logging.WARNING, client=client,
                    reason="request from another site", origin=request.headers.get("Origin"))
        _send(ws, type="error", msg="Refused: this page was opened from another site.")
        return

    page = None
    reason = "error"
    try:
        _hello(ws)
        _send(ws, type="ready", msg=_dest())
        last_heard = last_audio = time.monotonic()
        while True:
            data = ws.receive(timeout=POLL_S)
            now = time.monotonic()
            if watch:
                watch.poll()
                if watch.refused:
                    reason = "no_access"
                    raise _Refused(watch.refused)
            if page and page.limit_s and now - page.started >= page.limit_s:
                # A phone left live (in a pocket, say): mute it. It can go live again.
                minutes = round(page.limit_s / 60)
                page.end("limit")
                page = None
                _send(ws, type="muted", msg=f"Muted after {minutes} minute{'s' * (minutes != 1)} "
                                            f"live, the limit set in Settings. Go live to carry on.")
            if data is None:
                if not ws.connected:
                    # simple-websocket can drop a connection (e.g. message too big)
                    # without waking receive(), so check rather than wait it out.
                    raise ConnectionClosed(ws.close_reason, ws.close_message)
                if now - last_heard >= SILENT_TIMEOUT_S:
                    reason = "timeout"
                    _send(ws, type="error", msg="Lost contact with this phone.")
                    break
                if page and now - last_audio >= IDLE_TIMEOUT_S:
                    page.end("timeout")
                    page = None
                    _send(ws, type="muted", msg=f"No audio reached the server for "
                                                f"{IDLE_TIMEOUT_S} s, so you were muted.")
                continue
            last_heard = now
            if isinstance(data, bytes):
                _quickack(ws)
                if page:
                    last_audio = now
                    page.push(data)
                continue  # muted, or refused: audio sent optimistically is dropped
            try:
                msg = json.loads(data)
                kind = msg.get("type")
            except (ValueError, AttributeError):
                msg, kind = {}, None
            if kind == "ping":
                _pong(ws, msg)
            elif kind == "talk" and not page and watch and watch.unknown:
                _send(ws, type="refused", msg=auth.DB_DOWN)
            elif kind == "talk" and not page:
                page = _take_floor(ws, client, user_agent, user)
                last_audio = now
            elif kind == "mute" and page:
                page.end("stopped")
                page = None
                _send(ws, type="muted")
    except ConnectionClosed as e:
        # The page sends 1000 when Release is tapped and browsers send 1001 when the tab
        # goes away; anything else (including no close at all) is a dropped connection.
        reason = {1000: "stopped", 1001: "left"}.get(e.reason, "disconnected")
    except _Refused as e:
        events.emit("page_rejected", level=logging.WARNING, client=client, reason=str(e))
        _send(ws, type="error", msg=str(e))
    except Exception as e:
        log.exception("phone %s failed", client)
        events.emit("page_error", level=logging.ERROR, client=client, error=repr(e))
        _send(ws, type="error", msg="Server error; see the server log.")
    finally:
        if page:
            page.end(reason)


def _on_exit():
    page = _page
    if page:
        page.end("shutdown")
    _stream.announcements.stop_all("shutdown")
    _stream.stop()
    relay.stop_all()  # belt and braces: the feeder stops its ffmpeg in a finally
    events.emit("service_stop", version=VERSION,
                uptime_s=round(time.monotonic() - _started, 1))


class _NoHealthChecks(logging.Filter):
    # The page polls /api/health every few seconds, and /api/announce twice a second while
    # an announcement it sent is playing; keep them out of the access log.
    def filter(self, record):
        msg = record.getMessage()
        return "/api/health" not in msg and "GET /api/announce " not in msg


class _Server(ThreadedWSGIServer):
    """Werkzeug's threaded server, with each TLS handshake done in its connection's thread.

    Werkzeug wraps the listening socket in TLS, so accept() does the handshake on the one
    thread that accepts every connection, with no time limit. A single phone that opens a
    connection and then goes quiet (asleep, out of Wi-Fi, sitting on the certificate
    warning) stops the page loading for everyone until it goes away. Here the listening
    socket stays plain and the handshake runs in the connection's own thread, with a limit.
    That also lets plain http:// on the same port be redirected to https://.
    """

    def __init__(self, host: str, port: int, wsgi_app, ssl_context: ssl.SSLContext | None):
        super().__init__(host, port, wsgi_app)
        self.ssl_context = ssl_context  # Werkzeug reads it for the https:// scheme

    def finish_request(self, request, client_address):
        if self.ssl_context is None:
            return super().finish_request(request, client_address)
        try:
            request.settimeout(HANDSHAKE_TIMEOUT_S)
            first = request.recv(1, socket.MSG_PEEK)
            if not first:
                return
            if first[0] != TLS_HANDSHAKE:
                _redirect_to_https(request)
                return
            conn = self.ssl_context.wrap_socket(request, server_side=True)
        except (OSError, ValueError):
            return  # the certificate was refused, or it went quiet: drop it
        try:
            conn.settimeout(None)
            super().finish_request(conn, client_address)
        finally:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()


_HOST = re.compile(r"[A-Za-z0-9.\-]+(:[0-9]{1,5})?|\[[0-9A-Fa-f:.]+\](:[0-9]{1,5})?")
_PATH = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/?\-]*")


def _redirect_to_https(sock: socket.socket):
    """Someone typed the address without https://: send them to the same URL over HTTPS.

    Only the Host header and path from the request are used, and both are checked, so
    the reply can't be steered anywhere but this server's own address.
    """
    head = b""
    while b"\r\n\r\n" not in head and len(head) < 8192:
        chunk = sock.recv(4096)
        if not chunk:
            return
        head += chunk
    lines = head.split(b"\r\n")
    parts = lines[0].decode("latin-1").split(" ")
    path = parts[1] if len(parts) == 3 and _PATH.fullmatch(parts[1]) else "/"
    host = ""
    for line in lines[1:]:
        name, _, value = line.decode("latin-1").partition(":")
        if name.strip().lower() == "host":
            host = value.strip()
    if not _HOST.fullmatch(host):
        ip, port = sock.getsockname()[:2]
        host = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
    body = b"This page needs HTTPS.\n"
    sock.sendall(f"HTTP/1.1 307 Temporary Redirect\r\n"
                 f"Location: https://{host}{path}\r\n"
                 f"Content-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
                 f"Cache-Control: no-store\r\nConnection: close\r\n\r\n".encode() + body)


def _tls_context(cert: str, key: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    cert, key = os.path.join(here, "cert.pem"), os.path.join(here, "key.pem")
    ssl_context = (_tls_context(cert, key)
                   if os.path.exists(cert) and os.path.exists(key) else None)
    if ssl_context is None:
        log.warning("cert.pem/key.pem not found: serving plain HTTP. Phones will NOT "
                    "allow mic access over http. See README for a one-line cert.")
    # Updates are `git pull` + restart: new .env keys are added here, not by the installer.
    try:
        added = envfile.ensure()
    except OSError as e:
        added = []
        log.error("can't add the new settings to %s: %s", envfile.PATH, e)
    envfile.load()  # the unit's Environment= lines win over .env
    port = int(os.environ.get("PORT", 7100))

    cfg = settings.load()
    events.configure(cfg["syslog_host"], cfg["syslog_port"])
    logging.getLogger("werkzeug").addFilter(_NoHealthChecks())

    # systemd/docker stop with SIGTERM: exit normally so _on_exit stops ffmpeg.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    atexit.register(_on_exit)
    events.emit("service_start", version=VERSION, port=port,
                https=ssl_context is not None, pid=os.getpid())
    if added:
        events.emit("env_keys_added", path=envfile.PATH, keys=",".join(added))
    auth.setup(app, REQUIREMENTS)  # before serving: may install psycopg2 once (pip, timed)
    _stream.start()
    if not settings.is_configured():
        log.warning("no destination saved yet: the stream to the Core starts once one is")

    server = _Server("0.0.0.0", port, app, ssl_context)
    log.info("serving on %s://0.0.0.0:%d", "https" if ssl_context else "http", port)
    server.serve_forever()


if __name__ == "__main__":
    main()
