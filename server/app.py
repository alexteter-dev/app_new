import json
import os
import threading
import time

from flask import Flask, g, jsonify, request
from werkzeug.exceptions import HTTPException

from server import metrics
from server.api.auth import bp as auth_bp
from server.api.channels import bp as channels_bp
from server.api.contacts import bp as contacts_bp
from server.api.events import bp as events_bp
from server.api.files import bp as files_bp
from server.api.groups import bp as groups_bp
from server.api.images import bp as images_bp
from server.api.rooms import bp as rooms_bp
from server.api.search import bp as search_bp
from server.api.keys import bp as keys_bp
from server.api.messaging import bp as messaging_bp
from server.api.pairing import bp as pairing_bp
from server.api.profile import bp as profile_bp
from server.api.sealed import bp as sealed_bp
from server.api.stories import bp as stories_bp
from server.api.system import bp as system_bp
from server.api.video import bp as video_bp
from server.api.music import bp as music_bp
from server.api.reports import bp as reports_bp
from server.api.playlists import bp as playlists_bp
from server.api.live import bp as live_bp
from server.config import MAX_BODY_BYTES, WORKER_MODE
from server.db import db

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = MAX_BODY_BYTES

UNTIMED_RULES = {'/api/events'}
ACCESS_LOG = os.environ.get('PHANTOM_ACCESS_LOG') or ''
_access_lock = threading.Lock()


def _access_write(row):
    try:
        with _access_lock, open(ACCESS_LOG, 'a', encoding='utf-8') as f:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')
    except OSError:
        pass


@app.errorhandler(413)
def _request_too_large(e):
    return jsonify({'success': False, 'error': 'Запрос слишком большой'}), 413


@app.errorhandler(Exception)
def _unhandled_error(e):
    if isinstance(e, HTTPException):
        return e
    try:
        app.logger.exception('сбой запроса')
    except Exception:
        pass
    return jsonify({'success': False, 'error': 'Внутренняя ошибка сервера'}), 500


@app.before_request
def _timing_start():
    g.t0 = time.perf_counter()


@app.after_request
def _timing_end(response):
    t0 = g.pop('t0', None)
    rule = request.url_rule.rule if request.url_rule is not None else None
    if t0 is not None and rule and rule not in UNTIMED_RULES:
        metrics.record_request(rule, (time.perf_counter() - t0) * 1000.0, response.status_code)
    if ACCESS_LOG and t0 is not None:
        _access_write({'t': int(time.time() * 1000), 'm': request.method, 'p': request.path,
                       'st': response.status_code, 'ms': round((time.perf_counter() - t0) * 1000.0, 1),
                       'u': request.headers.get('X-User-Id') or '', 'd': (request.headers.get('X-Device-ID') or '')[:8],
                       'in': request.content_length or 0,
                       'out': (response.content_length if response.is_streamed else response.calculate_content_length()) or 0})
    return response


@app.teardown_request
def _release_connections(exc):
    try:
        db.reclaim(request.path)
    except Exception:
        pass


@app.route('/', methods=['GET'])
def health():
    return 'Живой'


for _bp in (auth_bp, profile_bp, contacts_bp, files_bp, messaging_bp, keys_bp, stories_bp, sealed_bp, pairing_bp,
            events_bp, system_bp, channels_bp, video_bp, music_bp, groups_bp, search_bp, rooms_bp, images_bp, reports_bp, playlists_bp, live_bp):
    app.register_blueprint(_bp)

if WORKER_MODE == 'inproc':
    from server.worker import start_inproc
    start_inproc()
