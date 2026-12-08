import datetime
import sqlite3
import time

from server.media import storage


class NonceReused(Exception):
    pass


class MessagesDb:
    def existing_devices(self, pairs):
        pairs = list(pairs)
        if not pairs:
            return set()
        conn = self.get_connection()
        cursor = conn.cursor()
        found = set()
        by_user = {}
        for uid, dev in pairs:
            by_user.setdefault(uid, []).append(dev)
        for uid, devs in by_user.items():
            cursor.execute('SELECT device_id FROM devices WHERE user_id = ? AND device_id IN (%s)'
                           % ','.join('?' * len(devs)), [uid] + devs)
            for r in cursor.fetchall():
                found.add((uid, r[0]))
        conn.close()
        return found

    def store_envelopes(self, rows, nonce_user_id=None, nonce=None, file_id=None,
                        access_user_ids=(), archive_entry=None):
        server_ms = int(time.time() * 1000)
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('BEGIN IMMEDIATE')
            if nonce and nonce_user_id is not None:
                expires_at = datetime.datetime.now() + datetime.timedelta(hours=72)
                try:
                    cursor.execute('INSERT INTO used_nonces (nonce, user_id, expires_at) VALUES (?, ?, ?)',
                                   (nonce, nonce_user_id, expires_at))
                except sqlite3.IntegrityError:
                    conn.rollback()
                    raise NonceReused()
            ids = []
            for r in rows:
                cursor.execute('''
                    INSERT INTO messages (
                        message_group_id, sender_user_id, sender_login, sender_device_id,
                        receiver_user_id, receiver_login, target_device_id,
                        wire, file_id, client_timestamp, nonce, server_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (r['message_group_id'], r['sender_user_id'], r['sender_login'], r['sender_device_id'],
                      r['receiver_user_id'], r['receiver_login'], r['target_device_id'],
                      r['wire'], r.get('file_id'), r.get('client_timestamp'), r.get('nonce'), server_ms))
                ids.append(cursor.lastrowid)
            if file_id and rows:
                self.mark_file_referenced(cursor, file_id, access_user_ids)
            if archive_entry:
                self._archive_insert_cursor(cursor, archive_entry['user_id'], archive_entry['peer_handle'],
                                            archive_entry['ciphertext'], archive_entry['nonce'],
                                            archive_entry.get('message_group_id'), server_ms)
            conn.commit()
            out = []
            if ids:
                cursor.execute('SELECT id, message_group_id, sender_user_id, sender_login, sender_device_id, '
                               'receiver_user_id, receiver_login, target_device_id, file_id, timestamp, '
                               'client_timestamp, server_ms FROM messages WHERE id IN (%s) ORDER BY id'
                               % ','.join('?' * len(ids)), ids)
                out = [dict(x) for x in cursor.fetchall()]
            return server_ms, out
        finally:
            conn.close()

    def get_inbox_for_device(self, viewer_user_id, viewer_device_id, since_id=0, limit=200):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT id, message_group_id, sender_user_id, sender_login, sender_device_id,
                   receiver_user_id, receiver_login, target_device_id, wire, file_id,
                   client_timestamp, server_ms
            FROM messages
            WHERE receiver_user_id = ? AND target_device_id = ? AND id > ?
            ORDER BY id ASC
            LIMIT ?
        ''', (viewer_user_id, viewer_device_id, since_id, limit + 1))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        has_more = len(rows) > limit
        return rows[:limit], has_more

    def get_sealed_messages_for_device(self, viewer_user_id, viewer_device_id,
                                       since_id=0, limit=500):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT * FROM messages
            WHERE id > ?
              AND target_device_id = ?
              AND receiver_user_id = ?
              AND sender_user_id = 0
            ORDER BY id ASC
            LIMIT ?
        ''', (since_id, viewer_device_id, viewer_user_id, limit))
        rows = cursor.fetchall()
        conn.close()
        return [dict(r) for r in rows] if rows else []

    def get_messages_for_device(self, viewer_user_id, viewer_device_id,
                                peer_user_id, since_id=0, limit=200):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT m.*, su.username AS sender_name
            FROM messages m
            JOIN users su ON m.sender_user_id = su.user_id
            WHERE m.id > ?
              AND m.target_device_id = ?
              AND ((m.receiver_user_id = ? AND m.sender_user_id = ?)
                OR (m.receiver_user_id = ? AND m.sender_user_id = ?))
            ORDER BY m.id ASC
            LIMIT ?
        ''', (since_id, viewer_device_id,
              viewer_user_id, peer_user_id,
              peer_user_id, viewer_user_id,
              limit))
        rows = cursor.fetchall()
        conn.close()
        return [dict(r) for r in rows] if rows else []

    def _archive_insert_cursor(self, cursor, user_id, peer_handle, ciphertext, nonce, message_group_id,
                               server_ms=None):
        if message_group_id:
            cursor.execute(
                'SELECT archive_id FROM archive WHERE user_id = ? AND peer_handle = ? AND message_group_id = ? LIMIT 1',
                (user_id, peer_handle, message_group_id))
            existing = cursor.fetchone()
            if existing:
                return existing[0]
        cursor.execute('''
            INSERT INTO archive (user_id, peer_handle, ciphertext, nonce,
                                 message_group_id, server_ms)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (user_id, peer_handle, ciphertext, nonce, message_group_id, server_ms))
        return cursor.lastrowid

    def archive_insert_many(self, user_id, entries):
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('BEGIN IMMEDIATE')
            ids = [self._archive_insert_cursor(cursor, user_id, e['peer_handle'], e['ciphertext'], e['nonce'],
                                               e.get('message_group_id'), e.get('server_ms')) for e in entries]
            conn.commit()
            return ids
        finally:
            conn.close()

    def archive_fetch(self, user_id, peer_handle=None, since_archive_id=0, limit=500):
        conn = self.get_connection()
        cursor = conn.cursor()
        if peer_handle is None:
            cursor.execute('''
                SELECT archive_id, peer_handle, ciphertext, nonce, message_group_id, created_at, server_ms
                FROM archive WHERE user_id = ? AND archive_id > ?
                ORDER BY archive_id ASC LIMIT ?
            ''', (user_id, since_archive_id, limit))
        else:
            cursor.execute('''
                SELECT archive_id, peer_handle, ciphertext, nonce, message_group_id, created_at, server_ms
                FROM archive WHERE user_id = ? AND peer_handle = ? AND archive_id > ?
                ORDER BY archive_id ASC LIMIT ?
            ''', (user_id, peer_handle, since_archive_id, limit))
        rows = cursor.fetchall()
        conn.close()
        return [dict(r) for r in rows] if rows else []

    def delete_message_group(self, message_group_id, caller_user_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        removed = []
        try:
            cursor.execute('SELECT DISTINCT sender_user_id, receiver_user_id, receiver_login, target_device_id, file_id FROM messages WHERE message_group_id = ?', (message_group_id,))
            rows = cursor.fetchall()
            if not rows:
                return None
            participants = set()
            for r in rows:
                participants.add(r['sender_user_id'])
                participants.add(r['receiver_user_id'])
            if caller_user_id not in participants:
                return False
            targets = [(r['receiver_user_id'], r['target_device_id']) for r in rows]
            sender_ids = set(r['sender_user_id'] for r in rows)
            if sender_ids:
                q = 'SELECT user_id, device_id FROM devices WHERE user_id IN (%s)' % ','.join('?' * len(sender_ids))
                cursor.execute(q, tuple(sender_ids))
                have = set(targets)
                for dr in cursor.fetchall():
                    t = (dr['user_id'], dr['device_id'])
                    if t not in have:
                        targets.append(t)
                        have.add(t)
            file_ids = set(r['file_id'] for r in rows if r['file_id'])
            cursor.execute('DELETE FROM messages WHERE message_group_id = ?', (message_group_id,))
            cursor.execute('DELETE FROM archive WHERE message_group_id = ?', (message_group_id,))
            removed = self.delete_files_unreferenced(cursor, file_ids)
            conn.commit()
        finally:
            conn.close()
        for sp in removed:
            storage.remove(sp)
        return targets

    def clear_conversation(self, a, b):
        conn = self.get_connection()
        cursor = conn.cursor()
        removed = []
        try:
            cursor.execute(
                'SELECT DISTINCT message_group_id FROM messages '
                'WHERE (sender_user_id = ? AND receiver_user_id = ?) OR (sender_user_id = ? AND receiver_user_id = ?)',
                (a, b, b, a))
            mgids = [r[0] for r in cursor.fetchall()]
            file_ids = set()
            for i in range(0, len(mgids), 400):
                part = mgids[i:i + 400]
                ph = ','.join('?' * len(part))
                cursor.execute('SELECT DISTINCT file_id FROM messages WHERE file_id IS NOT NULL AND message_group_id IN (%s)' % ph, part)
                file_ids.update(r[0] for r in cursor.fetchall())
                cursor.execute('DELETE FROM messages WHERE message_group_id IN (%s)' % ph, part)
            removed = self.delete_files_unreferenced(cursor, file_ids)
            conn.commit()
        finally:
            conn.close()
        for sp in removed:
            storage.remove(sp)
        return len(mgids)
