"""app_access.py: move an app from its old sign-in rule to 321Theater's answer.

The same file is in each app of the family. It sits between the app's own gate
and theater_access.py (a copy of 321Theater's file: don't edit that one).

Two modes, set with APP_ACCESS_ENFORCE:

  observe (0, the default)  The app's old rule decides, exactly as before. The
      log says who the new rule would refuse, or would no longer make an
      administrator. Nothing that goes wrong here can refuse or stop anybody.
  enforce (1)  321Theater decides who gets in and who is an administrator. No
      answer from the database is never "yes": decide() raises
      AccessUnavailable and the app answers 503.

    gate = AppAccess(connect, 'crew-portal', 'Crew Portal', enforce=False, notify=notify)
    gate.start()                          # when the app starts: puts it in 321Theater's list
    answer = gate.decide(uid, username, old_admin=True)   # each request, and at sign-in
    if answer is not None: ...            # None = observe: use the old rule

Never keep an answer in the session: it is shared, and outlives a removed access.
"""
import threading
import time

from theater_access import Access, AccessUnavailable, TheaterAccess

ENFORCE_KEY = 'APP_ACCESS_ENFORCE'
RETRY_S = 60            # enforce: "no answer" / "refused" lines, at most this often
PAUSE_S = 300           # observe: how long to leave the database alone after no answer
REPEAT_S = 600          # the same line about the same user, at most this often
_ON, _OFF = ('1', 'true', 'yes', 'on'), ('', '0', 'false', 'no', 'off')


def parse_enforce(value):
    """(enforce, problem). A value that is not understood is not "enforce", and says so."""
    v = str(value or '').strip().lower()
    if v in _ON or v in _OFF:
        return v in _ON, None
    return False, f'{ENFORCE_KEY}={v[:20]!r} is not 0 or 1: the old sign-in rule stays in use'


class AppAccess:
    def __init__(self, connect, app_key, name, description='', url='', version='',
                 shared_schema='shared', enforce=False, notify=None):
        """connect: see TheaterAccess (it needs timeouts). notify(event, **fields): the
        app's own log. Events: access_mode, access_would_refuse, access_would_lose_admin,
        access_refused, access_unavailable, access_not_registered."""
        scheme, sep, rest = (url or '').strip().partition('://')
        url = scheme.lower() + sep + rest
        self._notify = notify or (lambda event, **fields: None)
        if url and not url.startswith(('http://', 'https://')):
            self._tell('access_not_registered', detail='the app address is not http(s)://, left out')
            url = ''                      # the registry refuses it, and with it the whole app
        self.access = TheaterAccess(connect, app_key, name, description=description, url=url,
                                    version=version, shared_schema=shared_schema)
        self.enforce = bool(enforce)
        self._schema = shared_schema
        self._pause_until = 0.0
        self._said, self._lock = {}, threading.Lock()
        self._observing = threading.Lock()

    def _tell(self, event, **fields):
        try:
            self._notify(event, **fields)
        except Exception:                 # a log that fails must not refuse or let in anybody
            pass

    def _tell_once(self, key, every, event, **fields):
        now = time.monotonic()
        with self._lock:
            last = self._said.get(key)
            if last is not None and now - last < every:
                return
            if len(self._said) > 2000:
                self._said.clear()
            self._said[key] = now
        self._tell(event, **fields)

    @property
    def needs(self):
        """What to check when the database gives no answer."""
        s = self._schema
        return (f'needs 321Theater 3.110.0 or later, and for this app\'s database role: '
                f'GRANT USAGE ON SCHEMA "{s}"; GRANT SELECT ON "{s}".app_access_check; '
                f'GRANT SELECT, INSERT, UPDATE ON "{s}".app_registry')

    def start(self):
        """Put the app in 321Theater's list. Never raises and never stops the app."""
        self._tell('access_mode', mode='enforce' if self.enforce else 'observe')
        ok = self.access.register()
        if not ok:
            self._tell('access_not_registered', detail=self.needs)
        return ok

    def decide(self, uid, username='', old_admin=False, fresh=False):
        """321Theater's answer for a user the app is about to let in, or None in observe
        mode: then the old rule decides. fresh=True at sign-in. With enforce on, raises
        AccessUnavailable without an answer (503)."""
        if not self.enforce:
            self._observe(uid, username, old_admin)
            return None
        try:
            answer = self._ask(uid, fresh)
        except AccessUnavailable as e:
            self._tell_once('down', RETRY_S, 'access_unavailable', reason=str(e), detail=self.needs)
            raise
        if not answer.allowed:
            self._tell_once((uid, answer.reason), RETRY_S, 'access_refused',
                            user=username, uid=uid, reason=answer.reason)
        return answer

    def _ask(self, uid, fresh=False, reread=True):
        answer = self.access.check(uid, fresh=fresh)
        if answer.allowed and answer.must_change_password:
            if reread and not fresh:      # the new password can be set just now
                answer = self.access.check(uid, fresh=True)
            if answer.allowed and answer.must_change_password:
                answer = Access(False, False, 'must_change_password', True)
        return answer

    def _observe(self, uid, username, old_admin):
        if time.monotonic() < self._pause_until or not self._observing.acquire(blocking=False):
            return                        # one at a time: a slow database holds up one request, not all
        try:
            answer = self._ask(uid, reread=False)
        except Exception as e:            # observe never gets in the way
            self._pause_until = time.monotonic() + PAUSE_S
            self._tell_once('down', REPEAT_S, 'access_unavailable', reason=str(e) or type(e).__name__,
                            detail=self.needs)
            return
        finally:
            self._observing.release()
        if not answer.allowed:
            self._tell_once((uid, answer.reason), REPEAT_S, 'access_would_refuse',
                            user=username, uid=uid, reason=answer.reason)
        elif old_admin and not answer.is_admin:
            self._tell_once((uid, 'admin'), REPEAT_S, 'access_would_lose_admin',
                            user=username, uid=uid, reason='not_app_admin')


__all__ = ['AppAccess', 'AccessUnavailable', 'ENFORCE_KEY', 'parse_enforce']
