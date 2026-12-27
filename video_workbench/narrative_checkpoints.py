"""Durable leases and task-local answers for the narrative learning worker."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import sqlite3
import threading
from uuid import uuid4

from agent_service.contracts import ServiceError, digest


LEASE_SECONDS = 90
UNKNOWN = 'narrative_model_outcome_unknown'
_active = ContextVar('narrative_active_job', default=None)


def install(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS narrative_leases (
            kind TEXT NOT NULL, job TEXT NOT NULL, token TEXT NOT NULL, expires REAL NOT NULL,
            inflight TEXT, PRIMARY KEY(kind,job)
        );
        CREATE INDEX IF NOT EXISTS narrative_lease_expiry ON narrative_leases(expires);
        CREATE TABLE IF NOT EXISTS narrative_answers (
            kind TEXT NOT NULL, job TEXT NOT NULL, step TEXT NOT NULL, answer TEXT NOT NULL,
            PRIMARY KEY(kind,job,step),
            FOREIGN KEY(kind,job) REFERENCES narrative_leases(kind,job) ON DELETE CASCADE
        );
    ''')


def claim(db, table, row, now, deadline):
    token = uuid4().hex
    db.execute('INSERT INTO narrative_leases(kind,job,token,expires) VALUES(?,?,?,?) '
               'ON CONFLICT(kind,job) DO UPDATE SET token=excluded.token, expires=excluded.expires, inflight=NULL',
               (table, row['id'], token, now + LEASE_SECONDS))
    return table, dict(row, deadline_at=deadline, token=token)


def recover(db, now):
    """Run within the queue claim transaction. Never steal work from live pods."""
    expired = db.execute("SELECT * FROM narrative_leases WHERE expires<=? ORDER BY expires", (now,)).fetchall()
    for lease in expired:
        table, job = lease['kind'], lease['job']
        if table not in ('sources', 'validations', 'whole_scripts'):
            continue
        row = db.execute(f'SELECT * FROM narrative_{table} WHERE id=?', (job,)).fetchone()
        if not row or row['state'] != 'running':
            if row and row['state'] == 'failed' and row['error'] == UNKNOWN:
                db.execute(f"UPDATE narrative_{table} SET error='narrative_learning_timed_out',updated_at=? "
                           "WHERE id=?", (now, job))
            db.execute('DELETE FROM narrative_leases WHERE kind=? AND job=?', (table, job))
            continue
        if lease['inflight']:
            # The provider has no idempotent receipt API. A second submission needs explicit consent.
            db.execute(f"UPDATE narrative_{table} SET state='failed',stage='failed',error=?,"
                       "deadline_at=NULL,updated_at=? WHERE id=?", (UNKNOWN, now, job))
            db.execute("UPDATE narrative_leases SET token='',expires=? WHERE kind=? AND job=?",
                       (now + 86400, table, job))
            continue
        db.execute(f"UPDATE narrative_{table} SET stage='resuming',updated_at=? WHERE id=?", (now, job))
        return claim(db, table, row, now, row['deadline_at'])
    return None


def owns(db, table, row):
    return db.execute('SELECT 1 FROM narrative_leases WHERE kind=? AND job=? AND token=?',
                      (table, row['id'], row['token'])).fetchone() is not None


class Suspended(Exception):
    """A replacement worker will complete this job."""


def _guard(db, service, table, row):
    if not owns(db, table, row) or not db.execute(
            f"SELECT 1 FROM narrative_{table} WHERE id=? AND state='running' AND deadline_at=?",
            (row['id'], row['deadline_at'])).fetchone():
        raise Suspended
    if service.clock() >= row['deadline_at']:
        raise ServiceError('narrative_learning_timed_out', 408)


@contextmanager
def worker(service, table, row):
    done = threading.Event()

    def renew():
        while not done.wait(LEASE_SECONDS / 3):
            try:
                with service._db(write=True) as db:
                    _guard(db, service, table, row)
                    db.execute('UPDATE narrative_leases SET expires=? WHERE token=?',
                               (service.clock() + LEASE_SECONDS, row['token']))
            except (Suspended, ServiceError):
                return
            except sqlite3.OperationalError:
                continue

    heartbeat = threading.Thread(target=renew, name='narrative-lease', daemon=True)
    heartbeat.start()
    token = _active.set((service, table, row))
    try:
        yield
    finally:
        _active.reset(token)
        done.set()
        heartbeat.join(timeout=1)


def checkpoint(name, payload, run, *, billable=False):
    context = _active.get()
    if context is None:
        return run()
    service, table, row = context
    step = name + ':' + digest(payload)
    key = (table, row['id'], step)
    with service._db(write=True) as db:
        _guard(db, service, table, row)
        if service.stopping.is_set():
            raise Suspended
        saved = db.execute('SELECT answer FROM narrative_answers WHERE kind=? AND job=? AND step=?', key).fetchone()
        if saved is not None:
            return json.loads(saved['answer'])
        if billable:
            db.execute('UPDATE narrative_leases SET inflight=? WHERE token=?', (step, row['token']))
    value = run()
    # Keep dict insertion order stable for the next model request.
    answer = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    with service._db(write=True) as db:
        _guard(db, service, table, row)
        db.execute('INSERT INTO narrative_answers VALUES(?,?,?,?)', (*key, answer))
        if billable:
            db.execute('UPDATE narrative_leases SET inflight=NULL WHERE token=?', (row['token'],))
    return value
