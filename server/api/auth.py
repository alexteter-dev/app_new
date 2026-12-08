import base64
import datetime
import opaque_ke_py
import secrets
import sqlite3
import uuid
from flask import jsonify, request
from server.common import _b64d, _take_token, create_session_token, login_required, rate_limit, verify_session_token
from server.config import LOGIN_BUCKET_CAPACITY, LOGIN_BUCKET_REFILL_PER_SEC, SERVER_SETUP_BYTES
from server.db import db
from server.events import remove_event_queue_for_device
from flask import Blueprint

bp = Blueprint('auth', __name__)


@bp.route('/api/opaque/register/start', methods=['POST'])
@rate_limit
def opaque_register_start():
    data = request.get_json()
    login = data.get('login')
    username = data.get('username')
    if not login or not username:
        return jsonify({'success': False, 'error': 'Не указан логин или имя'})
    if db.get_user_by_login(login):
        return jsonify({'success': False, 'error': 'Логин уже занят'})
    conn = db.get_connection()
    cur = conn.cursor()
    cur.execute('SELECT * FROM users WHERE username = ?', (username,))
    exists = cur.fetchone()
    conn.close()
    if exists:
        return jsonify({'success': False, 'error': 'Имя пользователя уже занято'})
    return jsonify({'success': True})


@bp.route('/api/opaque/register/finish', methods=['POST'])
@rate_limit
def opaque_register_finish():
    data = request.get_json()
    login = data.get('login')
    username = data.get('username')
    registration_request = _b64d(data.get('registration_request'))
    if not login or not username or not registration_request:
        return jsonify({'success': False, 'error': 'Все поля обязательны'})
    if db.get_user_by_login(login):
        return jsonify({'success': False, 'error': 'Логин уже занят'})
    server_setup = opaque_ke_py.ServerSetupData.from_bytes(SERVER_SETUP_BYTES)
    server_reg_start = opaque_ke_py.server_registration_start(
        server_setup,
        registration_request,
        login.encode('utf-8')
    )
    server_response = server_reg_start.get_message()
    return jsonify({
        'success': True,
        'server_response': base64.b64encode(server_response).decode('utf-8')
    })


