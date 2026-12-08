import io
import json
import hashlib
import hmac
import os
import time

from PIL import Image

from server.config import MAX_FILE_BYTES, MAX_UPLOAD_BYTES, MIN_FREE_DISK_BYTES, USER_STORAGE_QUOTA_BYTES, _free_disk_bytes
from server.media import storage

META_COLUMNS = ('id, uploaded_by, storage_path, is_complete, file_size, file_name, file_type, '
                'nonce_file, nonce_thumbnail, is_image_only, layout, uploaded_at, ref_at')


class MediaDb:
    def append_file_chunk(self, file_id, uploaded_by, chunk, expected):
        conn = self.get_connection()
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT uploaded_by, storage_path, is_complete FROM files WHERE id = ? AND deleted_at IS NULL', (file_id,)).fetchone()
            if not row or not row['storage_path']:
                return None, 'Файл не найден', 404
            if row['uploaded_by'] != uploaded_by:
                return None, 'Нет прав', 403
            if row['is_complete']:
                return None, 'Загрузка уже завершена', 409
            full = storage._storage_full_path(row['storage_path'])
            if not full:
                return None, 'Битый путь', 400
            with open(full, 'r+b') as target:
                target.seek(0, os.SEEK_END)
                size = target.tell()
                if expected is not None:
                    if expected < 0:
                        return None, 'Не то смещение', 400
                    if size == expected + len(chunk):
                        target.seek(expected)
                        previous = target.read(len(chunk))
                        if not hmac.compare_digest(hashlib.sha256(previous).digest(), hashlib.sha256(chunk).digest()):
                            return None, 'Конфликт фрагмента загрузки', 409
                        return {'success': True, 'received': size, 'duplicate': True}, None, 200
                    if size != expected:
                        return None, 'Рассинхрон загрузки', 409
                if size + len(chunk) > MAX_UPLOAD_BYTES:
                    return None, 'Файл слишком большой', 413
                free = _free_disk_bytes(os.path.dirname(full))
                if free is not None and free - len(chunk) < MIN_FREE_DISK_BYTES:
                    return None, 'На сервере недостаточно места', 507
                if USER_STORAGE_QUOTA_BYTES > 0:
                    used = conn.execute('SELECT COALESCE(SUM(file_size), 0) FROM files WHERE uploaded_by = ? AND deleted_at IS NULL', (uploaded_by,)).fetchone()[0]
                    if used + len(chunk) > USER_STORAGE_QUOTA_BYTES:
                        return None, 'Превышен лимит хранилища аккаунта', 413
                target.seek(0, os.SEEK_END)
                target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            conn.execute('UPDATE files SET file_size = ? WHERE id = ?', (size + len(chunk), file_id))
            conn.commit()
            return {'success': True, 'received': size + len(chunk)}, None, 200
        except OSError:
            return None, 'Не удалось сохранить фрагмент', 507
        finally:
            conn.close()

    def file_upload_existing(self, uploaded_by, upload_key, digest):
        conn = self.get_connection()
        try:
            row = conn.execute('SELECT u.digest, u.file_id FROM file_upload_keys u JOIN files f ON f.id = u.file_id WHERE u.uploaded_by = ? AND u.upload_key = ? AND f.deleted_at IS NULL', (uploaded_by, upload_key)).fetchone()
            if not row:
                return None
            return (True, row['file_id']) if row['digest'] == digest else (False, 'Конфликт загрузки')
        finally:
            conn.close()

    def save_file(self, file_data, file_name, file_type, uploaded_by,
                  nonce_file, is_image_only=False,
                  thumbnail_data=None, nonce_thumbnail=None, upload_key=None, upload_digest=None):
        file_size = len(file_data)
        if file_size > MAX_FILE_BYTES + 16:
            return False, "Файл слишком большой (максимум 10MB)"
        name = storage.new_storage_name()
        storage.write_atomic(name, file_data)
        conn = self.get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('BEGIN IMMEDIATE')
            if upload_key:
                previous = cursor.execute('SELECT u.digest, u.file_id FROM file_upload_keys u JOIN files f ON f.id = u.file_id WHERE u.uploaded_by = ? AND u.upload_key = ? AND f.deleted_at IS NULL', (uploaded_by, upload_key)).fetchone()
                if previous:
                    conn.rollback()
                    storage.remove(name)
                    return (True, previous['file_id']) if previous['digest'] == upload_digest else (False, 'Конфликт загрузки')
                cursor.execute('DELETE FROM file_upload_keys WHERE uploaded_by = ? AND upload_key = ?', (uploaded_by, upload_key))
            cursor.execute('''
                INSERT INTO files (
                    file_name, file_type, file_size, file_data, thumbnail_data,
                    nonce_file, nonce_thumbnail, uploaded_by, is_image_only,
                    storage_path, is_complete, layout
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'blob')
            ''', (file_name, file_type, file_size, b'', thumbnail_data,
                  nonce_file, nonce_thumbnail, uploaded_by,
                  1 if is_image_only else 0, name))
            file_id = cursor.lastrowid
            if upload_key:
                cursor.execute('INSERT INTO file_upload_keys(uploaded_by, upload_key, digest, file_id) VALUES (?, ?, ?, ?)', (uploaded_by, upload_key, upload_digest, file_id))
            conn.commit()
        except Exception:
            storage.remove(name)
            raise
        finally:
            conn.close()
        return True, file_id

    def create_pending_file(self, file_name, file_type, uploaded_by, nonce_file,
                            is_image_only=False):
        name = storage.new_storage_name()
        storage.create_empty(name)
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO files (file_name, file_type, file_size, file_data,
                               nonce_file, uploaded_by, is_image_only,
                               storage_path, is_complete, layout)
            VALUES (?, ?, 0, ?, ?, ?, ?, ?, 0, 'chunked')
        ''', (file_name, file_type, b'', nonce_file, uploaded_by,
              1 if is_image_only else 0, name))
        file_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return file_id, name

    def get_file_row(self, file_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT ' + META_COLUMNS + ' FROM files WHERE id = ? AND deleted_at IS NULL', (file_id,))
        row = cursor.fetchone()
        conn.close()
        return dict(row) if row else None

    def get_file_meta(self, file_id):
        return self.get_file_row(file_id)

    def get_files_meta(self, file_ids):
        ids = sorted({int(x) for x in file_ids if x})
        if not ids:
            return {}
        conn = self.get_connection()
        cursor = conn.cursor()
        out = {}
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            cursor.execute('SELECT ' + META_COLUMNS + ' FROM files WHERE deleted_at IS NULL AND id IN (%s)'
                           % ','.join('?' * len(part)), part)
            for r in cursor.fetchall():
                out[r['id']] = dict(r)
        conn.close()
        return out

    def finish_file(self, file_id, size, thumbnail_data=None, nonce_thumbnail=None):
        conn = self.get_connection()
        cursor = conn.cursor()
        if thumbnail_data is not None:
            cursor.execute('UPDATE files SET file_size = ?, is_complete = 1, '
                           'thumbnail_data = ?, nonce_thumbnail = ? WHERE id = ?',
                           (size, thumbnail_data, nonce_thumbnail, file_id))
        else:
            cursor.execute('UPDATE files SET file_size = ?, is_complete = 1 WHERE id = ?',
                           (size, file_id))
        conn.commit()
        conn.close()
        return True

    def _generate_thumbnail(self, image_data, max_size=(200, 200)):
        img = Image.open(io.BytesIO(image_data))
        img.thumbnail(max_size, Image.Resampling.LANCZOS)
        if img.mode in ('RGBA', 'LA', 'P'):
            img = img.convert('RGB')
        output = io.BytesIO()
        img.save(output, format='JPEG', quality=70, optimize=True)
        return output.getvalue()

    def get_file(self, file_id, include_data=True, include_thumbnail=True):
        conn = self.get_connection()
        cursor = conn.cursor()
        cols = META_COLUMNS
        if include_thumbnail:
            cols += ', thumbnail_data'
        cursor.execute('SELECT ' + cols + ' FROM files WHERE id = ? AND deleted_at IS NULL', (file_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            return None
        file = dict(row)
        file.setdefault('thumbnail_data', None)
        file['file_data'] = None
        if include_data and file.get('layout') == 'dbblob':
            cursor.execute('SELECT file_data FROM files WHERE id = ?', (file_id,))
            r = cursor.fetchone()
            file['file_data'] = r[0] if r else None
        conn.close()
        if include_data and file.get('layout') == 'blob':
            file['file_data'] = storage.read_bytes(file.get('storage_path'))
        return file

    def user_can_access_file(self, user_id, login, file_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT uploaded_by FROM files WHERE id = ? AND deleted_at IS NULL', (file_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            return False
        if row[0] == login:
            conn.close()
            return True
        cursor.execute('SELECT 1 FROM file_access WHERE file_id = ? AND user_id = ?', (file_id, user_id))
        ok = cursor.fetchone() is not None
        if not ok:
            cursor.execute(
                'SELECT 1 FROM messages WHERE file_id = ? '
                'AND (sender_user_id = ? OR receiver_user_id = ?) LIMIT 1',
                (file_id, user_id, user_id),
            )
            ok = cursor.fetchone() is not None
        if not ok:
            cursor.execute(
                'SELECT 1 FROM story_items si JOIN story_keys sk ON sk.story_id = si.story_id '
                'WHERE si.file_id = ? AND sk.recipient_user_id = ? LIMIT 1',
                (file_id, user_id),
            )
            ok = cursor.fetchone() is not None
        conn.close()
        return ok

    def get_file_thumbnail(self, file_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT thumbnail_data FROM files WHERE id = ? AND deleted_at IS NULL', (file_id,))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else None

    def mark_file_referenced(self, cursor, file_id, user_ids):
        if not file_id:
            return
        cursor.execute('UPDATE files SET ref_at = ? WHERE id = ?', (time.time(), file_id))
        for uid in {int(u) for u in user_ids if u}:
            cursor.execute('INSERT OR IGNORE INTO file_access (file_id, user_id) VALUES (?, ?)', (file_id, uid))

    def register_platform_file(self, cursor, storage_path, name, file_type, uploaded_by, size):
        cursor.execute('INSERT INTO files (file_name,file_type,file_size,file_data,nonce_file,uploaded_by,'
                       "is_image_only,storage_path,is_complete,layout,ref_at) VALUES (?,?,?,?,'',?,0,?,1,'blob',?)",
                       (name, file_type, int(size), b'', uploaded_by, storage_path, time.time()))
        return cursor.lastrowid

    def storage_used_by(self, login):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT COALESCE(SUM(file_size), 0) FROM files WHERE uploaded_by = ? AND deleted_at IS NULL', (login,))
        n = cursor.fetchone()[0]
        conn.close()
        return int(n or 0)

    def delete_files_unreferenced(self, cursor, file_ids):
        removed = []
        for fid in set(file_ids):
            cursor.execute('SELECT COUNT(*) FROM messages WHERE file_id = ?', (fid,))
            if cursor.fetchone()[0]:
                continue
            cursor.execute('SELECT 1 FROM story_items WHERE file_id = ? LIMIT 1', (fid,))
            if cursor.fetchone():
                continue
            cursor.execute('SELECT 1 FROM videos WHERE deleted_at IS NULL AND '
                           '(source_file_id = ? OR cover_file_id = ? OR board_file_id = ?) LIMIT 1', (fid, fid, fid))
            if cursor.fetchone():
                continue
            cursor.execute('SELECT 1 FROM video_variants vv JOIN videos v ON v.id = vv.video_id '
                           'WHERE vv.file_id = ? AND v.deleted_at IS NULL LIMIT 1', (fid,))
            if cursor.fetchone():
                continue
            cursor.execute('SELECT 1 FROM channels WHERE deleted_at IS NULL AND avatar_file_id = ? '
                           'UNION ALL SELECT 1 FROM groups WHERE deleted_at IS NULL AND avatar_file_id = ? LIMIT 1', (fid, fid))
            if cursor.fetchone():
                continue
            cursor.execute('SELECT 1 FROM file_access WHERE file_id = ? LIMIT 1', (fid,))
            if cursor.fetchone():
                continue
            referenced = False
            for table, column in (('channel_posts', 'attachments'), ('channels', 'settings')):
                cursor.execute('SELECT ' + column + ' FROM ' + table + ' WHERE deleted_at IS NULL AND ' + column + ' LIKE ?', ('%' + str(fid) + '%',))
                while not referenced:
                    batch = cursor.fetchmany(128)
                    if not batch:
                        break
                    for row in batch:
                        try:
                            value = json.loads(row[0])
                            if isinstance(value, list):
                                referenced = any(isinstance(item, dict) and str(item.get('file_id')) == str(fid) for item in value)
                            elif isinstance(value, dict):
                                referenced = str(value.get('banner_file_id')) == str(fid)
                        except (ValueError, TypeError):
                            continue
                        if referenced:
                            break
                if referenced:
                    break
            if referenced:
                continue
            cursor.execute('SELECT storage_path FROM files WHERE id = ?', (fid,))
            fr = cursor.fetchone()
            if fr and fr[0]:
                removed.append(fr[0])
            cursor.execute('DELETE FROM file_access WHERE file_id = ?', (fid,))
            cursor.execute('DELETE FROM files WHERE id = ?', (fid,))
        return removed
