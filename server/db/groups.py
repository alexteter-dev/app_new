import json
import secrets
import time

GROUP_COLUMNS = ('id, owner_user_id, owner_login, name, avatar_file_id, epoch, settings, created_ms')

MSG_COLUMNS = ('id, group_id, sender_user_id, sender_login, mgid, ct, nonce, epoch, topic_id, reply_to, '
               'server_ms, edited_ms')

RIGHT_KEYS = ('post', 'edit_others', 'delete', 'members', 'invite', 'comments', 'rooms', 'admins', 'topics')

MEMBER_RIGHTS = ('send', 'media', 'voice', 'circles', 'forward', 'topics')


def now_ms():
    return int(time.time() * 1000)


def row_id(value):
    try:
        out = int(value)
    except (TypeError, ValueError):
        return None
    return out if out > 0 else None


def clean_map(value, keys):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            value = None
    if not isinstance(value, dict):
        return {}
    return {k: bool(value.get(k)) for k in keys if value.get(k)}


class GroupsDb:
    def group_row(self, group_id):
        gid = row_id(group_id)
        if gid is None:
            return None
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + GROUP_COLUMNS + ' FROM groups WHERE id = ? AND deleted_at IS NULL', (gid,))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def group_create(self, owner, name, settings):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            ms = now_ms()
            cur.execute('INSERT INTO groups (owner_user_id, owner_login, name, epoch, settings, created_ms) '
                        'VALUES (?, ?, ?, 1, ?, ?)',
                        (owner['user_id'], owner['login'], name,
                         json.dumps(settings or {}, ensure_ascii=False), ms))
            group_id = cur.lastrowid
            cur.execute('INSERT INTO group_members (group_id, user_id, login, role, joined_ms) '
                        "VALUES (?, ?, ?, 'owner', ?)",
                        (group_id, owner['user_id'], owner['login'], ms))
            conn.commit()
            return group_id
        finally:
            conn.close()

    def group_message_by_mgid_exists(self, group_id, mgid):
        if not mgid:
            return False
        conn = self.get_connection()
        try:
            return conn.execute('SELECT 1 FROM group_messages WHERE group_id = ? AND mgid = ?',
                                (int(group_id), str(mgid))).fetchone() is not None
        finally:
            conn.close()

    def group_last_send_ms(self, group_id, user_id):
        conn = self.get_connection()
        try:
            row = conn.execute('SELECT MAX(server_ms) FROM group_messages WHERE group_id = ? AND sender_user_id = ?',
                               (int(group_id), int(user_id))).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            conn.close()

    def group_update(self, group_id, fields):
        allowed = ('name', 'avatar_file_id', 'settings')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(fields[key])
        if not sets:
            return False
        args.append(int(group_id))
        conn = self.get_connection()
        try:
            conn.execute('UPDATE groups SET ' + ', '.join(sets) + ' WHERE id = ?', args)
            conn.commit()
            return True
        finally:
            conn.close()

    def group_delete(self, group_id):
        conn = self.get_connection()
        try:
            conn.execute('UPDATE groups SET deleted_at = ? WHERE id = ?', (time.time(), int(group_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def group_member(self, group_id, user_id):
        if row_id(group_id) is None or row_id(user_id) is None:
            return None
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT group_id, user_id, login, role, rights, restricted, until_ms, joined_ms '
                        'FROM group_members WHERE group_id = ? AND user_id = ?',
                        (int(group_id), int(user_id)))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def group_rights(self, group_id, user_id):
        member = self.group_member(group_id, user_id)
        if not member:
            return None, {}, {}
        restricted = clean_map(member.get('restricted'), MEMBER_RIGHTS)
        if member.get('until_ms') and int(member['until_ms']) < now_ms():
            restricted = {}
        if member['role'] == 'owner':
            return 'owner', {k: True for k in RIGHT_KEYS}, {}
        rights = clean_map(member.get('rights'), RIGHT_KEYS)
        if member['role'] != 'admin':
            group = self.group_row(group_id) or {}
            try:
                shared = json.loads(group.get('settings') or '{}').get('member_rights') or {}
            except Exception:
                shared = {}
            for key in MEMBER_RIGHTS:
                if shared.get(key) is False:
                    restricted[key] = True
        return member['role'], rights, restricted

    def group_members(self, group_id, limit=1000):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT user_id, login, role, rights, restricted, until_ms, joined_ms '
                        'FROM group_members WHERE group_id = ? ORDER BY role, login LIMIT ?',
                        (int(group_id), int(limit)))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def group_member_ids(self, group_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT user_id FROM group_members WHERE group_id = ?', (int(group_id),))
            return [r[0] for r in cur.fetchall()]
        finally:
            conn.close()

    def group_member_add(self, group_id, user_id, login, role='member'):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('INSERT INTO group_members (group_id, user_id, login, role, joined_ms) '
                        'VALUES (?, ?, ?, ?, ?) ON CONFLICT(group_id, user_id) DO NOTHING',
                        (int(group_id), int(user_id), login, role, now_ms()))
            added = cur.rowcount > 0
            conn.commit()
            return added
        finally:
            conn.close()

    def group_member_set(self, group_id, user_id, fields):
        allowed = ('role', 'rights', 'restricted', 'until_ms')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(fields[key])
        if not sets:
            return False
        conn = self.get_connection()
        try:
            conn.execute('UPDATE group_members SET ' + ', '.join(sets) +
                         ' WHERE group_id = ? AND user_id = ?', args + [int(group_id), int(user_id)])
            conn.commit()
            return True
        finally:
            conn.close()

    def group_member_remove(self, group_id, user_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM group_members WHERE group_id = ? AND user_id = ? AND role != 'owner'",
                        (int(group_id), int(user_id)))
            gone = cur.rowcount > 0
            cur.execute('DELETE FROM group_keys WHERE group_id = ? AND recipient_user_id = ?',
                        (int(group_id), int(user_id)))
            conn.commit()
            return gone
        finally:
            conn.close()

    def group_epoch_bump(self, group_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            cur.execute('UPDATE groups SET epoch = epoch + 1 WHERE id = ?', (int(group_id),))
            cur.execute('SELECT epoch FROM groups WHERE id = ?', (int(group_id),))
            row = cur.fetchone()
            conn.commit()
            return row[0] if row else None
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def group_keys_set(self, group_id, epoch, keys):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            for item in keys:
                if not isinstance(item, dict):
                    continue
                rid = item.get('recipient_user_id')
                wrapped = item.get('wrapped_key')
                if rid and isinstance(wrapped, str) and len(wrapped) <= 512:
                    cur.execute('INSERT OR REPLACE INTO group_keys (group_id, epoch, recipient_user_id, '
                                'wrapped_key) VALUES (?, ?, ?, ?)',
                                (int(group_id), int(epoch), int(rid), wrapped))
            conn.commit()
            return True
        finally:
            conn.close()

    def group_keys_for(self, group_id, user_id):
        if row_id(group_id) is None or row_id(user_id) is None:
            return []
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT epoch, wrapped_key FROM group_keys WHERE group_id = ? AND recipient_user_id = ? '
                        'ORDER BY epoch', (int(group_id), int(user_id)))
            return [{'epoch': r[0], 'wrapped_key': r[1]} for r in cur.fetchall()]
        finally:
            conn.close()

    def group_message_insert(self, group_id, sender, row):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            mgid = row.get('mgid')
            if mgid:
                cur.execute('SELECT ' + MSG_COLUMNS + ' FROM group_messages WHERE group_id = ? AND mgid = ?',
                            (int(group_id), mgid))
                existing = cur.fetchone()
                if existing:
                    conn.commit()
                    return dict(existing), True
            ms = now_ms()
            cur.execute('INSERT INTO group_messages (group_id, sender_user_id, sender_login, mgid, ct, nonce, '
                        'epoch, topic_id, reply_to, server_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (int(group_id), sender['user_id'], sender['login'], mgid, row.get('ct'),
                         row.get('nonce'), row.get('epoch'), row.get('topic_id'), row.get('reply_to'), ms))
            msg_id = cur.lastrowid
            files = list(row.get('file_ids') or ())
            if row.get('file_id'):
                files.append(row['file_id'])
            if files:
                members = self.group_member_ids(group_id)
                for fid in files:
                    self.mark_file_referenced(cur, fid, members)
            cur.execute('SELECT ' + MSG_COLUMNS + ' FROM group_messages WHERE id = ?', (msg_id,))
            created = dict(cur.fetchone())
            conn.commit()
            return created, False
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def group_messages_since(self, group_id, since_id=0, limit=200, topic_id=None):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ('SELECT ' + MSG_COLUMNS + ' FROM group_messages WHERE group_id = ? AND id > ? '
                   'AND deleted_at IS NULL')
            args = [int(group_id), int(since_id or 0)]
            if topic_id:
                sql += ' AND topic_id = ?'
                args.append(int(topic_id))
            sql += ' ORDER BY id LIMIT ?'
            args.append(int(limit) + 1)
            cur.execute(sql, args)
            rows = [dict(r) for r in cur.fetchall()]
            has_more = len(rows) > int(limit)
            return rows[:int(limit)], has_more
        finally:
            conn.close()

    def group_messages_page(self, group_id, before_id=None, limit=80, topic_id=None):
        conn = self.get_connection()
        try:
            sql = 'SELECT ' + MSG_COLUMNS + ' FROM group_messages WHERE group_id = ? AND deleted_at IS NULL'
            args = [int(group_id)]
            if before_id:
                sql += ' AND id < ?'
                args.append(int(before_id))
            if topic_id:
                sql += ' AND topic_id = ?'
                args.append(int(topic_id))
            rows = [dict(row) for row in conn.execute(sql + ' ORDER BY id DESC LIMIT ?', (*args, int(limit) + 1)).fetchall()]
            return list(reversed(rows[:limit])), len(rows) > limit
        finally:
            conn.close()

    def group_message_row(self, msg_id):
        if row_id(msg_id) is None:
            return None
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + MSG_COLUMNS + ' FROM group_messages WHERE id = ? AND deleted_at IS NULL',
                        (int(msg_id),))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def group_message_update(self, msg_id, fields):
        allowed = ('ct', 'nonce')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(fields[key])
        if not sets:
            return False
        sets.append('edited_ms = ?')
        args.append(now_ms())
        args.append(int(msg_id))
        conn = self.get_connection()
        try:
            conn.execute('UPDATE group_messages SET ' + ', '.join(sets) + ' WHERE id = ?', args)
            conn.commit()
            return True
        finally:
            conn.close()

    def group_message_delete(self, msg_id):
        conn = self.get_connection()
        try:
            conn.execute('UPDATE group_messages SET deleted_at = ? WHERE id = ?', (time.time(), int(msg_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def group_autodelete_sweep(self):
        conn = self.get_connection()
        try:
            rows = conn.execute("SELECT id, settings FROM groups WHERE deleted_at IS NULL AND settings LIKE '%autodelete_days%'").fetchall()
            done = 0
            now = time.time()
            for row in rows:
                try:
                    days = int((json.loads(row[1] or '{}') or {}).get('autodelete_days') or 0)
                except Exception:
                    days = 0
                if days <= 0:
                    continue
                cut = now_ms() - days * 86400000
                cur = conn.execute('UPDATE group_messages SET ct = NULL, nonce = NULL, deleted_at = ? '
                                   'WHERE group_id = ? AND server_ms < ? AND deleted_at IS NULL', (now, row[0], cut))
                done += cur.rowcount or 0
            conn.commit()
            return done
        finally:
            conn.close()

    def group_last_ids(self, user_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT g.id AS group_id, g.name AS name, g.epoch AS epoch, g.avatar_file_id AS avatar_file_id, '
                        '(SELECT COUNT(*) FROM group_members c WHERE c.group_id = g.id) AS members, '
                        'COALESCE(MAX(m.id), 0) AS last_id, '
                        'COALESCE(MAX(m.server_ms), g.created_ms) AS last_ms '
                        'FROM groups g JOIN group_members gm ON gm.group_id = g.id '
                        'LEFT JOIN group_messages m ON m.group_id = g.id AND m.deleted_at IS NULL '
                        'WHERE gm.user_id = ? AND g.deleted_at IS NULL GROUP BY g.id ORDER BY last_ms DESC',
                        (int(user_id),))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def group_topics(self, group_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT id, group_id, title, icon, closed, pinned, created_ms FROM group_topics '
                        'WHERE group_id = ? AND deleted_at IS NULL ORDER BY pinned DESC, id',
                        (int(group_id),))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def group_topic_create(self, group_id, title, icon):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('INSERT INTO group_topics (group_id, title, icon, created_ms) VALUES (?, ?, ?, ?)',
                        (int(group_id), title, icon, now_ms()))
            topic_id = cur.lastrowid
            conn.commit()
            return topic_id
        finally:
            conn.close()

    def group_topic_update(self, topic_id, fields):
        allowed = ('title', 'icon', 'closed', 'pinned')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(fields[key])
        if not sets:
            return False
        args.append(int(topic_id))
        conn = self.get_connection()
        try:
            conn.execute('UPDATE group_topics SET ' + ', '.join(sets) + ' WHERE id = ?', args)
            conn.commit()
            return True
        finally:
            conn.close()

    def group_topic_row(self, topic_id):
        if row_id(topic_id) is None:
            return None
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT id, group_id, title, icon, closed, pinned FROM group_topics '
                        'WHERE id = ? AND deleted_at IS NULL', (int(topic_id),))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def group_invite_create(self, group_id, login, expires_ms, limit_uses):
        code = secrets.token_urlsafe(12)
        conn = self.get_connection()
        try:
            conn.execute('INSERT INTO group_invites (group_id, code, created_by, expires_ms, limit_uses, '
                         'uses, revoked, created_ms) VALUES (?, ?, ?, ?, ?, 0, 0, ?)',
                         (int(group_id), code, login, expires_ms, limit_uses, now_ms()))
            conn.commit()
            return code
        finally:
            conn.close()

    def group_invites(self, group_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT code, created_by, expires_ms, limit_uses, uses, revoked, created_ms '
                        'FROM group_invites WHERE group_id = ? ORDER BY created_ms DESC LIMIT 50',
                        (int(group_id),))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def group_invite_revoke(self, group_id, code):
        conn = self.get_connection()
        try:
            conn.execute('UPDATE group_invites SET revoked = 1 WHERE group_id = ? AND code = ?',
                         (int(group_id), str(code)))
            conn.commit()
            return True
        finally:
            conn.close()

    def group_invite_peek(self, code):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT group_id, expires_ms, limit_uses, uses, revoked FROM group_invites '
                        'WHERE code = ?', (str(code),))
            row = cur.fetchone()
            if not row:
                return None, 'Нет ссылки'
            if row['revoked']:
                return None, 'Ссылка отозвана'
            if row['expires_ms'] and int(row['expires_ms']) < now_ms():
                return None, 'Ссылка истекла'
            if row['limit_uses'] and int(row['uses']) >= int(row['limit_uses']):
                return None, 'Ссылка исчерпана'
            return row['group_id'], None
        finally:
            conn.close()

    def group_invite_use(self, code):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            cur.execute('SELECT group_id, expires_ms, limit_uses, uses, revoked FROM group_invites '
                        'WHERE code = ?', (str(code),))
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return None, 'Нет ссылки'
            if row['revoked']:
                conn.rollback()
                return None, 'Ссылка отозвана'
            if row['expires_ms'] and int(row['expires_ms']) < now_ms():
                conn.rollback()
                return None, 'Ссылка истекла'
            if row['limit_uses'] and int(row['uses']) >= int(row['limit_uses']):
                conn.rollback()
                return None, 'Ссылка исчерпана'
            cur.execute('UPDATE group_invites SET uses = uses + 1 WHERE code = ?', (str(code),))
            conn.commit()
            return row['group_id'], None
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def group_log(self, group_id, actor, action, target=''):
        conn = self.get_fast_connection()
        try:
            conn.execute('INSERT INTO group_admin_log (group_id, actor_login, action, target, created_ms) '
                         'VALUES (?, ?, ?, ?, ?)',
                         (int(group_id), actor, action, str(target)[:120], now_ms()))
            conn.commit()
            return True
        finally:
            conn.close()

    def group_log_page(self, group_id, before_id=None, limit=50):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ('SELECT id, actor_login, action, target, created_ms FROM group_admin_log '
                   'WHERE group_id = ?')
            args = [int(group_id)]
            if before_id:
                sql += ' AND id < ?'
                args.append(int(before_id))
            sql += ' ORDER BY id DESC LIMIT ?'
            args.append(int(limit))
            cur.execute(sql, args)
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
