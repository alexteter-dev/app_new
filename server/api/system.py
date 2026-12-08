import hmac
import time

from flask import Blueprint, jsonify, request

from server import metrics
from server.common import login_required, rate_limit
from server.config import METRICS_TOKEN
from server.db import db
from server.events import publisher_stats
from server.workers import queue as jq

bp = Blueprint('system', __name__)


@bp.route('/api/metrics_client', methods=['POST'])
@rate_limit
@login_required
def metrics_client(user, data):
    events = data.get('events')
    if not isinstance(events, list):
        return jsonify({'success': False, 'error': 'Нет событий'}), 400
    accepted = 0
    for e in events[:100]:
        if not isinstance(e, dict):
            continue
        name = e.get('name')
        if name not in metrics.CLIENT_EVENTS:
            continue
        try:
            ms = float(e.get('ms'))
        except (TypeError, ValueError):
            continue
        if ms < 0 or ms > 3600000:
            continue
        metrics.record_client(name, ms, bool(e.get('ok', True)))
        accepted += 1
    return jsonify({'success': True, 'accepted': accepted})


@bp.route('/api/job_status', methods=['POST'])
@rate_limit
@login_required
def job_status(user, data):
    try:
        job_id = int(data.get('job_id'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Нет job_id'}), 400
    job = jq.get_job(job_id)
    if not job or job.get('owner_user_id') != user['user_id']:
        return jsonify({'success': False, 'error': 'Задача не найдена'}), 404
    return jsonify({'success': True, 'job': {k: job[k] for k in ('id', 'kind', 'status', 'progress', 'stage',
                                                                  'attempts', 'created_at', 'updated_at',
                                                                  'finished_at')}})


@bp.route('/api/metrics_summary', methods=['GET'])
def metrics_summary():
    token = request.headers.get('X-Metrics-Token', '')
    if not METRICS_TOKEN or not hmac.compare_digest(token, METRICS_TOKEN):
        return jsonify({'success': False, 'error': 'Нет такого'}), 404
    try:
        minutes = max(1, min(int(request.args.get('minutes', 60)), 43200))
    except ValueError:
        minutes = 60
    out = metrics.summary(minutes, request.args.get('source'))
    out['success'] = True
    out['jobs'] = jq.stats()
    out['events'] = publisher_stats()
    out['storage'] = db.storage_totals()
    out['db'] = db.db_space()
    out['now'] = time.time()
    return jsonify(out)
