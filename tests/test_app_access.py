import pytest
import app_access
from app_access import AppAccess, AccessUnavailable, parse_enforce


class DB:
    """A fake database: rows for the view, or down."""
    def __init__(self): self.rows, self.down, self.connects, self.registered = {}, False, 0, []
    def connect(self):
        self.connects += 1
        if self.down: raise OSError('down')
        return self
    def cursor(self): return self
    def execute(self, sql, params):
        self.row = None
        if sql.startswith('INSERT'): self.registered.append(params)
        else: self.row = self.rows.get(params[1])
    def fetchone(self): return self.row
    def commit(self): pass
    def rollback(self): pass
    def close(self): pass


@pytest.fixture
def db(): return DB()


def make(db, enforce, **kw):
    said = []
    g = AppAccess(db.connect, 'test-app', 'Test', enforce=enforce,
                  notify=lambda e, **f: said.append((e, f.get('reason'))), **kw)
    g.start()
    return g, said


def test_observe_never_decides_and_says_who_would_be_refused_once(db):
    g, said = make(db, False)
    db.rows = {1: (0, 0, 'no_access', 0), 2: (1, 0, 'ok', 0), 3: (1, 1, 'ok', 0), 4: (1, 0, 'ok', 1)}
    for uid in (1, 1, 2, 3, 4):
        assert g.decide(uid, 'u', old_admin=True) is None
    assert said[1:] == [('access_would_refuse', 'no_access'), ('access_would_lose_admin', 'not_app_admin'),
                        ('access_would_refuse', 'must_change_password')]


def test_observe_with_the_database_down_lets_the_old_rule_decide_and_waits(db):
    db.down = True
    g, said = make(db, False)
    n = [g.decide(1), db.connects, g.decide(1), g.decide(2), db.connects]
    assert n[0] is n[2] is n[3] is None and n[1] == n[4]     # not asked again for a while
    assert [e for e, _ in said] == ['access_mode', 'access_not_registered', 'access_unavailable']


def test_a_failing_log_changes_nothing(db):
    def bad(event, **f): raise RuntimeError
    g = AppAccess(db.connect, 'test-app', 'Test', enforce=False, notify=bad)
    assert g.start() is True and g.decide(1) is None


def test_enforce(db):
    g, said = make(db, True)
    db.rows = {1: (1, 0, 'ok', 0), 2: (1, 1, 'ok', 0), 3: (0, 0, 'locked', 0), 4: (1, 1, 'ok', 1)}
    assert g.decide(1)[:2] == (True, False) and g.decide(2)[:2] == (True, True)
    assert g.decide(3)[:3] == (False, False, 'locked')
    assert g.decide(4)[:3] == (False, False, 'must_change_password')
    db.rows[4] = (1, 1, 'ok', 0)
    assert g.decide(4).allowed                                # the new password counts at once
    assert not g.decide(99).allowed and not g.decide('1').allowed and not g.decide(None).allowed
    db.down = True
    with pytest.raises(AccessUnavailable): g.decide(1, fresh=True)
    with pytest.raises(AccessUnavailable): g.decide(5)
    assert g.decide(1).allowed                                # a recent answer, 30 s at most


def test_settings(db):
    assert parse_enforce('1') == (True, None) and parse_enforce(' Yes ')[0]
    assert parse_enforce(None) == parse_enforce('0') == (False, None)
    assert parse_enforce('maybe')[0] is False and parse_enforce('maybe')[1]
    make(db, False, url='crew.example.org')
    assert db.registered[-1][3] == ''                         # a bad address never costs the registration
    make(db, False, url='HTTP://Crew.example.org/A')
    assert db.registered[-1][3] == 'http://Crew.example.org/A'


def test_observe_never_costs_much(db):
    g, _ = make(db, False)
    db.rows = {1: (1, 0, 'ok', 1)}
    n = db.connects
    for _ in range(5): g.decide(1)
    assert db.connects == n + 1                               # a temporary password isn't read again
    with g._observing:                                        # somebody else is waiting for an answer
        assert g.decide(2) is None and db.connects == n + 1
    g.decide(2)
    assert db.connects == n + 2
