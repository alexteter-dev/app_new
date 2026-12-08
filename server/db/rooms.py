import time


def now_ms():
    return int(time.time() * 1000)


def row_id(value):
    try:
        out = int(value)
    except (TypeError, ValueError):
        return None
    return out if out > 0 else None


ROOM_COLUMNS = ('id, scope_kind, scope_id, title, mode, owner_user_id, owner_login, epoch, state, '
                'mute_new, created_ms, ended_ms')


class RoomsDb:
    def room_row(self, room_id):
        rid = row_id(room_id)
        if rid is None:
            return None
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + ROOM_COLUMNS + ' FROM rooms WHERE id = ?', (rid,))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def room_live(self, scope_kind, scope_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + ROOM_COLUMNS + " FROM rooms WHERE scope_kind = ? AND scope_id = ? "
                        "AND state = 'live' ORDER BY id DESC LIMIT 1",
                        (str(scope_kind), int(scope_id)))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def room_create(self, scope_kind, scope_id, title, mode, owner):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            cur.execute('SELECT id FROM rooms WHERE scope_kind = ? AND scope_id = ? '
                        "AND state = 'live' LIMIT 1", (str(scope_kind), int(scope_id)))
            row = cur.fetchone()
            if row:
                conn.commit()
                return row[0], True
            ms = now_ms()
            cur.execute('INSERT INTO rooms (scope_kind, scope_id, title, mode, owner_user_id, '
                        "owner_login, epoch, state, mute_new, created_ms, ended_ms) "
                        "VALUES (?, ?, ?, ?, ?, ?, 1, 'live', 0, ?, 0)",
                        (str(scope_kind), int(scope_id), str(title or '')[:64], str(mode or 'all'),
                         owner['user_id'], owner['login'], ms))
            rid = cur.lastrowid
            cur.execute('INSERT OR REPLACE INTO room_members (room_id, user_id, login, role, muted, '
                        'hand, joined_ms, left_ms) VALUES (?, ?, ?, ?, 0, 0, ?, 0)',
                        (rid, owner['user_id'], owner['login'], 'host', ms))
            conn.commit()
            return rid, False
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def room_join(self, room_id, user, role, muted):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT role, muted FROM room_members WHERE room_id = ? AND user_id = ? '
                        'AND left_ms = 0', (int(room_id), user['user_id']))
            old = cur.fetchone()
            if old:
                conn.commit()
                return False
            cur.execute('INSERT INTO room_members (room_id, user_id, login, role, muted, hand, '
                        'joined_ms, left_ms) VALUES (?, ?, ?, ?, ?, 0, ?, 0) '
                        'ON CONFLICT(room_id, user_id) DO UPDATE SET role = excluded.role, '
                        'muted = excluded.muted, hand = 0, joined_ms = excluded.joined_ms, left_ms = 0',
                        (int(room_id), user['user_id'], user['login'], str(role), 1 if muted else 0,
                         now_ms()))
            conn.commit()
            return True
        finally:
            conn.close()

    def room_leave(self, room_id, user_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('UPDATE room_members SET left_ms = ?, hand = 0 WHERE room_id = ? '
                        'AND user_id = ? AND left_ms = 0', (now_ms(), int(room_id), int(user_id)))
            changed = cur.rowcount > 0
            conn.commit()
            return changed
        finally:
            conn.close()

    def room_members(self, room_id, live_only=True):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ('SELECT user_id, login, role, muted, hand, joined_ms, left_ms FROM room_members '
                   'WHERE room_id = ?')
            if live_only:
                sql += ' AND left_ms = 0'
            cur.execute(sql + ' ORDER BY joined_ms', (int(room_id),))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def room_member(self, room_id, user_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT user_id, login, role, muted, hand, left_ms FROM room_members '
                        'WHERE room_id = ? AND user_id = ?', (int(room_id), int(user_id)))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def room_member_set(self, room_id, user_id, fields):
        allowed = ('role', 'muted', 'hand')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(fields[key])
        if not sets:
            return False
        conn = self.get_connection()
        try:
            conn.execute('UPDATE room_members SET ' + ', '.join(sets) + ' WHERE room_id = ? AND user_id = ?',
                         args + [int(room_id), int(user_id)])
            conn.commit()
            return True
        finally:
            conn.close()

    def room_set(self, room_id, fields):
        allowed = ('title', 'mode', 'state', 'mute_new', 'epoch', 'ended_ms')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(fields[key])
        if not sets:
            return False
        conn = self.get_connection()
        try:
            conn.execute('UPDATE rooms SET ' + ', '.join(sets) + ' WHERE id = ?',
                         args + [int(room_id)])
            conn.commit()
            return True
        finally:
            conn.close()

    def room_bump_epoch(self, room_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            cur.execute('UPDATE rooms SET epoch = epoch + 1 WHERE id = ?', (int(room_id),))
            cur.execute('SELECT epoch FROM rooms WHERE id = ?', (int(room_id),))
            row = cur.fetchone()
            conn.commit()
            return row[0] if row else 1
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def room_keys_set(self, room_id, epoch, keys):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            ms = now_ms()
            for item in keys or ():
                uid = row_id(item.get('recipient_user_id'))
                wrapped = item.get('wrapped_key')
                if uid is None or not isinstance(wrapped, str) or len(wrapped) > 1024:
                    continue
                cur.execute('INSERT OR REPLACE INTO room_keys (room_id, epoch, user_id, wrapped_key, '
                            'created_ms) VALUES (?, ?, ?, ?, ?)',
                            (int(room_id), int(epoch), uid, wrapped, ms))
            conn.commit()
            return True
        finally:
            conn.close()

    def room_keys_for(self, room_id, user_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT epoch, wrapped_key FROM room_keys WHERE room_id = ? AND user_id = ? '
                        'ORDER BY epoch', (int(room_id), int(user_id)))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def room_keys_drop_user(self, room_id, user_id):
        conn = self.get_connection()
        try:
            conn.execute('DELETE FROM room_keys WHERE room_id = ? AND user_id = ?',
                         (int(room_id), int(user_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def room_log(self, room_id, actor_login, action, target=None):
        conn = self.get_fast_connection()
        try:
            conn.execute('INSERT INTO room_log (room_id, actor_login, action, target, created_ms) '
                         'VALUES (?, ?, ?, ?, ?)',
                         (int(room_id), str(actor_login or '')[:64], str(action or '')[:64],
                          str(target or '')[:64], now_ms()))
            conn.commit()
            return True
        finally:
            conn.close()

    def room_log_rows(self, room_id, limit=100):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT id, actor_login, action, target, created_ms FROM room_log '
                        'WHERE room_id = ? ORDER BY id DESC LIMIT ?', (int(room_id), int(limit)))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def rooms_mine(self, user_id, scope_ids):
        groups = [int(x) for x in (scope_ids.get('group') or []) if x]
        channels = [int(x) for x in (scope_ids.get('channel') or []) if x]
        if not groups and not channels:
            return []
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            out = []
            for kind, ids in (('group', groups), ('channel', channels)):
                if not ids:
                    continue
                cur.execute('SELECT ' + ROOM_COLUMNS + ', '
                            '(SELECT COUNT(*) FROM room_members m WHERE m.room_id = rooms.id '
                            ' AND m.left_ms = 0) AS members '
                            "FROM rooms WHERE state = 'live' AND scope_kind = ? AND scope_id IN (%s)"
                            % ','.join('?' * len(ids)), [kind] + ids)
                out.extend(dict(r) for r in cur.fetchall())
            return out
        finally:
            conn.close()

    def rooms_stale(self, idle_ms):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT id FROM rooms WHERE state = 'live' AND NOT EXISTS "
                        '(SELECT 1 FROM room_members m WHERE m.room_id = rooms.id AND m.left_ms = 0) '
                        'AND created_ms < ?', (now_ms() - int(idle_ms),))
            return [r[0] for r in cur.fetchall()]
        finally:
            conn.close()
