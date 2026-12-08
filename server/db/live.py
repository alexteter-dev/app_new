import time


class LiveDb:
    def live_row(self, stream_id):
        conn = self.get_connection()
        try:
            row = conn.execute('SELECT * FROM live_streams WHERE id = ?', (stream_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def live_list(self, channel_id=None, before=None, owner_user_id=None):
        conn = self.get_connection()
        try:
            sql = ('SELECT s.* FROM live_streams s JOIN channels c ON c.id = s.channel_id '
                   'WHERE c.is_public = 1 AND c.deleted_at IS NULL ')
            args = []
            if owner_user_id is None:
                sql += "AND s.state IN ('starting', 'live') AND s.heartbeat_ms > ? "
                args.append(int(time.time() * 1000) - 45000)
            else:
                sql += 'AND s.owner_user_id = ? '
                args.append(int(owner_user_id))
            sql += 'AND (? IS NULL OR s.channel_id = ?) AND (? IS NULL OR s.id < ?) ORDER BY s.id DESC LIMIT 41'
            rows = conn.execute(sql, args + [channel_id, channel_id, before, before]).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def live_start(self, channel_id, owner, title, mime):
        conn = self.get_connection()
        try:
            conn.execute('BEGIN IMMEDIATE')
            ms = int(time.time() * 1000)
            conn.execute("UPDATE live_streams SET state = 'ended', ended_ms = ?, error = 'Соединение автора потеряно' WHERE state IN ('starting', 'live') AND heartbeat_ms < ?", (ms, ms - 45000))
            active = conn.execute("SELECT owner_user_id, channel_id FROM live_streams WHERE state IN ('starting', 'live')").fetchall()
            if len(active) >= 2 or any(row['owner_user_id'] == owner or row['channel_id'] == channel_id for row in active):
                return None, 'Уже идёт эфир или достигнут лимит одновременных эфиров'
            cursor = conn.execute("INSERT INTO live_streams(channel_id, owner_user_id, title, mime, state, created_ms, heartbeat_ms) VALUES (?, ?, ?, ?, 'starting', ?, ?)", (channel_id, owner, title, mime, ms, ms))
            conn.commit()
            return cursor.lastrowid, None
        finally:
            conn.close()

    def live_change(self, stream_id, **fields):
        allowed = {'state', 'ended_ms', 'error', 'consumed_seq', 'heartbeat_ms'}
        if not fields or set(fields) - allowed:
            raise ValueError('Не те поля эфира')
        conn = self.get_connection()
        try:
            guard = " AND state IN ('starting', 'live')" if fields.get('state') in ('starting', 'live') else ''
            conn.execute('UPDATE live_streams SET ' + ', '.join(key + ' = ?' for key in fields) + ' WHERE id = ?' + guard, (*fields.values(), stream_id))
            conn.commit()
        finally:
            conn.close()
