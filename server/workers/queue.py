import json
import os
import random
import socket
import time

from server.config import JOBS_DB_PATH
from server.db.core import ConnectionPool

LEASE_SECONDS = 300
_pool = ConnectionPool(JOBS_DB_PATH, keep=2, synchronous='NORMAL', cache_kib=2000)


def _conn():
    return _pool.acquire()


def init_queue():
    conn = _conn()
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL DEFAULT '{}',
                priority INTEGER NOT NULL DEFAULT 100,
                status TEXT NOT NULL DEFAULT 'queued',
                run_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 5,
                locked_by TEXT,
                locked_until REAL,
                progress REAL NOT NULL DEFAULT 0,
                stage TEXT,
                owner_user_id INTEGER,
                dedupe_key TEXT,
                result TEXT,
                error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                finished_at REAL
            )
        ''')
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_ready ON jobs (status, priority, run_at)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_dedupe ON jobs (dedupe_key) WHERE dedupe_key IS NOT NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_owner ON jobs (owner_user_id, id)")
        conn.execute('''
            CREATE TABLE IF NOT EXISTS schedule (
                name TEXT PRIMARY KEY,
                interval REAL NOT NULL,
                next_run REAL NOT NULL
            )
        ''')
        conn.commit()
    finally:
        conn.close()


def enqueue(kind, payload=None, priority=100, delay=0.0, max_attempts=5, owner_user_id=None, dedupe_key=None):
    now = time.time()
    conn = _conn()
    try:
        cur = conn.execute('''
            INSERT OR IGNORE INTO jobs (kind, payload, priority, run_at, max_attempts, owner_user_id, dedupe_key,
                                        created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (kind, json.dumps(payload or {}, separators=(',', ':')), int(priority), now + float(delay),
              int(max_attempts), owner_user_id, dedupe_key, now, now))
        conn.commit()
        if cur.rowcount:
            return cur.lastrowid
        if dedupe_key:
            row = conn.execute('SELECT id FROM jobs WHERE dedupe_key = ?', (dedupe_key,)).fetchone()
            return row[0] if row else None
        return None
    finally:
        conn.close()


def claim(worker_id, limits, default_limit=2):
    now = time.time()
    conn = _conn()
    try:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('''
            UPDATE jobs SET status = 'queued', locked_by = NULL, locked_until = NULL, updated_at = ?
            WHERE status = 'running' AND locked_until < ?
        ''', (now, now))
        running = {r[0]: r[1] for r in conn.execute("SELECT kind, COUNT(*) FROM jobs WHERE status = 'running' GROUP BY kind")}
        rows = conn.execute('''
            SELECT id, kind, payload, attempts, max_attempts FROM jobs
            WHERE status = 'queued' AND run_at <= ?
            ORDER BY priority ASC, run_at ASC LIMIT 50
        ''', (now,)).fetchall()
        picked = None
        for r in rows:
            if running.get(r['kind'], 0) < limits.get(r['kind'], default_limit):
                picked = r
                break
        if picked is None:
            conn.commit()
            return None
        conn.execute('''
            UPDATE jobs SET status = 'running', locked_by = ?, locked_until = ?, attempts = attempts + 1, updated_at = ?
            WHERE id = ?
        ''', (worker_id, now + LEASE_SECONDS, now, picked['id']))
        conn.commit()
        return {'id': picked['id'], 'kind': picked['kind'], 'payload': json.loads(picked['payload'] or '{}'),
                'attempts': picked['attempts'] + 1, 'max_attempts': picked['max_attempts']}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def progress(job_id, value, stage=None):
    now = time.time()
    conn = _conn()
    try:
        conn.execute('UPDATE jobs SET progress = ?, stage = COALESCE(?, stage), locked_until = ?, updated_at = ? WHERE id = ?',
                     (max(0.0, min(1.0, float(value))), stage, now + LEASE_SECONDS, now, job_id))
        conn.commit()
    finally:
        conn.close()


def complete(job_id, result=None):
    now = time.time()
    conn = _conn()
    try:
        conn.execute('''
            UPDATE jobs SET status = 'done', progress = 1, result = ?, error = NULL, locked_by = NULL,
                            locked_until = NULL, dedupe_key = NULL, updated_at = ?, finished_at = ?
            WHERE id = ?
        ''', (json.dumps(result, separators=(',', ':'), default=str) if result is not None else None, now, now, job_id))
        conn.commit()
    finally:
        conn.close()


def fail(job_id, error, attempts, max_attempts):
    now = time.time()
    conn = _conn()
    try:
        if attempts >= max_attempts:
            conn.execute('''
                UPDATE jobs SET status = 'dead', error = ?, locked_by = NULL, locked_until = NULL, dedupe_key = NULL,
                                updated_at = ?, finished_at = ?
                WHERE id = ?
            ''', (str(error)[:2000], now, now, job_id))
        else:
            delay = min(3600.0, 5.0 * (2 ** (attempts - 1))) * random.uniform(0.8, 1.2)
            conn.execute('''
                UPDATE jobs SET status = 'queued', error = ?, run_at = ?, locked_by = NULL, locked_until = NULL,
                                updated_at = ?
                WHERE id = ?
            ''', (str(error)[:2000], now + delay, now, job_id))
        conn.commit()
    finally:
        conn.close()


def get_job(job_id):
    conn = _conn()
    try:
        row = conn.execute('SELECT id, kind, status, progress, stage, attempts, error, owner_user_id, created_at, '
                           'updated_at, finished_at, result FROM jobs WHERE id = ?', (job_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def ensure_schedule(name, interval, first_delay=None):
    now = time.time()
    conn = _conn()
    try:
        conn.execute('''
            INSERT INTO schedule (name, interval, next_run) VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET interval = excluded.interval
        ''', (name, float(interval), now + (interval if first_delay is None else first_delay)))
        conn.commit()
    finally:
        conn.close()


def due_schedules():
    now = time.time()
    conn = _conn()
    try:
        conn.execute('BEGIN IMMEDIATE')
        rows = conn.execute('SELECT name, interval FROM schedule WHERE next_run <= ?', (now,)).fetchall()
        for r in rows:
            conn.execute('UPDATE schedule SET next_run = ? WHERE name = ?', (now + r['interval'], r['name']))
        conn.commit()
        return [r['name'] for r in rows]
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def stats():
    conn = _conn()
    try:
        out = {r[0]: r[1] for r in conn.execute('SELECT status, COUNT(*) FROM jobs GROUP BY status')}
        row = conn.execute("SELECT MIN(run_at) FROM jobs WHERE status = 'queued'").fetchone()
        out['oldest_queued_age'] = max(0.0, time.time() - row[0]) if row and row[0] else 0.0
        return out
    finally:
        conn.close()


def purge_finished(days):
    cutoff = time.time() - days * 86400
    conn = _conn()
    try:
        cur = conn.execute("DELETE FROM jobs WHERE status IN ('done', 'dead') AND finished_at < ?", (cutoff,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def worker_id():
    return '%s:%d' % (socket.gethostname(), os.getpid())


init_queue()
