import threading
import time

from server.db import db
from server.events import push_presence_to_watchers

FLUSH_SECONDS = 2.0
REPUSH_SECONDS = 120.0

_lock = threading.Lock()
_pending = {}
_last_push = {}
_started = False


def _flusher():
    while True:
        time.sleep(FLUSH_SECONDS)
        try:
            flush()
        except Exception:
            pass


def _ensure_started():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_flusher, name='presence-flush', daemon=True).start()


def flush():
    with _lock:
        items = list(_pending.items())
        _pending.clear()
    if items:
        db.set_presence_many([(uid, st, dev, ms) for uid, (st, dev, ms) in items])
    return len(items)


def record(user, status, device_id):
    uid = user['user_id']
    now = time.time()
    now_ms = int(now * 1000)
    with _lock:
        _pending[uid] = (status, device_id, now_ms)
        prev = _last_push.get(uid)
        if len(_last_push) > 100000:
            _last_push.clear()
    _ensure_started()
    if prev is not None and prev[0] == status and now - prev[1] < REPUSH_SECONDS:
        return
    pres = db.get_presence(uid)
    if pres['visibility'] == 'visible':
        push_presence_to_watchers(uid, user['login'], status, now_ms)
    with _lock:
        _last_push[uid] = (status, now)


def forget(user_id):
    with _lock:
        _last_push.pop(user_id, None)


def overlay(presence_by_id):
    with _lock:
        for uid, (st, _dev, ms) in _pending.items():
            p = presence_by_id.get(uid)
            if p is not None:
                p['status'] = st
                p['last_seen_ms'] = ms
    return presence_by_id
