import datetime
import json
import secrets
from flask import jsonify, request
from server.common import anonymous_rate_limit, login_required, rate_limit
from server.config import PAIRING_ENTRY_ATTEMPT_LIMIT, PAIRING_TTL_SECONDS
from server.db import db
from flask import Blueprint

bp = Blueprint('pairing', __name__)


@bp.route('/api/device_pair_start', methods=['POST'])
@rate_limit
@login_required
def device_pair_start(user, data):
    code_hash = data.get('code_hash')
    epk_a_pub = data.get('epk_a_pub')
    if not code_hash or not epk_a_pub:
        return jsonify({'success': False,
                        'error': 'Мало полей'}), 400
    if not isinstance(code_hash, str) or len(code_hash) > 128:
        return jsonify({'success': False, 'error': 'Битый code_hash'}), 400
    if not isinstance(epk_a_pub, str) or len(epk_a_pub) > 64:
        return jsonify({'success': False, 'error': 'Битый epk_a'}), 400
    pair_id = secrets.token_urlsafe(16)
    expires_at = (datetime.datetime.now()
                  + datetime.timedelta(seconds=PAIRING_TTL_SECONDS)).isoformat()
    conn = db.get_connection()
    cur = conn.cursor()
    cur.execute('''
        INSERT INTO device_pairings
            (pair_id, code_hash, primary_user_id, epk_a_pub, expires_at)
        VALUES (?, ?, ?, ?, ?)
    ''', (pair_id, code_hash, user['user_id'], epk_a_pub, expires_at))
    conn.commit()
    conn.close()
    db.audit_log_event('device_pair_start', user_id=user['user_id'])
    return jsonify({'success': True, 'pair_id': pair_id,
                    'ttl_seconds': PAIRING_TTL_SECONDS})


@bp.route('/api/device_pair_enter', methods=['POST'])
@anonymous_rate_limit
def device_pair_enter():
    data = request.get_json(silent=True) or {}
    code_hash = data.get('code_hash')
    epk_b_pub = data.get('epk_b_pub')
    if not code_hash or not epk_b_pub:
        return jsonify({'success': False,
                        'error': 'Мало полей'}), 400
    if not isinstance(code_hash, str) or len(code_hash) > 128:
        return jsonify({'success': False, 'error': 'Битый code_hash'}), 400
    if not isinstance(epk_b_pub, str) or len(epk_b_pub) > 64:
        return jsonify({'success': False, 'error': 'Битый epk_b'}), 400
    conn = db.get_connection()
    cur = conn.cursor()
    cur.execute('''
        SELECT pair_id, primary_user_id, epk_a_pub, attempts, expires_at
        FROM device_pairings
        WHERE code_hash = ? AND expires_at > datetime('now')
        ORDER BY created_at DESC LIMIT 1
    ''', (code_hash,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return jsonify({'success': False,
                        'error': 'Пара истекла'}), 404
    if row['attempts'] >= PAIRING_ENTRY_ATTEMPT_LIMIT:
        conn.close()
        return jsonify({'success': False,
                        'error': 'Много попыток'}), 429
    cur.execute('''
        UPDATE device_pairings
        SET epk_b_pub = ?, attempts = attempts + 1
        WHERE pair_id = ? AND attempts < ?
    ''', (epk_b_pub, row['pair_id'], PAIRING_ENTRY_ATTEMPT_LIMIT))
    if cur.rowcount == 0:
        conn.commit()
        conn.close()
        return jsonify({'success': False,
                        'error': 'Много попыток'}), 429
    conn.commit()
    conn.close()
    db.audit_log_event('device_pair_enter', user_id=row['primary_user_id'])
    return jsonify({
        'success': True,
        'pair_id': row['pair_id'],
        'primary_user_id': row['primary_user_id'],
        'epk_a_pub': row['epk_a_pub'],
    })


@bp.route('/api/device_pair_status', methods=['POST'])
@rate_limit
@login_required
def device_pair_status(user, data):
    pair_id = data.get('pair_id')
    if not pair_id:
        return jsonify({'success': False, 'error': 'Нет pair_id'}), 400
    conn = db.get_connection()
    cur = conn.cursor()
    cur.execute('''
        SELECT primary_user_id, epk_b_pub, sealed_bundle, expires_at
        FROM device_pairings WHERE pair_id = ?
    ''', (pair_id,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return jsonify({'success': False, 'error': 'Нет пары'}), 404
    if row['primary_user_id'] != user['user_id']:
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    return jsonify({
        'success': True,
        'epk_b_pub': row['epk_b_pub'],
        'has_sealed_bundle': bool(row['sealed_bundle']),
        'expires_at': row['expires_at'],
    })


@bp.route('/api/device_pair_complete', methods=['POST'])
@rate_limit
@login_required
def device_pair_complete(user, data):
    pair_id = data.get('pair_id')
    sealed_bundle = data.get('sealed_bundle')
    if not pair_id or not sealed_bundle:
        return jsonify({'success': False,
                        'error': 'Мало полей'}), 400
    if not isinstance(sealed_bundle, dict):
        return jsonify({'success': False,
                        'error': 'Битый бандл'}), 400
    conn = db.get_connection()
    cur = conn.cursor()
    cur.execute(
        'SELECT primary_user_id FROM device_pairings WHERE pair_id = ?',
        (pair_id,),
    )
    row = cur.fetchone()
    if not row:
        conn.close()
        return jsonify({'success': False, 'error': 'Нет пары'}), 404
    if row['primary_user_id'] != user['user_id']:
        conn.close()
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    cur.execute(
        'UPDATE device_pairings SET sealed_bundle = ? WHERE pair_id = ?',
        (json.dumps(sealed_bundle, separators=(',', ':')), pair_id),
    )
    conn.commit()
    conn.close()
    db.audit_log_event('device_pair_complete', user_id=user['user_id'])
    return jsonify({'success': True})


@bp.route('/api/device_pair_fetch', methods=['POST'])
@anonymous_rate_limit
def device_pair_fetch():
    data = request.get_json(silent=True) or {}
    code_hash = data.get('code_hash')
    if not code_hash:
        return jsonify({'success': False,
                        'error': 'Нет code_hash'}), 400
    conn = db.get_connection()
    cur = conn.cursor()
    cur.execute('''
        SELECT pair_id, primary_user_id, sealed_bundle, expires_at
        FROM device_pairings
        WHERE code_hash = ? AND expires_at > datetime('now')
        ORDER BY created_at DESC LIMIT 1
    ''', (code_hash,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return jsonify({'success': False,
                        'error': 'Нет пары'}), 404
    if not row['sealed_bundle']:
        conn.close()
        return jsonify({'success': True, 'sealed_bundle': None,
                        'primary_user_id': row['primary_user_id']})
    cur.execute('DELETE FROM device_pairings WHERE pair_id = ?',
                (row['pair_id'],))
    conn.commit()
    conn.close()
    return jsonify({
        'success': True,
        'sealed_bundle': json.loads(row['sealed_bundle']),
        'primary_user_id': row['primary_user_id'],
    })
