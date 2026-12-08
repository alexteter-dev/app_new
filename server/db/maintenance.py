import datetime
import os
import sqlite3
import time

from server.config import (ABANDONED_UPLOAD_HOURS, AUDIT_RETENTION_DAYS, INACTIVE_SESSION_RETENTION_DAYS,
                           LOGIN_ATTEMPT_RETENTION_DAYS, RETENTION_BATCH)
from server.media import storage


class MaintenanceDb:
    def cleanup_expired_sessions(self):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT DISTINCT user_id FROM user_sessions
            WHERE expires_at < datetime('now') AND is_active = 1
        ''')
        expired_users = cursor.fetchall()
        for user in expired_users:
            user_id = user[0]
            cursor.execute('SELECT cleanup_interval FROM cleanup_settings WHERE user_id = ?', (user_id,))
            cleanup = cursor.fetchone()
            if cleanup and cleanup[0] == 0:
                cursor.execute('DELETE FROM user_sessions WHERE user_id = ? AND expires_at < datetime("now")',
                               (user_id,))
            else:
                cursor.execute('''
                    UPDATE user_sessions SET is_active = 0
                    WHERE user_id = ? AND expires_at < datetime("now")
                ''', (user_id,))
        conn.commit()
        conn.close()

    def cleanup_used_nonces(self):
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM used_nonces WHERE expires_at < ?", (datetime.datetime.now().isoformat(),))
        conn.commit()
        conn.close()

    def cleanup_expired_pairings(self):
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("DELETE FROM device_pairings WHERE expires_at < ?", (datetime.datetime.now().isoformat(),))
            conn.commit()
        except sqlite3.OperationalError:
            pass
        conn.close()

    def cleanup_expired_opaque_login_states(self):
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM opaque_login_states WHERE expires_at < ?", (datetime.datetime.now().isoformat(),))
        conn.commit()
        conn.close()

    def cleanup_old_signed_prekeys(self):
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                DELETE FROM device_signed_prekeys
                WHERE created_at < datetime('now', '-14 days')
                  AND (user_id, device_id, spk_id) NOT IN (
                    SELECT user_id, device_id, MAX(spk_id)
                    FROM device_signed_prekeys
                    GROUP BY user_id, device_id
                  )
            """)
            conn.commit()
        except sqlite3.OperationalError:
            pass
        conn.close()

    def cleanup_abandoned_uploads(self):
        conn = self.get_connection()
        cursor = conn.cursor()
        paths = []
        try:
            cursor.execute(
                "SELECT id, storage_path FROM files "
                "WHERE is_complete = 0 AND uploaded_at < datetime('now', ?) LIMIT ?",
                ('-%d hours' % ABANDONED_UPLOAD_HOURS, RETENTION_BATCH))
            rows = cursor.fetchall()
            for r in rows:
                if r[1]:
                    paths.append(r[1])
                cursor.execute('DELETE FROM file_access WHERE file_id = ?', (r[0],))
                cursor.execute('DELETE FROM files WHERE id = ?', (r[0],))
            conn.commit()
        except sqlite3.OperationalError:
            pass
        conn.close()
        for sp in paths:
            storage.remove(sp)
        return len(paths)

    def scan_orphan_disk_files(self, min_age_seconds=86400):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT storage_path FROM files WHERE storage_path IS NOT NULL')
        known = {str(x[0]) for x in cursor.fetchall() if x[0]}
        conn.close()
        removed = 0
        for full in storage.orphan_disk_files(known, min_age_seconds):
            try:
                os.remove(full)
                removed += 1
            except OSError:
                pass
        return removed

    def cleanup_offline_connections(self):
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM active_connections WHERE last_ping < datetime('now', '-5 minutes')")
        conn.commit()
        conn.close()

    def expire_stories(self):
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE story_items SET active = 0 WHERE active = 1 AND expires_at <= datetime('now')")
            cursor.execute("UPDATE stories SET active = 0 WHERE active = 1 AND expires_at <= datetime('now')")
            conn.commit()
        except sqlite3.OperationalError:
            pass
        conn.close()

    def purge_old_messages(self, days, batch=RETENTION_BATCH, budget_seconds=20.0):
        if days <= 0:
            return 0
        total = 0
        deadline = time.time() + budget_seconds
        while time.time() < deadline:
            conn = self.get_connection()
            try:
                cur = conn.execute(
                    "DELETE FROM messages WHERE id IN (SELECT id FROM messages WHERE timestamp < datetime('now', ?) LIMIT ?)",
                    ('-%d days' % days, batch))
                n = cur.rowcount
                conn.commit()
            finally:
                conn.close()
            total += n
            if n < batch:
                break
            time.sleep(0.05)
        return total

    def _quarantine_rows(self, sql, params):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(sql, params)
        rows = [(r[0], r[1]) for r in cursor.fetchall()]
        conn.close()
        moved = 0
        for fid, sp in rows:
            ok = storage.move_to_trash(sp) if sp else True
            conn = self.get_connection()
            try:
                conn.execute('UPDATE files SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL', (time.time(), fid))
                conn.commit()
            finally:
                conn.close()
            if ok:
                moved += 1
        return moved

    def quarantine_unsent_files(self, days, batch=RETENTION_BATCH):
        if days <= 0:
            return 0
        return self._quarantine_rows(
            "SELECT id, storage_path FROM files WHERE deleted_at IS NULL AND is_complete = 1 AND ref_at IS NULL "
            "AND layout IN ('blob', 'chunked') AND uploaded_at < datetime('now', ?) "
            "AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.file_id = files.id) "
            "AND NOT EXISTS (SELECT 1 FROM story_items si WHERE si.file_id = files.id) LIMIT ?",
            ('-%d days' % days, batch))

    def quarantine_story_media(self, days, batch=RETENTION_BATCH):
        if days <= 0:
            return 0
        return self._quarantine_rows(
            "SELECT f.id, f.storage_path FROM files f WHERE f.deleted_at IS NULL AND f.layout IN ('blob', 'chunked') "
            "AND EXISTS (SELECT 1 FROM story_items si WHERE si.file_id = f.id) "
            "AND NOT EXISTS (SELECT 1 FROM story_items si WHERE si.file_id = f.id AND si.expires_at >= datetime('now', ?)) "
            "AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.file_id = f.id) "
            "AND NOT EXISTS (SELECT 1 FROM file_access fa WHERE fa.file_id = f.id) LIMIT ?",
            ('-%d days' % days, batch))

    def purge_trash(self, days, batch=RETENTION_BATCH):
        cutoff = time.time() - days * 86400
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT id, storage_path FROM files WHERE deleted_at IS NOT NULL AND deleted_at < ? LIMIT ?',
                       (cutoff, batch))
        rows = [(r[0], r[1]) for r in cursor.fetchall()]
        for fid, _ in rows:
            cursor.execute('DELETE FROM file_access WHERE file_id = ?', (fid,))
            cursor.execute('DELETE FROM files WHERE id = ?', (fid,))
        conn.commit()
        conn.close()
        for _, sp in rows:
            if sp:
                storage.remove_trash(sp)
        return len(rows)

    def restore_file(self, file_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT storage_path FROM files WHERE id = ? AND deleted_at IS NOT NULL', (file_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            return False
        if row[0] and not storage.restore_from_trash(row[0]):
            conn.close()
            return False
        cursor.execute('UPDATE files SET deleted_at = NULL WHERE id = ?', (file_id,))
        conn.commit()
        conn.close()
        return True

    def purge_misc(self):
        out = {}
        conn = self.get_connection()
        try:
            out['audit'] = conn.execute("DELETE FROM audit_log WHERE ts < datetime('now', ?)",
                                        ('-%d days' % AUDIT_RETENTION_DAYS,)).rowcount
            out['sessions'] = conn.execute("DELETE FROM user_sessions WHERE is_active = 0 AND last_used_at < datetime('now', ?)",
                                           ('-%d days' % INACTIVE_SESSION_RETENTION_DAYS,)).rowcount
            cutoff = (datetime.datetime.now() - datetime.timedelta(days=LOGIN_ATTEMPT_RETENTION_DAYS)).isoformat()
            out['login_attempts'] = conn.execute(
                "DELETE FROM login_attempts WHERE last_attempt < ? AND (blocked_until IS NULL OR blocked_until < ?)",
                (cutoff, datetime.datetime.now().isoformat())).rowcount
            conn.commit()
        finally:
            conn.close()
        return out

    def migrate_blob_batch(self, batch=8):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM files WHERE layout = 'dbblob' AND deleted_at IS NULL LIMIT ?", (batch,))
        ids = [r[0] for r in cursor.fetchall()]
        conn.close()
        moved = 0
        for fid in ids:
            conn = self.get_connection()
            try:
                row = conn.execute("SELECT file_data FROM files WHERE id = ? AND layout = 'dbblob'", (fid,)).fetchone()
            finally:
                conn.close()
            if not row:
                continue
            data = row[0] or b''
            name = storage.new_storage_name()
            storage.write_atomic(name, data)
            conn = self.get_connection()
            try:
                cur = conn.execute("UPDATE files SET storage_path = ?, layout = 'blob', file_data = x'' "
                                   "WHERE id = ? AND layout = 'dbblob'", (name, fid))
                conn.commit()
                changed = cur.rowcount
            finally:
                conn.close()
            if changed:
                moved += 1
            else:
                storage.remove(name)
        conn = self.get_connection()
        try:
            left = conn.execute("SELECT COUNT(*) FROM files WHERE layout = 'dbblob' AND deleted_at IS NULL").fetchone()[0]
        finally:
            conn.close()
        return moved, left

    def db_space(self):
        conn = self.get_connection()
        try:
            page_size = conn.execute('PRAGMA page_size').fetchone()[0]
            pages = conn.execute('PRAGMA page_count').fetchone()[0]
            free = conn.execute('PRAGMA freelist_count').fetchone()[0]
            auto = conn.execute('PRAGMA auto_vacuum').fetchone()[0]
        finally:
            conn.close()
        return {'page_size': page_size, 'pages': pages, 'free_pages': free, 'auto_vacuum': auto,
                'bytes': page_size * pages, 'free_bytes': page_size * free}

    def incremental_vacuum(self, pages=4000):
        info = self.db_space()
        if info['auto_vacuum'] != 2 or info['free_pages'] == 0:
            return 0
        conn = self.get_connection()
        try:
            conn.execute('PRAGMA incremental_vacuum(%d)' % int(pages))
            conn.commit()
        finally:
            conn.close()
        return min(pages, info['free_pages'])

    def storage_totals(self):
        conn = self.get_connection()
        try:
            row = conn.execute("SELECT COUNT(*), COALESCE(SUM(file_size), 0) FROM files WHERE deleted_at IS NULL").fetchone()
            trash = conn.execute("SELECT COUNT(*), COALESCE(SUM(file_size), 0) FROM files WHERE deleted_at IS NOT NULL").fetchone()
            dbblob = conn.execute("SELECT COUNT(*) FROM files WHERE layout = 'dbblob'").fetchone()[0]
            msgs = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        finally:
            conn.close()
        return {'files': row[0], 'file_bytes': row[1], 'trash_files': trash[0], 'trash_bytes': trash[1],
                'dbblob_files': dbblob, 'messages': msgs}

    def rooms_and_recs_cleanup(self, room_log_days, room_ended_days, watch_days, imp_days,
                               snapshot_ttl_ms):
        import time as _t
        now = int(_t.time() * 1000)
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('DELETE FROM room_log WHERE created_ms < ?', (now - room_log_days * 86400000,))
            gone = cur.rowcount
            cur.execute("DELETE FROM room_keys WHERE room_id IN (SELECT id FROM rooms WHERE state = 'ended' "
                        'AND ended_ms < ?)', (now - room_ended_days * 86400000,))
            gone += cur.rowcount
            cur.execute("DELETE FROM room_members WHERE room_id IN (SELECT id FROM rooms WHERE state = 'ended' "
                        'AND ended_ms < ?)', (now - room_ended_days * 86400000,))
            gone += cur.rowcount
            cur.execute("DELETE FROM rooms WHERE state = 'ended' AND ended_ms < ?",
                        (now - room_ended_days * 86400000,))
            gone += cur.rowcount
            cur.execute('DELETE FROM watch_events WHERE created_ms < ?', (now - watch_days * 86400000,))
            gone += cur.rowcount
            cur.execute('DELETE FROM impressions WHERE created_ms < ?', (now - imp_days * 86400000,))
            gone += cur.rowcount
            cur.execute('DELETE FROM feed_snapshots WHERE created_ms < ?', (now - snapshot_ttl_ms,))
            gone += cur.rowcount
            cur.execute('DELETE FROM search_history WHERE created_ms < ?', (now - 90 * 86400000,))
            gone += cur.rowcount
            conn.commit()
            return gone
        finally:
            conn.close()
