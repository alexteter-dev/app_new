import json
import time

CHANNEL_COLUMNS = ('id, owner_user_id, owner_login, name, username, description, is_public, avatar_file_id, '
                   'author_sign, comments_mode, reactions, topics, epoch, created_ms, settings')

POST_COLUMNS = ('id, channel_id, author_user_id, author_login, mgid, text, attachments, ct, nonce, epoch, options, '
                'video_id, state, publish_ms, server_ms, edited_ms, pinned, silent, comments_off')

RIGHT_KEYS = ('post', 'edit_others', 'delete', 'members', 'invite', 'comments', 'rooms', 'admins')


def row_id(value):
    try:
        out = int(value)
    except (TypeError, ValueError):
        return None
    return out if out > 0 else None


def now_ms():
    return int(time.time() * 1000)


def clean_rights(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            value = None
    if not isinstance(value, dict):
        return {}
    return {k: bool(value.get(k)) for k in RIGHT_KEYS if value.get(k)}


class ChannelsDb:
    def channel_row(self, channel_id):
        cid = row_id(channel_id)
        if cid is None:
            return None
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + CHANNEL_COLUMNS + ' FROM channels WHERE id = ? AND deleted_at IS NULL',
                        (cid,))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def channel_by_username(self, username):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + CHANNEL_COLUMNS + ' FROM channels WHERE username = ? AND deleted_at IS NULL',
                        (str(username or '').lower(),))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def channel_create(self, owner, name, is_public, username, description, avatar_file_id, topics):
        uname = str(username or '').strip().lower() or None
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            if uname:
                cur.execute('SELECT 1 FROM channels WHERE username = ? AND deleted_at IS NULL', (uname,))
                if cur.fetchone():
                    conn.rollback()
                    return None, 'Имя занято'
            ms = now_ms()
            cur.execute('INSERT INTO channels (owner_user_id, owner_login, name, username, description, is_public, '
                        'avatar_file_id, author_sign, comments_mode, reactions, topics, epoch, created_ms) '
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'subs', NULL, ?, 1, ?)",
                        (owner['user_id'], owner['login'], name, uname, description,
                         1 if is_public else 0, avatar_file_id,
                         json.dumps(topics or [], ensure_ascii=False), ms))
            channel_id = cur.lastrowid
            cur.execute('INSERT OR REPLACE INTO channel_subscribers (channel_id, user_id, login, role, rights, '
                        "muted, comment_banned, joined_ms) VALUES (?, ?, ?, 'owner', NULL, 0, 0, ?)",
                        (channel_id, owner['user_id'], owner['login'], ms))
            conn.commit()
            return channel_id, None
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def channel_username_free(self, username, channel_id):
        conn = self.get_connection()
        try:
            row = conn.execute('SELECT id FROM channels WHERE username = ? AND deleted_at IS NULL AND id != ?',
                               (username, int(channel_id))).fetchone()
            return row is None
        finally:
            conn.close()

    def comment_last_ms(self, channel_id, user_id):
        conn = self.get_connection()
        try:
            row = conn.execute('SELECT MAX(created_ms) FROM channel_comments WHERE channel_id = ? AND author_user_id = ?',
                               (int(channel_id), int(user_id))).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            conn.close()

    def channel_update(self, channel_id, fields):
        allowed = ('name', 'description', 'avatar_file_id', 'author_sign', 'comments_mode', 'reactions', 'topics',
                   'settings', 'username')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(fields[key])
        if not sets:
            return False
        args.append(int(channel_id))
        conn = self.get_connection()
        try:
            conn.execute('UPDATE channels SET ' + ', '.join(sets) + ' WHERE id = ?', args)
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_delete(self, channel_id):
        conn = self.get_connection()
        try:
            conn.execute('UPDATE channels SET deleted_at = ? WHERE id = ?', (time.time(), int(channel_id)))
            conn.execute('UPDATE channel_posts SET deleted_at = ? WHERE channel_id = ? AND deleted_at IS NULL',
                         (time.time(), int(channel_id)))
            conn.execute('UPDATE videos SET deleted_at = ? WHERE channel_id = ? AND deleted_at IS NULL',
                         (time.time(), int(channel_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_member(self, channel_id, user_id):
        if row_id(channel_id) is None or row_id(user_id) is None:
            return None
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT channel_id, user_id, login, role, rights, muted, comment_banned, joined_ms '
                        'FROM channel_subscribers WHERE channel_id = ? AND user_id = ?',
                        (int(channel_id), int(user_id)))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def channel_rights(self, channel_id, user_id):
        member = self.channel_member(channel_id, user_id)
        if not member:
            return None, {}
        if member['role'] == 'owner':
            return 'owner', {k: True for k in RIGHT_KEYS}
        return member['role'], clean_rights(member.get('rights'))

    def channel_subscribe(self, channel_id, user_id, login):
        conn = self.get_connection()
        try:
            conn.execute('INSERT INTO channel_subscribers (channel_id, user_id, login, role, joined_ms) '
                         "VALUES (?, ?, ?, 'sub', ?) "
                         'ON CONFLICT(channel_id, user_id) DO NOTHING',
                         (int(channel_id), int(user_id), login, now_ms()))
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_unsubscribe(self, channel_id, user_id):
        conn = self.get_connection()
        try:
            conn.execute("DELETE FROM channel_subscribers WHERE channel_id = ? AND user_id = ? AND role != 'owner'",
                         (int(channel_id), int(user_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_set_member(self, channel_id, user_id, login, fields):
        allowed = ('role', 'rights', 'muted', 'comment_banned')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(fields[key])
        if not sets:
            return False
        conn = self.get_connection()
        try:
            conn.execute('INSERT INTO channel_subscribers (channel_id, user_id, login, role, joined_ms) '
                         "VALUES (?, ?, ?, 'sub', ?) ON CONFLICT(channel_id, user_id) DO NOTHING",
                         (int(channel_id), int(user_id), login, now_ms()))
            conn.execute('UPDATE channel_subscribers SET ' + ', '.join(sets) +
                         ' WHERE channel_id = ? AND user_id = ?', args + [int(channel_id), int(user_id)])
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_members(self, channel_id, limit=500):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT user_id, login, role, rights, muted, comment_banned, joined_ms '
                        'FROM channel_subscribers WHERE channel_id = ? ORDER BY role, login LIMIT ?',
                        (int(channel_id), int(limit)))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def channel_member_ids(self, channel_id, skip_muted=False):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = 'SELECT user_id FROM channel_subscribers WHERE channel_id = ?'
            if skip_muted:
                sql += ' AND muted = 0'
            cur.execute(sql, (int(channel_id),))
            return [r[0] for r in cur.fetchall()]
        finally:
            conn.close()

    def channel_counts(self, channel_ids):
        ids = sorted({int(x) for x in channel_ids if x})
        if not ids:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            out = {i: {'subscribers': 0, 'posts': 0} for i in ids}
            marks = ','.join('?' * len(ids))
            cur.execute('SELECT channel_id, COUNT(*) FROM channel_subscribers WHERE channel_id IN (%s) '
                        'GROUP BY channel_id' % marks, ids)
            for r in cur.fetchall():
                out[r[0]]['subscribers'] = r[1]
            cur.execute("SELECT channel_id, COUNT(*) FROM channel_posts WHERE channel_id IN (%s) "
                        "AND state = 'published' AND deleted_at IS NULL GROUP BY channel_id" % marks, ids)
            for r in cur.fetchall():
                out[r[0]]['posts'] = r[1]
            return out
        finally:
            conn.close()

    def channels_of_user(self, user_id, owned_only=False):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ('SELECT c.' + CHANNEL_COLUMNS.replace(', ', ', c.') + ", s.role AS role, s.muted AS muted "
                   'FROM channels c JOIN channel_subscribers s ON s.channel_id = c.id '
                   'WHERE s.user_id = ? AND c.deleted_at IS NULL')
            if owned_only:
                sql += " AND s.role = 'owner'"
            sql += ' ORDER BY c.id DESC LIMIT 500'
            cur.execute(sql, (int(user_id),))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def channel_keys_set(self, channel_id, epoch, keys):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            for item in keys:
                if not isinstance(item, dict):
                    continue
                rid = item.get('recipient_user_id')
                wrapped = item.get('wrapped_key')
                if rid and isinstance(wrapped, str) and len(wrapped) <= 512:
                    cur.execute('INSERT OR REPLACE INTO channel_keys (channel_id, epoch, recipient_user_id, '
                                'wrapped_key) VALUES (?, ?, ?, ?)',
                                (int(channel_id), int(epoch), int(rid), wrapped))
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_epoch_bump(self, channel_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            cur.execute('UPDATE channels SET epoch = epoch + 1 WHERE id = ?', (int(channel_id),))
            cur.execute('SELECT epoch FROM channels WHERE id = ?', (int(channel_id),))
            row = cur.fetchone()
            conn.commit()
            return row[0] if row else None
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def channel_keys_for(self, channel_id, user_id):
        if row_id(channel_id) is None or row_id(user_id) is None:
            return []
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT epoch, wrapped_key FROM channel_keys WHERE channel_id = ? AND recipient_user_id = ? '
                        'ORDER BY epoch', (int(channel_id), int(user_id)))
            return [{'epoch': r[0], 'wrapped_key': r[1]} for r in cur.fetchall()]
        finally:
            conn.close()

    def channel_keys_drop_member(self, channel_id, user_id):
        conn = self.get_connection()
        try:
            conn.execute('DELETE FROM channel_keys WHERE channel_id = ? AND recipient_user_id = ?',
                         (int(channel_id), int(user_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_post_insert(self, channel_id, author, row):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            mgid = row.get('mgid')
            if mgid:
                cur.execute('SELECT ' + POST_COLUMNS + ' FROM channel_posts WHERE channel_id = ? AND mgid = ?',
                            (int(channel_id), mgid))
                existing = cur.fetchone()
                if existing:
                    conn.commit()
                    return dict(existing), True
            ms = now_ms()
            state = 'scheduled' if row.get('publish_ms') else 'published'
            cur.execute('INSERT INTO channel_posts (channel_id, author_user_id, author_login, mgid, text, attachments, '
                        'ct, nonce, epoch, options, video_id, state, publish_ms, server_ms, pinned, silent, '
                        'comments_off) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)',
                        (int(channel_id), author['user_id'], author['login'], mgid, row.get('text'),
                         row.get('attachments'), row.get('ct'), row.get('nonce'), row.get('epoch'),
                         row.get('options'), row.get('video_id'), state, row.get('publish_ms'), ms,
                         1 if row.get('silent') else 0, 1 if row.get('comments_off') else 0))
            post_id = cur.lastrowid
            for fid in row.get('file_ids') or ():
                self.mark_file_referenced(cur, fid, ())
            cur.execute('SELECT ' + POST_COLUMNS + ' FROM channel_posts WHERE id = ?', (post_id,))
            created = dict(cur.fetchone())
            conn.commit()
            return created, False
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def channel_post_row(self, post_id):
        pid = row_id(post_id)
        if pid is None:
            return None
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + POST_COLUMNS + ' FROM channel_posts WHERE id = ? AND deleted_at IS NULL',
                        (pid,))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def channel_post_update(self, post_id, fields):
        allowed = ('text', 'attachments', 'ct', 'nonce', 'options', 'pinned', 'comments_off', 'publish_ms', 'state')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(fields[key])
        if not sets:
            return False
        if fields.get('_edited'):
            sets.append('edited_ms = ?')
            args.append(now_ms())
        args.append(int(post_id))
        conn = self.get_connection()
        try:
            conn.execute('UPDATE channel_posts SET ' + ', '.join(sets) + ' WHERE id = ?', args)
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_post_delete(self, post_id):
        conn = self.get_connection()
        try:
            conn.execute('UPDATE channel_posts SET deleted_at = ? WHERE id = ?', (time.time(), int(post_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_unpin_all(self, channel_id):
        conn = self.get_connection()
        try:
            conn.execute('UPDATE channel_posts SET pinned = 0 WHERE channel_id = ? AND pinned = 1',
                         (int(channel_id),))
            conn.commit()
            return True
        finally:
            conn.close()

    def _decorate_posts(self, cur, rows, user_id):
        posts = [dict(r) for r in rows]
        if not posts:
            return posts
        ids = [p['id'] for p in posts]
        marks = ','.join('?' * len(ids))
        views, reactions, mine, comments = {}, {}, {}, {}
        cur.execute('SELECT post_id, COUNT(*) FROM channel_post_views WHERE post_id IN (%s) GROUP BY post_id' % marks,
                    ids)
        for r in cur.fetchall():
            views[r[0]] = r[1]
        cur.execute('SELECT post_id, reaction, COUNT(*) FROM channel_reactions WHERE post_id IN (%s) '
                    'GROUP BY post_id, reaction' % marks, ids)
        for r in cur.fetchall():
            reactions.setdefault(r[0], {})[r[1]] = r[2]
        cur.execute('SELECT post_id, reaction FROM channel_reactions WHERE user_id = ? AND post_id IN (%s)' % marks,
                    [int(user_id)] + ids)
        for r in cur.fetchall():
            mine[r[0]] = r[1]
        cur.execute("SELECT target_id, COUNT(*) FROM channel_comments WHERE target_kind = 'post' "
                    'AND deleted_at IS NULL AND target_id IN (%s) GROUP BY target_id' % marks, ids)
        for r in cur.fetchall():
            comments[r[0]] = r[1]
        for p in posts:
            p['views'] = views.get(p['id'], 0)
            p['reactions'] = reactions.get(p['id'], {})
            p['my_reaction'] = mine.get(p['id'])
            p['comments'] = comments.get(p['id'], 0)
        return posts

    @staticmethod
    def _channel_attachment_kinds(raw):
        try:
            attachments = json.loads(raw or '[]')
        except (ValueError, TypeError):
            return set()
        if not isinstance(attachments, list):
            return set()
        return {item['kind'] for item in attachments if isinstance(item, dict) and isinstance(item.get('kind'), str)}

    def channel_attachment_tabs(self, channel_id, kinds):
        wanted = set(kinds)
        found = set()
        conn = self.get_connection()
        try:
            cur = conn.execute("SELECT attachments FROM channel_posts WHERE channel_id = ? AND state = 'published' "
                               'AND deleted_at IS NULL AND ct IS NULL ORDER BY id DESC', (int(channel_id),))
            while wanted - found:
                batch = cur.fetchmany(128)
                if not batch:
                    break
                for row in batch:
                    found.update(self._channel_attachment_kinds(row['attachments']) & wanted)
            return {kind: True for kind in found}
        finally:
            conn.close()

    def channel_posts_page(self, channel_id, user_id, before_id=None, limit=30, kinds=None):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ("SELECT " + POST_COLUMNS + " FROM channel_posts WHERE channel_id = ? AND state = 'published' "
                   'AND deleted_at IS NULL')
            args = [int(channel_id)]
            if before_id:
                sql += ' AND id < ?'
                args.append(int(before_id))
            sql += ' ORDER BY id DESC'
            if not kinds:
                sql += ' LIMIT ?'
                args.append(int(limit) + 1)
            cur.execute(sql, args)
            if kinds:
                wanted = set(kinds)
                rows = []
                while len(rows) <= int(limit):
                    batch = cur.fetchmany(128)
                    if not batch:
                        break
                    for row in batch:
                        if self._channel_attachment_kinds(row['attachments']) & wanted:
                            rows.append(row)
                            if len(rows) > int(limit):
                                break
            else:
                rows = cur.fetchall()
            has_more = len(rows) > int(limit)
            posts = self._decorate_posts(cur, rows[:int(limit)], user_id)
            return posts, has_more
        finally:
            conn.close()

    def channel_pinned_post(self, channel_id, user_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + POST_COLUMNS + ' FROM channel_posts WHERE channel_id = ? AND pinned = 1 '
                        "AND state = 'published' AND deleted_at IS NULL ORDER BY id DESC LIMIT 1",
                        (int(channel_id),))
            rows = cur.fetchall()
            posts = self._decorate_posts(cur, rows, user_id)
            return posts[0] if posts else None
        finally:
            conn.close()

    def channel_files_allow(self, user_id, posts):
        owners = {}
        for post in posts:
            if post.get('state') != 'published':
                continue
            try:
                attachments = json.loads(post.get('attachments') or '[]')
            except (ValueError, TypeError):
                continue
            if not isinstance(attachments, list):
                continue
            for attachment in attachments[:10]:
                fid = row_id(attachment.get('file_id')) if isinstance(attachment, dict) else None
                if fid:
                    owners.setdefault(fid, set()).add(post.get('author_login'))
        if not owners:
            return
        conn = self.get_connection()
        try:
            marks = ','.join('?' for _ in owners)
            rows = conn.execute('SELECT f.id, f.uploaded_by FROM files f LEFT JOIN file_access a '
                                'ON a.file_id = f.id AND a.user_id = ? WHERE f.id IN (' + marks + ') '
                                'AND f.deleted_at IS NULL AND a.file_id IS NULL', [int(user_id)] + list(owners)).fetchall()
            grant = [(row[0], int(user_id)) for row in rows if row[1] in owners[row[0]]]
            if grant:
                conn.executemany('INSERT OR IGNORE INTO file_access (file_id, user_id) VALUES (?, ?)', grant)
                conn.commit()
        finally:
            conn.close()

    def channel_feed_page(self, user_id, before_id=None, limit=30, only_kind=None, scope='subs'):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ('SELECT p.' + POST_COLUMNS.replace(', ', ', p.') + ', c.name AS channel_name, '
                   'c.username AS channel_username, c.avatar_file_id AS channel_avatar, c.is_public AS is_public, '
                   'c.comments_mode AS channel_comments_mode, c.settings AS channel_settings '
                   'FROM channel_posts p JOIN channels c ON c.id = p.channel_id ')
            if scope == 'public':
                sql += "WHERE c.is_public = 1 AND p.ct IS NULL AND p.state = 'published' "
                sql += 'AND p.deleted_at IS NULL AND c.deleted_at IS NULL '
                sql += "AND NOT EXISTS (SELECT 1 FROM video_hidden h WHERE h.user_id = ? AND h.kind = 'channel' AND h.target_id = c.id)"
            elif scope == 'mine':
                sql += "WHERE p.author_user_id = ? AND p.state = 'published' AND p.deleted_at IS NULL AND c.deleted_at IS NULL "
                sql += ('AND (c.is_public = 1 OR EXISTS (SELECT 1 FROM channel_subscribers s '
                        'WHERE s.channel_id = p.channel_id AND s.user_id = ?)) ')
            else:
                sql += 'JOIN channel_subscribers s ON s.channel_id = p.channel_id '
                sql += "WHERE s.user_id = ? AND p.state = 'published' AND p.deleted_at IS NULL AND c.deleted_at IS NULL"
            args = [int(user_id)]
            if scope == 'mine':
                args.append(int(user_id))
            if before_id:
                sql += ' AND p.id < ?'
                args.append(int(before_id))
            if only_kind == 'video':
                sql += ' AND p.video_id IS NOT NULL'
            elif only_kind == 'post':
                sql += ' AND p.video_id IS NULL'
            elif only_kind == 'unseen':
                sql += ' AND NOT EXISTS (SELECT 1 FROM channel_post_views v WHERE v.post_id = p.id AND v.user_id = ?)'
                args.append(int(user_id))
            sql += ' ORDER BY p.id DESC LIMIT ?'
            args.append(int(limit) + 1)
            cur.execute(sql, args)
            rows = cur.fetchall()
            has_more = len(rows) > int(limit)
            posts = self._decorate_posts(cur, rows[:int(limit)], user_id)
            return posts, has_more
        finally:
            conn.close()

    def channel_feed_newest_id(self, user_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT COALESCE(MAX(p.id), 0) FROM channel_posts p '
                        'JOIN channel_subscribers s ON s.channel_id = p.channel_id '
                        "WHERE s.user_id = ? AND p.state = 'published' AND p.deleted_at IS NULL",
                        (int(user_id),))
            return cur.fetchone()[0]
        finally:
            conn.close()

    def channel_post_view(self, post_id, user_id):
        conn = self.get_fast_connection()
        try:
            conn.execute('INSERT OR IGNORE INTO channel_post_views (post_id, user_id) VALUES (?, ?)',
                         (int(post_id), int(user_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_react(self, post_id, user_id, reaction):
        conn = self.get_fast_connection()
        try:
            if reaction:
                conn.execute('INSERT OR REPLACE INTO channel_reactions (post_id, user_id, reaction) VALUES (?, ?, ?)',
                             (int(post_id), int(user_id), str(reaction)[:16]))
            else:
                conn.execute('DELETE FROM channel_reactions WHERE post_id = ? AND user_id = ?',
                             (int(post_id), int(user_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_due_posts(self, limit=200):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT id, channel_id FROM channel_posts WHERE state = 'scheduled' AND publish_ms <= ? "
                        'AND deleted_at IS NULL ORDER BY publish_ms LIMIT ?', (now_ms(), int(limit)))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def channel_publish_now(self, post_id):
        conn = self.get_connection()
        try:
            conn.execute("UPDATE channel_posts SET state = 'published', server_ms = ?, publish_ms = NULL "
                         "WHERE id = ? AND state = 'scheduled'", (now_ms(), int(post_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_scheduled(self, channel_id, user_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + POST_COLUMNS + " FROM channel_posts WHERE channel_id = ? AND state = 'scheduled' "
                        'AND deleted_at IS NULL ORDER BY publish_ms LIMIT 200', (int(channel_id),))
            rows = cur.fetchall()
            return self._decorate_posts(cur, rows, user_id)
        finally:
            conn.close()

    def channel_search_posts(self, channel_id, user_id, query, limit=40, cursor=None):
        like = '%' + str(query or '').strip() + '%'
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + POST_COLUMNS + " FROM channel_posts WHERE channel_id = ? AND id < ? AND state = 'published' "
                        'AND deleted_at IS NULL AND (text LIKE ? OR id IN '
                        '(SELECT cp.id FROM channel_posts cp JOIN videos v ON v.id = cp.video_id '
                        'WHERE cp.channel_id = ? AND (v.title LIKE ? OR v.description LIKE ? OR v.transcript LIKE ?))) '
                        'ORDER BY id DESC LIMIT ?',
                        (int(channel_id), int(cursor or 9223372036854775807), like, int(channel_id), like, like, like, int(limit)))
            rows = cur.fetchall()
            return self._decorate_posts(cur, rows, user_id)
        finally:
            conn.close()

    def channels_search(self, query, limit=30, offset=0):
        text = str(query or '').strip()
        if not text:
            return []
        like = '%' + text + '%'
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + CHANNEL_COLUMNS + ', '
                        '(SELECT COUNT(*) FROM channel_subscribers s WHERE s.channel_id = channels.id) AS subscribers '
                        'FROM channels WHERE is_public = 1 AND deleted_at IS NULL '
                        'AND (name LIKE ? OR username LIKE ? OR description LIKE ? OR topics LIKE ?) '
                        'ORDER BY subscribers DESC, id DESC LIMIT ? OFFSET ?',
                        (like, like, like, like, int(limit), int(offset)))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def channels_search_by_ids(self, channel_ids):
        ids = [int(x) for x in channel_ids if x]
        if not ids:
            return []
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + CHANNEL_COLUMNS + ', '
                        '(SELECT COUNT(*) FROM channel_subscribers s WHERE s.channel_id = channels.id) AS subscribers '
                        'FROM channels WHERE id IN (%s) AND deleted_at IS NULL' % ','.join('?' * len(ids)), ids)
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def comment_insert(self, row):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            parent_id = row.get('parent_id')
            root_id = None
            if parent_id:
                cur.execute('SELECT id, root_id, target_kind, target_id FROM channel_comments WHERE id = ? '
                            'AND deleted_at IS NULL', (int(parent_id),))
                parent = cur.fetchone()
                if not parent:
                    conn.rollback()
                    return None, 'Нет ответа'
                root_id = parent['root_id'] or parent['id']
            cur.execute('INSERT INTO channel_comments (target_kind, target_id, channel_id, root_id, parent_id, '
                        'author_user_id, author_login, as_channel_id, text, ct, nonce, epoch, created_ms) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (row['target_kind'], int(row['target_id']), int(row['channel_id']), root_id, parent_id,
                         row['author_user_id'], row['author_login'], row.get('as_channel_id'), row.get('text'),
                         row.get('ct'), row.get('nonce'), row.get('epoch'), now_ms()))
            comment_id = cur.lastrowid
            if root_id is None:
                cur.execute('UPDATE channel_comments SET root_id = ? WHERE id = ?', (comment_id, comment_id))
            conn.commit()
            return comment_id, None
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def comment_row(self, comment_id):
        if row_id(comment_id) is None:
            return None
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT id, target_kind, target_id, channel_id, root_id, parent_id, author_user_id, '
                        'author_login, as_channel_id, text, ct, nonce, epoch, created_ms, edited_ms, pinned, hearted '
                        'FROM channel_comments WHERE id = ? AND deleted_at IS NULL', (int(comment_id),))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def _decorate_comments(self, cur, rows, user_id):
        out = [dict(r) for r in rows]
        if not out:
            return out
        ids = [c['id'] for c in out]
        marks = ','.join('?' * len(ids))
        counts, mine, replies = {}, {}, {}
        cur.execute('SELECT comment_id, COUNT(*) FROM comment_reactions WHERE comment_id IN (%s) '
                    'GROUP BY comment_id' % marks, ids)
        for r in cur.fetchall():
            counts[r[0]] = r[1]
        cur.execute('SELECT comment_id FROM comment_reactions WHERE user_id = ? AND comment_id IN (%s)' % marks,
                    [int(user_id)] + ids)
        for r in cur.fetchall():
            mine[r[0]] = True
        cur.execute('SELECT parent_id, COUNT(*) FROM channel_comments WHERE deleted_at IS NULL '
                    'AND parent_id IN (%s) GROUP BY parent_id' % marks, ids)
        for r in cur.fetchall():
            replies[r[0]] = r[1]
        for c in out:
            c['likes'] = counts.get(c['id'], 0)
            c['liked'] = bool(mine.get(c['id']))
            c['replies'] = replies.get(c['id'], 0)
        return out

    def comments_page(self, target_kind, target_id, user_id, order='new', before_id=None, limit=20):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ('SELECT id, target_kind, target_id, channel_id, root_id, parent_id, author_user_id, author_login, '
                   'as_channel_id, text, ct, nonce, epoch, created_ms, edited_ms, pinned, hearted '
                   'FROM channel_comments WHERE target_kind = ? AND target_id = ? AND deleted_at IS NULL '
                   'AND parent_id IS NULL AND pinned = 0')
            args = [str(target_kind), int(target_id)]
            if order == 'top':
                sql += ' ORDER BY (SELECT COUNT(*) FROM comment_reactions cr WHERE cr.comment_id = channel_comments.id) DESC, id DESC'
            else:
                if before_id:
                    sql += ' AND id < ?'
                    args.append(int(before_id))
                sql += ' ORDER BY id DESC'
            sql += ' LIMIT ?'
            args.append(int(limit) + 1)
            cur.execute(sql, args)
            rows = cur.fetchall()
            has_more = len(rows) > int(limit)
            roots = self._decorate_comments(cur, rows[:int(limit)], user_id)
            cur.execute('SELECT id, target_kind, target_id, channel_id, root_id, parent_id, author_user_id, '
                        'author_login, as_channel_id, text, ct, nonce, epoch, created_ms, edited_ms, pinned, hearted '
                        'FROM channel_comments WHERE target_kind = ? AND target_id = ? AND deleted_at IS NULL '
                        'AND pinned = 1 ORDER BY id DESC LIMIT 1', (str(target_kind), int(target_id)))
            pinned = self._decorate_comments(cur, cur.fetchall(), user_id)
            cur.execute('SELECT COUNT(*) FROM channel_comments WHERE target_kind = ? AND target_id = ? '
                        'AND deleted_at IS NULL', (str(target_kind), int(target_id)))
            total = cur.fetchone()[0]
            return {'roots': roots, 'pinned': pinned[0] if pinned else None, 'total': total, 'has_more': has_more}
        finally:
            conn.close()

    def comment_thread(self, root_id, user_id, limit=500):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT id, target_kind, target_id, channel_id, root_id, parent_id, author_user_id, '
                        'author_login, as_channel_id, text, ct, nonce, epoch, created_ms, edited_ms, pinned, hearted '
                        'FROM channel_comments WHERE root_id = ? AND id != ? AND deleted_at IS NULL '
                        'ORDER BY id LIMIT ?', (int(root_id), int(root_id), int(limit)))
            return self._decorate_comments(cur, cur.fetchall(), user_id)
        finally:
            conn.close()

    def comment_react(self, comment_id, user_id, reaction):
        conn = self.get_fast_connection()
        try:
            if reaction:
                conn.execute('INSERT OR REPLACE INTO comment_reactions (comment_id, user_id, reaction) '
                             'VALUES (?, ?, ?)', (int(comment_id), int(user_id), str(reaction)[:16]))
            else:
                conn.execute('DELETE FROM comment_reactions WHERE comment_id = ? AND user_id = ?',
                             (int(comment_id), int(user_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def comment_reaction_state(self, comment_id, user_id):
        conn = self.get_connection()
        try:
            row = conn.execute('SELECT COUNT(*), COALESCE(MAX(user_id = ?), 0) FROM comment_reactions WHERE comment_id = ?',
                               (int(user_id), int(comment_id))).fetchone()
            return {'likes': row[0], 'liked': bool(row[1])}
        finally:
            conn.close()

    def comment_update(self, comment_id, fields):
        allowed = ('text', 'ct', 'nonce', 'pinned', 'hearted')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(fields[key])
        if not sets:
            return False
        if fields.get('_edited'):
            sets.append('edited_ms = ?')
            args.append(now_ms())
        args.append(int(comment_id))
        conn = self.get_connection()
        try:
            conn.execute('UPDATE channel_comments SET ' + ', '.join(sets) + ' WHERE id = ?', args)
            conn.commit()
            return True
        finally:
            conn.close()

    def comment_delete(self, comment_id):
        conn = self.get_connection()
        try:
            conn.execute('WITH RECURSIVE branch(id) AS (SELECT id FROM channel_comments WHERE id = ? '
                         'UNION SELECT c.id FROM channel_comments c JOIN branch b ON c.parent_id = b.id) '
                         'UPDATE channel_comments SET deleted_at = ? WHERE id IN (SELECT id FROM branch) AND deleted_at IS NULL',
                         (int(comment_id), time.time()))
            conn.commit()
            return True
        finally:
            conn.close()

    def comment_unpin_all(self, target_kind, target_id):
        conn = self.get_connection()
        try:
            conn.execute('UPDATE channel_comments SET pinned = 0 WHERE target_kind = ? AND target_id = ? '
                         'AND pinned = 1', (str(target_kind), int(target_id)))
            conn.commit()
            return True
        finally:
            conn.close()
