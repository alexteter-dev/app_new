import base64
import collections
import hashlib
import hmac
import threading
import time
from flask import jsonify, request
from server.config import (RATE_BUCKET_CAPACITY, RATE_BUCKET_LRU_CAP, RATE_BUCKET_REFILL_PER_SEC, SECRET_KEY,
                           SESSION_TOUCH_INTERVAL)
from server.db import db


def _b64_exceeds(value, limit):
    if not isinstance(value, str):
        return False
    return len(value) > 4 * ((limit + 2) // 3) + 16


def _b64d(value):
    if not isinstance(value, str):
        return None
    try:
        return base64.b64decode(value)
    except Exception:
        return None

_rate_lock = threading.Lock()
_rate_buckets = collections.OrderedDict()


def _bucket_key(raw):
    h = hashlib.blake2b(raw.encode('utf-8'), digest_size=16,
                        key=SECRET_KEY[:64]).digest()
    return h


def _take_token(raw_key, capacity=None, refill=None):
    capacity = RATE_BUCKET_CAPACITY if capacity is None else capacity
    refill = RATE_BUCKET_REFILL_PER_SEC if refill is None else refill
    key = _bucket_key(raw_key)
    now = time.time()
    with _rate_lock:
        entry = _rate_buckets.get(key)
        if entry is None:
            tokens = float(capacity)
            last = now
        else:
            tokens, last = entry
            tokens = min(
                capacity,
                tokens + (now - last) * refill,
            )
            last = now
        if tokens < 1.0:
            _rate_buckets[key] = (tokens, last)
            _rate_buckets.move_to_end(key)
            return False
        tokens -= 1.0
        _rate_buckets[key] = (tokens, last)
        _rate_buckets.move_to_end(key)
        while len(_rate_buckets) > RATE_BUCKET_LRU_CAP:
            _rate_buckets.popitem(last=False)
        return True


def rate_limit(f):
    def decorated(*args, **kwargs):
        device_id = request.headers.get('X-Device-ID')
        if not device_id:
            return jsonify({'success': False, 'error': 'Нет девайса'}), 400
        if not _take_token(device_id):
            return jsonify({'success': False, 'error': 'Слишком часто'}), 429
        return f(*args, **kwargs)

    decorated.__name__ = f.__name__
    return decorated


def anonymous_rate_limit(f):
    def decorated(*args, **kwargs):
        key = (request.headers.get('X-Device-ID')
               or request.remote_addr or 'anon')
        if not _take_token(key):
            return jsonify({'success': False,
                            'error': 'Слишком часто'}), 429
        return f(*args, **kwargs)

    decorated.__name__ = f.__name__
    return decorated


def create_session_token(session_id, user_id):
    data = f"{session_id}:{user_id}"
    sig = hmac.new(SECRET_KEY, data.encode(), hashlib.sha256).hexdigest()
    token = f"{session_id}:{sig}"
    return base64.b64encode(token.encode()).decode()


def verify_session_token(token, user_id):
    try:
        decoded = base64.b64decode(token.encode()).decode()
        session_id, sig = decoded.split(':', 1)
    except (ValueError, UnicodeDecodeError):
        return None
    expected = f"{session_id}:{user_id}"
    expected_sig = hmac.new(SECRET_KEY, expected.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None
    return session_id


_touch_lock = threading.Lock()
_touched = collections.OrderedDict()


def _should_touch(session_id):
    now = time.time()
    key = hashlib.blake2b(session_id.encode('utf-8'), digest_size=16, key=SECRET_KEY[:64]).digest()
    with _touch_lock:
        last = _touched.get(key)
        if last is not None and now - last < SESSION_TOUCH_INTERVAL:
            return False
        _touched[key] = now
        _touched.move_to_end(key)
        while len(_touched) > 50000:
            _touched.popitem(last=False)
        return True


def login_required(f):
    def decorated(*args, **kwargs):
        session_token = request.headers.get('X-Session-Token')
        user_token = request.headers.get('X-User-Token')
        user_id_str = request.headers.get('X-User-Id')
        if not user_id_str:
            return jsonify({'success': False, 'error': 'Нет данных'}), 401
        try:
            user_id = int(user_id_str)
        except ValueError:
            return jsonify({'success': False, 'error': 'Битый id'}), 401

        session_id = None
        if session_token:
            session_id = verify_session_token(session_token, user_id)
        if not session_id and user_token:
            session_id = user_token

        if not session_id:
            return jsonify({'success': False, 'error': 'Нет данных'}), 401

        user = db.get_user_by_session(session_id, user_id)
        if not user:
            return jsonify({'success': False, 'error': 'Битая сессия'}), 401
        if _should_touch(session_id):
            db.update_session_last_used(session_id)
        data = request.get_json(silent=True) or {}
        return f(user, data, *args, **kwargs)

    decorated.__name__ = f.__name__
    return decorated
