import json
import sqlite3
import sys

from server.config import DB_PATH


def _db():
    from server.db import db
    return db


def cmd_run(args):
    from server.workers import tasks
    from server.worker import JobContext
    name = args[0]
    result = tasks.HANDLERS[name](JobContext(None))
    print(json.dumps({'task': name, 'result': result}, ensure_ascii=False, default=str))


def cmd_job(args):
    from server.workers import tasks
    from server.worker import JobContext
    name = args[0]
    payload = json.loads(args[1]) if len(args) > 1 else {}
    result = tasks.HANDLERS[name](JobContext(None, payload))
    print(json.dumps({'task': name, 'result': result}, ensure_ascii=False, default=str))


def cmd_drain(args):
    from server.workers import queue as jq
    from server.workers import tasks
    from server.worker import JobContext
    limit = int(args[0]) if args else 40
    done = []
    wid = 'maint:' + str(limit)
    for _ in range(limit):
        job = jq.claim(wid, tasks.LIMITS)
        if not job:
            break
        handler = tasks.HANDLERS.get(job['kind'])
        if handler is None:
            jq.fail(job['id'], 'Неизвестный вид', job['max_attempts'], job['max_attempts'])
            continue
        try:
            result = handler(JobContext(job['id'], job.get('payload')))
            jq.complete(job['id'], result)
            done.append({'kind': job['kind'], 'result': result})
        except Exception as e:
            jq.fail(job['id'], repr(e), job['attempts'], job['max_attempts'])
            done.append({'kind': job['kind'], 'error': repr(e)})
    print(json.dumps({'drained': done}, ensure_ascii=False, default=str))


def cmd_enqueue(args):
    from server.workers import queue as jq
    print(json.dumps({'job_id': jq.enqueue(args[0], {}, priority=10)}))


def cmd_stats(args):
    from server.workers import queue as jq
    db = _db()
    print(json.dumps({'storage': db.storage_totals(), 'db': db.db_space(), 'jobs': jq.stats()}, ensure_ascii=False))


def cmd_restore(args):
    print(json.dumps({'restored': _db().restore_file(int(args[0]))}))


def cmd_restore_all(args):
    db = _db()
    conn = db.get_connection()
    try:
        ids = [r[0] for r in conn.execute('SELECT id FROM files WHERE deleted_at IS NOT NULL ORDER BY id')]
    finally:
        conn.close()
    ok = sum(1 for fid in ids if db.restore_file(fid))
    print(json.dumps({'in_trash': len(ids), 'restored': ok}))


def cmd_vacuum(args):
    conn = sqlite3.connect(DB_PATH, timeout=60)
    try:
        before = conn.execute('PRAGMA page_count').fetchone()[0] * conn.execute('PRAGMA page_size').fetchone()[0]
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
        conn.execute('VACUUM')
        conn.execute('PRAGMA journal_mode=WAL')
        after = conn.execute('PRAGMA page_count').fetchone()[0] * conn.execute('PRAGMA page_size').fetchone()[0]
        mode = conn.execute('PRAGMA auto_vacuum').fetchone()[0]
        print(json.dumps({'before_bytes': before, 'after_bytes': after, 'auto_vacuum': mode}))
    finally:
        conn.close()


def cmd_integrity(args):
    conn = sqlite3.connect(DB_PATH, timeout=60)
    try:
        print(json.dumps({'integrity': conn.execute('PRAGMA quick_check').fetchone()[0]}))
    finally:
        conn.close()


COMMANDS = {'run': cmd_run, 'job': cmd_job, 'drain': cmd_drain, 'enqueue': cmd_enqueue, 'stats': cmd_stats,
            'restore': cmd_restore, 'restore-all': cmd_restore_all,
            'vacuum': cmd_vacuum, 'integrity': cmd_integrity}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print('как звать: python -m server.tools.maint ' + '|'.join(sorted(COMMANDS)) + ' [args]')
        sys.exit(2)
    COMMANDS[sys.argv[1]](sys.argv[2:])


if __name__ == '__main__':
    main()
