import json

from flask import Blueprint, Response, jsonify, request, stream_with_context

from server.common import rate_limit, verify_session_token
from server.config import EVENTS_KEEPALIVE
from server.db import db
from server.events import hub

bp = Blueprint('events', __name__)


def authenticate_stream(headers):
    session_token = headers.get('X-Session-Token')
    user_id = headers.get('X-User-Id')
    user_token = headers.get('X-User-Token')
    device_id = headers.get('X-Device-ID')
    if not device_id:
        return None, None, (400, 'Нет девайса')
    if not session_token and not user_token:
        return None, None, (401, 'Нет данных')
    try:
        uid_int = int(user_id) if user_id else None
    except ValueError:
        return None, None, (401, 'Битый id')
    if not uid_int:
        return None, None, (401, 'Нет id')
    if session_token:
        session_id = verify_session_token(session_token, uid_int)
        if not session_id:
            return None, None, (401, 'Битый токен')
        user = db.get_user_by_session(session_id, uid_int)
    else:
        user = db.get_user_by_session(user_token, uid_int)
    if not user:
        return None, None, (401, 'Нет юзера')
    if not db.device_exists(user['user_id'], device_id):
        return None, None, (400, 'Девайс незнаком')
    db.touch_device(user['user_id'], device_id)
    return user, device_id, None


def sse_frame(event_type, data):
    return "event: %s\ndata: %s\n\n" % (event_type, json.dumps(data, ensure_ascii=False))


@bp.route('/api/events')
@rate_limit
def events():
    user, device_id, err = authenticate_stream(request.headers)
    if err:
        return jsonify({'success': False, 'error': err[1]}), err[0]
    key, token = hub.subscribe(user['user_id'], device_id)

    def generate():
        cursor = None
        try:
            yield ": ok\n\n"
            while True:
                batch, cursor = hub.next_events(key, token, cursor, EVENTS_KEEPALIVE)
                if batch is None:
                    return
                if not batch:
                    yield ": keepalive\n\n"
                    continue
                yield ''.join(sse_frame(t, d) for _, t, d in batch)
                hub.mark_delivered(key, cursor)
        finally:
            hub.unsubscribe(key, token)

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no'
        }
    )
