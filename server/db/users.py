import datetime
import hashlib
import io
import json
import sqlite3
import uuid
from PIL import Image
from server.config import BLOCK_ATTEMPTS, BLOCK_DURATION, MAX_SESSIONS_PER_USER, SESSION_ABSOLUTE_MAX, SESSION_HASH_SALT, TOKEN_LIFETIME


class UsersDb:
    def get_login_attempt(self, login, device_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            'SELECT attempts, last_attempt, blocked_until FROM login_attempts WHERE login = ? AND device_id = ?',
            (login, device_id))
        row = cursor.fetchone()
        conn.close()
        if row:
            return dict(row)
        return None

    def increment_login_attempt(self, login, device_id):
        now = datetime.datetime.now().isoformat()
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO login_attempts (login, device_id, attempts, last_attempt)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(login, device_id) DO UPDATE SET
                attempts = attempts + 1,
                last_attempt = ?
        ''', (login, device_id, now, now))
        conn.commit()
        cursor.execute('SELECT attempts FROM login_attempts WHERE login = ? AND device_id = ?', (login, device_id))
        attempts = cursor.fetchone()[0]
        if attempts >= BLOCK_ATTEMPTS:
            blocked_until = (datetime.datetime.now() + datetime.timedelta(seconds=BLOCK_DURATION)).isoformat()
            cursor.execute(
                'UPDATE login_attempts SET blocked_until = ?, attempts = 0 WHERE login = ? AND device_id = ?',
                (blocked_until, login, device_id))
            conn.commit()
        conn.close()
        return True

    def reset_login_attempt(self, login, device_id):
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        cursor.execute('DELETE FROM login_attempts WHERE login = ? AND device_id = ?', (login, device_id))
        conn.commit()
        conn.close()
        return True

    def is_login_blocked(self, login, device_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT blocked_until FROM login_attempts WHERE login = ? AND device_id = ?', (login, device_id))
        row = cursor.fetchone()
        conn.close()
        if row and row[0]:
            blocked_until = datetime.datetime.fromisoformat(row[0])
            if blocked_until > datetime.datetime.now():
                seconds = (blocked_until - datetime.datetime.now()).seconds
                return True, seconds
        return False, 0

    def get_user_by_login(self, login):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM users WHERE login = ?', (login,))
        user = cursor.fetchone()
        conn.close()
        if user:
            return dict(user)
        return None

    def get_user_avatar_version(self, user_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT avatar_version FROM users WHERE user_id = ?', (user_id,))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else 0

    def get_avatar_versions(self, user_ids):
        if not user_ids:
            return {}
        conn = self.get_connection()
        cursor = conn.cursor()
        placeholders = ','.join(['?'] * len(user_ids))
        query = 'SELECT user_id, avatar_version FROM users WHERE user_id IN (' + placeholders + ')'
        cursor.execute(query, user_ids)
        rows = cursor.fetchall()
        conn.close()
        return {row[0]: row[1] for row in rows}

    def get_avatar_data(self, user_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT avatar_data FROM user_avatars WHERE user_id = ?', (user_id,))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else None

    def update_user_avatar(self, user_id, avatar_data):
        compressed = self._compress_avatar(avatar_data)
        return self.profile_photo_add(user_id, compressed)

    def _compress_avatar(self, image_data):
        img = Image.open(io.BytesIO(image_data))
        if img.width > 8000 or img.height > 5000:
            raise ValueError("Изображение слишком большое (максимум 8000x5000)")
        if len(image_data) > 150 * 1024:
            raise ValueError("Изображение слишком тяжелое (максимум 150KB)")
        if img.mode in ('RGBA', 'LA', 'P'):
            img = img.convert('RGB')
        output = io.BytesIO()
        img.save(output, format='JPEG', quality=85, optimize=True, progressive=True)
        compressed = output.getvalue()
        if len(compressed) > 150 * 1024:
            output = io.BytesIO()
            quality = 70
            while len(compressed) > 150 * 1024 and quality >= 30:
                img.save(output, format='JPEG', quality=quality, optimize=True, progressive=True)
                compressed = output.getvalue()
                quality -= 10
        return compressed

    def save_opaque_password_file(self, login, password_file):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('UPDATE users SET opaque_password_file = ? WHERE login = ?', (password_file, login))
        conn.commit()
        conn.close()
        return True

    def get_opaque_password_file(self, login):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT opaque_password_file FROM users WHERE login = ?', (login,))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else None

    def save_login_state(self, login, server_state):
        state_id = str(uuid.uuid4())
        expires_at = datetime.datetime.now() + datetime.timedelta(minutes=5)
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO opaque_login_states (state_id, login, server_state, expires_at)
            VALUES (?, ?, ?, ?)
        ''', (state_id, login, server_state, expires_at))
        conn.commit()
        conn.close()
        return state_id

    def get_login_state(self, state_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT login, server_state, expires_at FROM opaque_login_states WHERE state_id = ?',
                       (state_id,))
        row = cursor.fetchone()
        conn.close()
        if row:
            return dict(row)
        return None

    def delete_login_state(self, state_id):
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        cursor.execute('DELETE FROM opaque_login_states WHERE state_id = ?', (state_id,))
        conn.commit()
        conn.close()
        return True

    def get_user_e2ee_salt(self, user_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT e2ee_salt FROM users WHERE user_id = ?', (user_id,))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else None

    def save_user_e2ee_salt(self, user_id, salt):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('UPDATE users SET e2ee_salt = ? WHERE user_id = ?', (salt, user_id))
        conn.commit()
        conn.close()
        return True

    def save_encrypted_master_key(self, login, encrypted_master_key,
                                  binding_sig=None, binding_sik_pub=None):
        conn = self.get_connection()
        cursor = conn.cursor()
        if binding_sig is not None or binding_sik_pub is not None:
            cursor.execute(
                'UPDATE users SET encrypted_master_key = ?, '
                'master_key_binding_sig = ?, master_key_binding_sik_pub = ? '
                'WHERE login = ?',
                (encrypted_master_key, binding_sig, binding_sik_pub, login),
            )
        else:
            cursor.execute(
                'UPDATE users SET encrypted_master_key = ? WHERE login = ?',
                (encrypted_master_key, login),
            )
        conn.commit()
        conn.close()
        return True

    def get_encrypted_master_key(self, login):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            'SELECT encrypted_master_key, master_key_binding_sig, '
            'master_key_binding_sik_pub FROM users WHERE login = ?',
            (login,),
        )
        row = cursor.fetchone()
        conn.close()
        if not row:
            return None
        return {
            'encrypted_master_key': row[0],
            'binding_sig': row[1],
            'binding_sik_pub': row[2],
        }

    def get_user_by_session(self, session_id, user_id):
        hashed = hashlib.sha256((SESSION_HASH_SALT + session_id).encode('utf-8')).hexdigest()
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT u.* FROM users u
            JOIN user_sessions s ON u.user_id = s.user_id
            WHERE s.session_id = ? AND u.user_id = ?
            AND s.is_active = 1 AND s.expires_at > datetime('now')
        ''', (hashed, user_id))
        user = cursor.fetchone()
        conn.close()
        if user:
            return dict(user)
        return None

    def is_session_active(self, session_id, user_id):
        hashed = hashlib.sha256((SESSION_HASH_SALT + session_id).encode('utf-8')).hexdigest()
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT 1 FROM user_sessions
            WHERE session_id = ? AND user_id = ?
            AND is_active = 1 AND expires_at > datetime('now')
        ''', (hashed, user_id))
        result = cursor.fetchone() is not None
        conn.close()
        return result

    def create_user_session(self, user_id, user_login, session_id, device_id=None):
        hashed = hashlib.sha256((SESSION_HASH_SALT + session_id).encode('utf-8')).hexdigest()
        conn = self.get_connection()
        cursor = conn.cursor()
        if device_id:
            cursor.execute(
                'UPDATE user_sessions SET is_active = 0 WHERE user_id = ? AND device_id = ? AND session_id != ?',
                (user_id, device_id, hashed))
        cursor.execute(
            "SELECT COUNT(*) FROM user_sessions "
            "WHERE user_id = ? AND is_active = 1 AND expires_at > datetime('now')",
            (user_id,),
        )
        active = cursor.fetchone()[0]
        if active >= MAX_SESSIONS_PER_USER:
            drop = active - MAX_SESSIONS_PER_USER + 1
            cursor.execute('''
                UPDATE user_sessions SET is_active = 0
                WHERE session_id IN (
                    SELECT session_id FROM user_sessions
                    WHERE user_id = ? AND is_active = 1
                    ORDER BY last_used_at ASC LIMIT ?
                )
            ''', (user_id, drop))
        expires_at = (datetime.datetime.now()
                      + datetime.timedelta(seconds=TOKEN_LIFETIME)).strftime('%Y-%m-%d %H:%M:%S')
        cursor.execute('''
            INSERT INTO user_sessions (session_id, user_id, user_login, expires_at, device_id)
            VALUES (?, ?, ?, ?, ?)
        ''', (hashed, user_id, user_login, expires_at, device_id))
        cursor.execute('SELECT cleanup_interval FROM cleanup_settings WHERE user_id = ?', (user_id,))
        cleanup = cursor.fetchone()
        if cleanup and cleanup[0] == 0:
            cursor.execute('DELETE FROM user_sessions WHERE user_id = ? AND is_active = 0', (user_id,))
        conn.commit()
        conn.close()
        return True

    def deactivate_session(self, session_id, user_id):
        hashed = hashlib.sha256((SESSION_HASH_SALT + session_id).encode('utf-8')).hexdigest()
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            UPDATE user_sessions SET is_active = 0 WHERE session_id = ? AND user_id = ?
        ''', (hashed, user_id))
        cursor.execute('SELECT cleanup_interval FROM cleanup_settings WHERE user_id = ?', (user_id,))
        cleanup = cursor.fetchone()
        if cleanup and cleanup[0] == 0:
            cursor.execute('DELETE FROM user_sessions WHERE user_id = ? AND is_active = 0', (user_id,))
        conn.commit()
        conn.close()
        return True

    def deactivate_all_sessions_except(self, user_id, except_session_id):
        hashed_except = hashlib.sha256((SESSION_HASH_SALT + except_session_id).encode('utf-8')).hexdigest()
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            UPDATE user_sessions SET is_active = 0
            WHERE user_id = ? AND session_id != ? AND expires_at > datetime('now')
        ''', (user_id, hashed_except))
        cursor.execute('SELECT cleanup_interval FROM cleanup_settings WHERE user_id = ?', (user_id,))
        cleanup = cursor.fetchone()
        if cleanup and cleanup[0] == 0:
            cursor.execute('DELETE FROM user_sessions WHERE user_id = ? AND is_active = 0', (user_id,))
        conn.commit()
        conn.close()
        return True

    def deactivate_all_sessions(self, user_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('UPDATE user_sessions SET is_active = 0 WHERE user_id = ?', (user_id,))
        cursor.execute('SELECT cleanup_interval FROM cleanup_settings WHERE user_id = ?', (user_id,))
        cleanup = cursor.fetchone()
        if cleanup and cleanup[0] == 0:
            cursor.execute('DELETE FROM user_sessions WHERE user_id = ? AND is_active = 0', (user_id,))
        conn.commit()
        conn.close()
        return True

    def update_session_last_used(self, session_id):
        hashed = hashlib.sha256((SESSION_HASH_SALT + session_id).encode('utf-8')).hexdigest()
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        now = datetime.datetime.now()
        sliding = now + datetime.timedelta(seconds=TOKEN_LIFETIME)
        new_exp = sliding
        cursor.execute('SELECT created_at FROM user_sessions WHERE session_id = ?', (hashed,))
        row = cursor.fetchone()
        if row and row[0]:
            try:
                created = datetime.datetime.fromisoformat(str(row[0]))
                cap = created + datetime.timedelta(seconds=SESSION_ABSOLUTE_MAX)
                if cap < new_exp:
                    new_exp = cap
            except (ValueError, TypeError):
                pass
        cursor.execute('''
            UPDATE user_sessions SET last_used_at = ?, expires_at = ?
            WHERE session_id = ?
        ''', (now.strftime('%Y-%m-%d %H:%M:%S'),
              new_exp.strftime('%Y-%m-%d %H:%M:%S'), hashed))
        conn.commit()
        conn.close()
        return True

    def update_connection_ping(self, session_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            UPDATE active_connections SET last_ping = CURRENT_TIMESTAMP
            WHERE session_id = ?
        ''', (session_id,))
        conn.commit()
        conn.close()

    def set_presence(self, user_id, status, device_id, now_ms):
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO user_status (user_id, status, last_seen, last_seen_ms, current_device_id)
            VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                status = excluded.status,
                last_seen = CURRENT_TIMESTAMP,
                last_seen_ms = excluded.last_seen_ms,
                current_device_id = excluded.current_device_id
        ''', (user_id, status, now_ms, device_id))
        conn.commit()
        conn.close()

    def set_presence_many(self, items):
        if not items:
            return
        conn = self.get_fast_connection()
        try:
            conn.executemany('''
                INSERT INTO user_status (user_id, status, last_seen, last_seen_ms, current_device_id)
                VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    status = excluded.status,
                    last_seen = CURRENT_TIMESTAMP,
                    last_seen_ms = excluded.last_seen_ms,
                    current_device_id = excluded.current_device_id
            ''', [(uid, st, ms, dev) for uid, st, dev, ms in items])
            conn.commit()
        finally:
            conn.close()

    def set_visibility(self, user_id, visibility, now_ms):
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO user_status (user_id, visibility, last_seen_ms)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET visibility = excluded.visibility
        ''', (user_id, visibility, now_ms))
        conn.commit()
        conn.close()

    def get_presence_many(self, user_ids):
        ids = sorted({int(x) for x in user_ids})
        if not ids:
            return {}
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT user_id, status, last_seen_ms, visibility FROM user_status WHERE user_id IN (%s)'
                       % ','.join('?' * len(ids)), ids)
        out = {i: {'status': 'offline', 'last_seen_ms': 0, 'visibility': 'hidden'} for i in ids}
        for row in cursor.fetchall():
            out[row['user_id']] = {'status': row['status'] or 'offline',
                                   'last_seen_ms': row['last_seen_ms'] or 0,
                                   'visibility': row['visibility'] or 'hidden'}
        conn.close()
        return out

    def get_presence(self, user_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT status, last_seen_ms, visibility FROM user_status WHERE user_id = ?', (user_id,))
        row = cursor.fetchone()
        conn.close()
        if not row:
            return {'status': 'offline', 'last_seen_ms': 0, 'visibility': 'hidden'}
        return {'status': row['status'] or 'offline',
                'last_seen_ms': row['last_seen_ms'] or 0,
                'visibility': row['visibility'] or 'hidden'}

    def sweep_stale_presence(self, cutoff_ms):
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT us.user_id AS user_id, us.last_seen_ms AS last_seen_ms, u.login AS login "
            "FROM user_status us JOIN users u ON u.user_id = us.user_id "
            "WHERE us.status = 'online' AND us.visibility = 'visible' AND us.last_seen_ms < ?",
            (cutoff_ms,))
        stale = [dict(r) for r in cursor.fetchall()]
        cursor.execute("UPDATE user_status SET status = 'offline' WHERE status = 'online' AND last_seen_ms < ?", (cutoff_ms,))
        conn.commit()
        conn.close()
        return stale

    def get_user_sessions(self, user_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT s.session_id, s.created_at, s.last_used_at, s.expires_at, s.is_active,
                   s.device_id, d.device_label
            FROM user_sessions s
            LEFT JOIN devices d ON d.user_id = s.user_id AND d.device_id = s.device_id
            WHERE s.user_id = ? AND s.is_active = 1 AND s.expires_at > datetime('now')
            ORDER BY s.last_used_at DESC
        ''', (user_id,))
        rows = cursor.fetchall()
        conn.close()
        return [dict(r) for r in rows] if rows else []

    def rotate_user_session(self, user_id, old_session_id, new_session_id, device_id):
        old_hash = hashlib.sha256((SESSION_HASH_SALT + old_session_id).encode('utf-8')).hexdigest()
        new_hash = hashlib.sha256((SESSION_HASH_SALT + new_session_id).encode('utf-8')).hexdigest()
        expires_at = (datetime.datetime.now()
                      + datetime.timedelta(seconds=TOKEN_LIFETIME)).strftime('%Y-%m-%d %H:%M:%S')
        conn = self.get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('BEGIN IMMEDIATE')
            cursor.execute(
                "SELECT user_login FROM user_sessions "
                "WHERE session_id = ? AND user_id = ? AND is_active = 1 AND expires_at > datetime('now')",
                (old_hash, user_id))
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                return False
            cursor.execute('''
                INSERT INTO user_sessions (session_id, user_id, user_login, expires_at, device_id)
                VALUES (?, ?, ?, ?, ?)
            ''', (new_hash, user_id, row[0], expires_at, device_id))
            cursor.execute('UPDATE user_sessions SET is_active = 0 WHERE session_id = ? AND user_id = ?',
                           (old_hash, user_id))
            conn.commit()
            return True
        finally:
            conn.close()

    def deactivate_device_sessions(self, user_id, device_id):
        conn = self.get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('UPDATE user_sessions SET is_active = 0 WHERE user_id = ? AND device_id = ?',
                           (user_id, device_id))
            conn.commit()
            return cursor.rowcount
        finally:
            conn.close()

    def get_cleanup_interval(self, user_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT cleanup_interval FROM cleanup_settings WHERE user_id = ?', (user_id,))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else 0

    def set_cleanup_interval(self, user_id, interval):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT OR REPLACE INTO cleanup_settings (user_id, cleanup_interval) VALUES (?, ?)
        ''', (user_id, interval))
        if interval == 0:
            cursor.execute('DELETE FROM user_sessions WHERE user_id = ? AND is_active = 0', (user_id,))
        conn.commit()
        conn.close()
        return True

    def deactivate_session_by_hash(self, hashed_session_id, user_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            'UPDATE user_sessions SET is_active = 0 WHERE session_id = ? AND user_id = ?',
            (hashed_session_id, user_id)
        )
        cursor.execute('SELECT cleanup_interval FROM cleanup_settings WHERE user_id = ?', (user_id,))
        cleanup = cursor.fetchone()
        if cleanup and cleanup[0] == 0:
            cursor.execute('DELETE FROM user_sessions WHERE user_id = ? AND is_active = 0', (user_id,))
        conn.commit()
        conn.close()
        return True

    def audit_log_event(self, event_type, user_id=None, extra=None):
        if extra is not None and not isinstance(extra, str):
            extra = json.dumps(extra, separators=(',', ':'))
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            'INSERT INTO audit_log (event_type, user_id, extra) '
            'VALUES (?, ?, ?)',
            (event_type, user_id, extra),
        )
        conn.commit()
        conn.close()

    def user_blob_get(self, user_id, kind):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ciphertext, nonce, version, updated_at '
            'FROM user_encrypted_blobs WHERE user_id = ? AND kind = ?',
            (user_id, kind),
        )
        row = cursor.fetchone()
        conn.close()
        if not row:
            return None
        return {'ciphertext': row[0], 'nonce': row[1],
                'version': row[2], 'updated_at': row[3]}

    def user_blob_put(self, user_id, kind, ciphertext, nonce, expected_version):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('BEGIN IMMEDIATE')
        cursor.execute(
            'SELECT version FROM user_encrypted_blobs '
            'WHERE user_id = ? AND kind = ?',
            (user_id, kind),
        )
        row = cursor.fetchone()
        cur_version = row[0] if row else 0
        if cur_version != expected_version:
            conn.rollback()
            conn.close()
            return False, cur_version
        new_version = cur_version + 1
        cursor.execute('''
            INSERT INTO user_encrypted_blobs
                (user_id, kind, ciphertext, nonce, version, updated_at)
            VALUES (?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(user_id, kind) DO UPDATE SET
                ciphertext = excluded.ciphertext,
                nonce = excluded.nonce,
                version = excluded.version,
                updated_at = excluded.updated_at
        ''', (user_id, kind, ciphertext, nonce, new_version))
        conn.commit()
        conn.close()
        return True, new_version

    def mark_nonce_used(self, nonce, user_id):
        expires_at = datetime.datetime.now() + datetime.timedelta(hours=72)
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "INSERT INTO used_nonces (nonce, user_id, expires_at) VALUES (?, ?, ?)",
                (nonce, user_id, expires_at)
            )
            conn.commit()
            conn.close()
            return True
        except sqlite3.IntegrityError:
            conn.close()
            return False