@bp.route('/api/opaque/register/upload', methods=['POST'])
@rate_limit
def opaque_register_upload():
    data = request.get_json()
    login = data.get('login')
    username = data.get('username')
    registration_upload = _b64d(data.get('registration_upload'))
    encrypted_master_key = data.get('encrypted_master_key')
    binding_sig = data.get('master_key_binding_sig')
    binding_sik_pub = data.get('master_key_binding_sik_pub')
    if (not login or not username or not registration_upload
            or not encrypted_master_key
            or not binding_sig or not binding_sik_pub):
        return jsonify({'success': False, 'error': 'Все поля обязательны'})
    if db.get_user_by_login(login):
        return jsonify({'success': False, 'error': 'Логин уже занят'})
    server_setup = opaque_ke_py.ServerSetupData.from_bytes(SERVER_SETUP_BYTES)
    server_reg_finish = opaque_ke_py.server_registration_finish(registration_upload)
    password_file = server_reg_finish.get_password_file()
    user_id = None
    conn = db.get_connection()
    cur = conn.cursor()
    for _ in range(8):
        candidate = secrets.randbelow(900000000) + 100000000
        try:
            cur.execute('''
                INSERT INTO users (login, username, user_id, opaque_password_file,
                                   encrypted_master_key,
                                   master_key_binding_sig,
                                   master_key_binding_sik_pub)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (login, username, candidate, password_file, encrypted_master_key,
                  binding_sig, binding_sik_pub))
            conn.commit()
            user_id = candidate
            break
        except sqlite3.IntegrityError as exc:
            if 'user_id' in str(exc):
                continue
            conn.close()
            return jsonify({'success': False, 'error': 'Логин уже занят'})
    if user_id is None:
        conn.close()
        return jsonify({'success': False, 'error': 'Не удалось создать пользователя'}), 500
    db.set_cleanup_interval(user_id, 0)
    conn.close()

    session_id = str(uuid.uuid4())
    if not db.create_user_session(user_id, login, session_id, request.headers.get('X-Device-ID')):
        return jsonify({'success': False, 'error': 'Не удалось создать сессию'})
    session_token = create_session_token(session_id, user_id)

    return jsonify({
        'success': True,
        'user_id': user_id,
        'session_token': session_token,
        'user_token': session_id,
        'username': username,
        'encrypted_master_key': encrypted_master_key
    })


@bp.route('/api/opaque/login/start', methods=['POST'])
@rate_limit
def opaque_login_start():
    data = request.get_json()
    login = data.get('login')
    credential_request = _b64d(data.get('credential_request'))
    device_id = request.headers.get('X-Device-ID')
    if not login or not credential_request:
        return jsonify({'success': False, 'error': 'Не указан логин или данные'})
    if not device_id:
        return jsonify({'success': False, 'error': 'Нет девайса'}), 400

    if not _take_token('login:' + login, LOGIN_BUCKET_CAPACITY,
                       LOGIN_BUCKET_REFILL_PER_SEC):
        return jsonify({'success': False,
                        'error': 'Слишком много попыток входа, попробуйте позже'}), 429

    blocked, seconds = db.is_login_blocked(login, device_id)
    if blocked:
        return jsonify({'success': False, 'error': f'Слишком много попыток. Попробуйте через {seconds} секунд.'}), 429

    user = db.get_user_by_login(login)
    if not user:
        db.increment_login_attempt(login, device_id)
        return jsonify({'success': False, 'error': 'Пользователь не найден'}), 401

    password_file = db.get_opaque_password_file(login)
    if not password_file:
        db.increment_login_attempt(login, device_id)
        return jsonify({'success': False, 'error': 'Пользователь не зарегистрирован'}), 401

    server_setup = opaque_ke_py.ServerSetupData.from_bytes(SERVER_SETUP_BYTES)
    server_login_start = opaque_ke_py.server_login_start(
        server_setup,
        password_file,
        credential_request,
        login.encode('utf-8')
    )

    credential_response = server_login_start.get_message()
    server_state = server_login_start.get_state()
    state_id = db.save_login_state(login, server_state)

    return jsonify({
        'success': True,
        'state_id': state_id,
        'credential_response': base64.b64encode(credential_response).decode('utf-8')
    })


@bp.route('/api/opaque/login/finish', methods=['POST'])
@rate_limit
def opaque_login_finish():
    data = request.get_json()
    state_id = data.get('state_id')
    credential_finalization = _b64d(data.get('credential_finalization'))
    device_id = request.headers.get('X-Device-ID')
    if not state_id or not credential_finalization:
        return jsonify({'success': False, 'error': 'Не указаны данные'})
    if not device_id:
        return jsonify({'success': False, 'error': 'Нет девайса'}), 400

    state = db.get_login_state(state_id)
    if not state:
        return jsonify({'success': False, 'error': 'Сессия не найдена'})
    expires_at = datetime.datetime.fromisoformat(state['expires_at'])
    if expires_at < datetime.datetime.now():
        db.delete_login_state(state_id)
        return jsonify({'success': False, 'error': 'Сессия истекла'})

    login = state['login']
    server_state = state['server_state']

    blocked, seconds = db.is_login_blocked(login, device_id)
    if blocked:
        db.delete_login_state(state_id)
        return jsonify({'success': False,
                        'error': f'Слишком много попыток. Попробуйте через {seconds} секунд.'}), 429

    server_setup = opaque_ke_py.ServerSetupData.from_bytes(SERVER_SETUP_BYTES)
    try:
        server_login_finish = opaque_ke_py.server_login_finish(server_state, credential_finalization)
        server_session_key = server_login_finish.get_session_key()
    except Exception:
        db.delete_login_state(state_id)
        db.increment_login_attempt(login, device_id)
        return jsonify({'success': False, 'error': 'Неверный логин или пароль'}), 401

    db.delete_login_state(state_id)

    user = db.get_user_by_login(login)
    if not user:
        return jsonify({'success': False, 'error': 'Пользователь не найден'})

    db.reset_login_attempt(login, device_id)

    session_id = str(uuid.uuid4())
    session_token = create_session_token(session_id, user['user_id'])
    if not db.create_user_session(user['user_id'], user['login'], session_id, device_id):
        return jsonify({'success': False, 'error': 'Не удалось создать сессию'}), 500

    blob = db.get_encrypted_master_key(user['login']) or {}

    return jsonify({
        'success': True,
        'session_token': session_token,
        'user_token': session_id,
        'user_id': user['user_id'],
        'username': user['username'],
        'encrypted_master_key': blob.get('encrypted_master_key'),
        'master_key_binding_sig': blob.get('binding_sig'),
        'master_key_binding_sik_pub': blob.get('binding_sik_pub'),
        'e2ee_salt': user.get('e2ee_salt')
    })


@bp.route('/api/opaque/change_password/get_server_response', methods=['POST'])
@rate_limit
@login_required
def opaque_change_password_get_server_response(user, data):
    registration_request = _b64d(data.get('registration_request'))
    if not registration_request:
        return jsonify({'success': False, 'error': 'Не указан registration_request'})
    server_setup = opaque_ke_py.ServerSetupData.from_bytes(SERVER_SETUP_BYTES)
    server_reg_start = opaque_ke_py.server_registration_start(
        server_setup,
        registration_request,
        user['login'].encode('utf-8')
    )
    server_response = server_reg_start.get_message()
    return jsonify({
        'success': True,
        'server_response': base64.b64encode(server_response).decode('utf-8')
    })


@bp.route('/api/opaque/change_password/upload', methods=['POST'])
@rate_limit
@login_required
def opaque_change_password_upload(user, data):
    registration_upload = _b64d(data.get('registration_upload'))
    encrypted_master_key = data.get('encrypted_master_key')
    if not registration_upload:
        return jsonify({'success': False, 'error': 'Не указан registration_upload'})
    server_reg_finish = opaque_ke_py.server_registration_finish(registration_upload)
    new_password_file = server_reg_finish.get_password_file()
    db.save_opaque_password_file(user['login'], new_password_file)
    if encrypted_master_key:
        binding_sig = data.get('master_key_binding_sig')
        binding_sik_pub = data.get('master_key_binding_sik_pub')
        if not binding_sig or not binding_sik_pub:
            return jsonify({
                'success': False,
                'error': 'Не указана подпись master_key_binding'
            })
        db.save_encrypted_master_key(
            user['login'], encrypted_master_key,
            binding_sig=binding_sig,
            binding_sik_pub=binding_sik_pub,
        )
    current_session = None
    session_token = request.headers.get('X-Session-Token')
    if session_token:
        current_session = verify_session_token(session_token, user['user_id'])
    if current_session:
        db.deactivate_all_sessions_except(user['user_id'], current_session)
    else:
        user_token = request.headers.get('X-User-Token')
        if user_token:
            db.deactivate_all_sessions_except(user['user_id'], user_token)
    return jsonify({'success': True})


@bp.route('/api/auth', methods=['POST'])
@rate_limit
@login_required
def auth(user, data):
    return jsonify({'success': True, 'message': 'Аутентификация успешна'})


@bp.route('/api/logout_current', methods=['POST'])
@rate_limit
@login_required
def logout_current(user, data):
    session_token = request.headers.get('X-Session-Token')
    session_id = None
    if session_token:
        session_id = verify_session_token(session_token, user['user_id'])
    if session_id:
        db.deactivate_session(session_id, user['user_id'])
    else:
        user_token = request.headers.get('X-User-Token')
        if user_token:
            db.deactivate_session(user_token, user['user_id'])
    device_id = request.headers.get('X-Device-ID')
    if device_id:
        remove_event_queue_for_device(user['user_id'], device_id)
    return jsonify({'success': True})


@bp.route('/api/opaque/login/failed', methods=['POST'])
@rate_limit
def opaque_login_failed():
    data = request.get_json()
    login = data.get('login')
    device_id = request.headers.get('X-Device-ID')

    if not login or not device_id:
        return jsonify({'success': False, 'error': 'Не указан логин или device ID'}), 400

    db.increment_login_attempt(login, device_id)
    blocked, seconds = db.is_login_blocked(login, device_id)
    db.audit_log_event('login_failed', extra={'login': login,
                                              'blocked': blocked})
    if blocked:
        return jsonify({
            'success': False,
            'error': f'Слишком много попыток. Попробуйте через {seconds} секунд.',
            'blocked': True,
            'seconds': seconds
        }), 429

    return jsonify({'success': True})
