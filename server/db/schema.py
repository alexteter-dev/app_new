import sqlite3


class SchemaDb:
    def init_db(self):
        conn = self.get_connection()
        conn.execute('PRAGMA journal_mode=WAL')
        cursor = conn.cursor()
        cursor.executescript('''
            DROP TABLE IF EXISTS user_signed_prekeys;
            DROP TABLE IF EXISTS user_one_time_prekeys;
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS users (
                login TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                user_id INTEGER UNIQUE,
                avatar_version INTEGER DEFAULT 0,
                opaque_password_file BLOB NOT NULL,
                e2ee_salt TEXT,
                encrypted_master_key TEXT,
                master_key_salt TEXT,
                master_key_binding_sig TEXT,
                master_key_binding_sik_pub TEXT
            )
        ''')
        for col, ddl in (
            ('master_key_binding_sig',
             'ALTER TABLE users ADD COLUMN master_key_binding_sig TEXT'),
            ('master_key_binding_sik_pub',
             'ALTER TABLE users ADD COLUMN master_key_binding_sik_pub TEXT'),
        ):
            try:
                cursor.execute(ddl)
            except sqlite3.OperationalError:
                pass
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS devices (
                user_id INTEGER NOT NULL,
                device_id TEXT NOT NULL,
                device_label TEXT,
                device_ik TEXT,
                device_ik_signature TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                last_seen_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, device_id),
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        ''')
        for col, ddl in (
            ('device_ik', 'ALTER TABLE devices ADD COLUMN device_ik TEXT'),
            ('device_ik_signature', 'ALTER TABLE devices ADD COLUMN device_ik_signature TEXT'),
        ):
            try:
                cursor.execute(ddl)
            except sqlite3.OperationalError:
                pass
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS device_signed_prekeys (
                user_id INTEGER NOT NULL,
                device_id TEXT NOT NULL,
                spk_id INTEGER NOT NULL,
                public_key TEXT NOT NULL,
                signature TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, device_id, spk_id),
                FOREIGN KEY (user_id, device_id) REFERENCES devices(user_id, device_id)
            )
        ''')
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_spk_device '
            'ON device_signed_prekeys (user_id, device_id, spk_id)'
        )
        try:
            cursor.execute('PRAGMA index_list("device_signed_prekeys")')
            pk_cols = []
            for idx in cursor.fetchall():
                idx_name, _, _, origin, _ = (
                    idx[0], idx[1], idx[2], idx[3], idx[4]
                )
                if origin == 'pk':
                    cursor.execute(f'PRAGMA index_info("{idx_name}")')
                    pk_cols = [r[2] for r in cursor.fetchall()]
                    break
            if pk_cols == ['user_id', 'device_id']:
                cursor.executescript('''
                    ALTER TABLE device_signed_prekeys RENAME TO _spk_old;
                    CREATE TABLE device_signed_prekeys (
                        user_id INTEGER NOT NULL,
                        device_id TEXT NOT NULL,
                        spk_id INTEGER NOT NULL,
                        public_key TEXT NOT NULL,
                        signature TEXT NOT NULL,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (user_id, device_id, spk_id),
                        FOREIGN KEY (user_id, device_id)
                          REFERENCES devices(user_id, device_id)
                    );
                    INSERT INTO device_signed_prekeys
                        (user_id, device_id, spk_id, public_key, signature,
                         created_at)
                    SELECT user_id, device_id, spk_id, public_key, signature,
                           created_at
                    FROM _spk_old;
                    DROP TABLE _spk_old;
                    CREATE INDEX IF NOT EXISTS idx_spk_device
                      ON device_signed_prekeys (user_id, device_id, spk_id);
                ''')
        except sqlite3.OperationalError:
            pass
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS device_one_time_prekeys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                device_id TEXT NOT NULL,
                opk_id INTEGER NOT NULL,
                public_key TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, device_id, opk_id),
                FOREIGN KEY (user_id, device_id) REFERENCES devices(user_id, device_id)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_dopk_owner ON device_one_time_prekeys (user_id, device_id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_group_id TEXT NOT NULL,
                sender_user_id INTEGER NOT NULL,
                sender_login TEXT NOT NULL,
                sender_device_id TEXT NOT NULL,
                receiver_user_id INTEGER NOT NULL,
                receiver_login TEXT NOT NULL,
                target_device_id TEXT NOT NULL,
                wire TEXT NOT NULL,
                file_id INTEGER,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                client_timestamp TEXT,
                nonce TEXT
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_msg_recv ON messages (receiver_user_id, target_device_id, id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_msg_group ON messages (message_group_id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_name TEXT NOT NULL,
                file_type TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                file_data BLOB NOT NULL,
                thumbnail_data BLOB,
                nonce_file TEXT NOT NULL,
                nonce_thumbnail TEXT,
                uploaded_by TEXT NOT NULL,
                uploaded_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                is_image_only INTEGER DEFAULT 0,
                FOREIGN KEY (uploaded_by) REFERENCES users(login)
            )
        ''')
        for _col, _ddl in (
            ('storage_path', 'ALTER TABLE files ADD COLUMN storage_path TEXT'),
            ('is_complete', 'ALTER TABLE files ADD COLUMN is_complete INTEGER DEFAULT 1'),
        ):
            try:
                cursor.execute(_ddl)
            except sqlite3.OperationalError:
                pass
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS archive (
                archive_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                peer_user_id INTEGER,
                peer_login TEXT,
                peer_handle TEXT,
                ciphertext TEXT NOT NULL,
                nonce TEXT NOT NULL,
                message_group_id TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        for col, ddl in (
            ('peer_handle', 'ALTER TABLE archive ADD COLUMN peer_handle TEXT'),
        ):
            try:
                cursor.execute(ddl)
            except sqlite3.OperationalError:
                pass
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_archive_owner ON archive (user_id, peer_user_id, archive_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_archive_handle ON archive (user_id, peer_handle, archive_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_archive_mgid ON archive (user_id, peer_handle, message_group_id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS device_pairings (
                pair_id TEXT PRIMARY KEY,
                code_hash TEXT NOT NULL,
                primary_user_id INTEGER NOT NULL,
                epk_a_pub TEXT NOT NULL,
                epk_b_pub TEXT,
                sealed_bundle TEXT,
                attempts INTEGER DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                expires_at DATETIME NOT NULL
            )
        ''')
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_pairings_hash '
            'ON device_pairings (code_hash)'
        )
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                user_id INTEGER,
                ts DATETIME DEFAULT CURRENT_TIMESTAMP,
                extra TEXT
            )
        ''')
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log (ts)'
        )
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS user_encrypted_blobs (
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                ciphertext TEXT NOT NULL,
                nonce TEXT NOT NULL,
                version INTEGER DEFAULT 1,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, kind)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS contacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contact_owner TEXT NOT NULL,
                contact_login TEXT NOT NULL,
                FOREIGN KEY (contact_owner) REFERENCES users(login),
                FOREIGN KEY (contact_login) REFERENCES users(login),
                UNIQUE(contact_owner, contact_login)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS contact_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_login TEXT NOT NULL,
                contact_login TEXT NOT NULL,
                display_name TEXT,
                FOREIGN KEY (user_login) REFERENCES users(login),
                FOREIGN KEY (contact_login) REFERENCES users(login),
                UNIQUE(user_login, contact_login)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS user_sessions (
                session_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                user_login TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                last_used_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                expires_at DATETIME NOT NULL,
                is_active INTEGER DEFAULT 1,
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (user_login) REFERENCES users(login)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS cleanup_settings (
                user_id INTEGER PRIMARY KEY,
                cleanup_interval INTEGER DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS user_avatars (
                user_id INTEGER PRIMARY KEY,
                avatar_data BLOB NOT NULL,
                file_size INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS opaque_login_states (
                state_id TEXT PRIMARY KEY,
                login TEXT NOT NULL,
                server_state BLOB NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                expires_at DATETIME NOT NULL,
                FOREIGN KEY (login) REFERENCES users(login)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS login_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                login TEXT NOT NULL,
                device_id TEXT NOT NULL,
                attempts INTEGER DEFAULT 0,
                last_attempt TIMESTAMP,
                blocked_until TIMESTAMP,
                UNIQUE(login, device_id)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS user_public_keys (
                user_id INTEGER PRIMARY KEY,
                public_key TEXT NOT NULL,
                signature TEXT NOT NULL,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS used_nonces (
                nonce TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                expires_at DATETIME NOT NULL,
                PRIMARY KEY (nonce, user_id)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS user_status (
                user_id INTEGER PRIMARY KEY,
                status TEXT DEFAULT 'offline',
                last_seen DATETIME DEFAULT CURRENT_TIMESTAMP,
                last_seen_ms INTEGER DEFAULT 0,
                visibility TEXT DEFAULT 'hidden',
                current_device_id TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        ''')
        for _col, _ddl in (
            ('last_seen_ms', 'ALTER TABLE user_status ADD COLUMN last_seen_ms INTEGER DEFAULT 0'),
            ('visibility', "ALTER TABLE user_status ADD COLUMN visibility TEXT DEFAULT 'hidden'"),
        ):
            try:
                cursor.execute(_ddl)
            except sqlite3.OperationalError:
                pass
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS active_connections (
                session_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                device_id TEXT NOT NULL,
                connected_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                last_ping DATETIME DEFAULT CURRENT_TIMESTAMP,
                is_online INTEGER DEFAULT 1,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS stories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                author_user_id INTEGER NOT NULL,
                author_login TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                expires_at DATETIME NOT NULL,
                active INTEGER DEFAULT 1
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS story_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                story_id INTEGER NOT NULL,
                author_user_id INTEGER NOT NULL,
                author_login TEXT NOT NULL,
                ordinal INTEGER DEFAULT 0,
                file_id INTEGER,
                media_type TEXT NOT NULL,
                duration_ms INTEGER DEFAULT 0,
                width INTEGER DEFAULT 0,
                height INTEGER DEFAULT 0,
                meta_ct TEXT,
                nonce_meta TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                expires_at DATETIME NOT NULL,
                active INTEGER DEFAULT 1
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_story_items_author ON story_items (author_user_id, active, expires_at)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_story_items_story ON story_items (story_id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS story_keys (
                story_id INTEGER NOT NULL,
                recipient_user_id INTEGER NOT NULL,
                wrapped_key TEXT NOT NULL,
                PRIMARY KEY (story_id, recipient_user_id)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_story_keys_recipient ON story_keys (recipient_user_id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS story_views (
                item_id INTEGER NOT NULL,
                viewer_user_id INTEGER NOT NULL,
                viewed_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (item_id, viewer_user_id)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS story_likes (
                item_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (item_id, user_id)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS story_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                login TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_story_comments_item ON story_comments (item_id, id)')
        self._migrate_v2(cursor)
        self._migrate_v3(cursor)
        self._migrate_v4(cursor)
        self._migrate_v5(cursor)
        self._migrate_v6(cursor)
        self._migrate_v7(cursor)
        self._migrate_v8(cursor)
        self._migrate_v9(cursor)
        self._migrate_v10(cursor)
        self._migrate_v11(cursor)
        self._migrate_v12(cursor)
        self._migrate_v13(cursor)
        self._migrate_v14(cursor)
        self._migrate_v15(cursor)
        self._migrate_v16(cursor)
        conn.commit()
        conn.close()

    def _migrate_v2(self, cursor):
        cursor.execute('CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT)')
        for _ddl in (
            'ALTER TABLE files ADD COLUMN layout TEXT',
            'ALTER TABLE files ADD COLUMN ref_at REAL',
            'ALTER TABLE files ADD COLUMN deleted_at REAL',
        ):
            try:
                cursor.execute(_ddl)
            except sqlite3.OperationalError:
                pass
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS file_access (
                file_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY (file_id, user_id)
            ) WITHOUT ROWID
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_msg_file ON messages (file_id) WHERE file_id IS NOT NULL')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_msg_ts ON messages (timestamp)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_msg_pair ON messages (sender_user_id, receiver_user_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_story_items_file ON story_items (file_id) WHERE file_id IS NOT NULL')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_files_owner ON files (uploaded_by)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_files_state ON files (is_complete, deleted_at, uploaded_at)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_sessions_user ON user_sessions (user_id, is_active)')
        try:
            cursor.execute('ALTER TABLE user_sessions ADD COLUMN device_id TEXT')
        except Exception:
            pass
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_sessions_device ON user_sessions (user_id, device_id, is_active)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_nonces_exp ON used_nonces (expires_at)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_contacts_login ON contacts (contact_login)')
        cursor.execute("SELECT value FROM schema_meta WHERE key = 'v2'")
        if cursor.fetchone():
            return
        cursor.execute('''
            DELETE FROM archive
            WHERE message_group_id IS NOT NULL AND message_group_id != ''
              AND archive_id NOT IN (
                SELECT MIN(archive_id) FROM archive
                WHERE message_group_id IS NOT NULL AND message_group_id != ''
                GROUP BY user_id, peer_handle, message_group_id
              )
        ''')
        cursor.execute('''
            INSERT OR IGNORE INTO file_access (file_id, user_id)
            SELECT DISTINCT file_id, sender_user_id FROM messages
            WHERE file_id IS NOT NULL AND sender_user_id != 0
        ''')
        cursor.execute('''
            INSERT OR IGNORE INTO file_access (file_id, user_id)
            SELECT DISTINCT file_id, receiver_user_id FROM messages
            WHERE file_id IS NOT NULL
        ''')
        cursor.execute('''
            UPDATE files SET ref_at = CAST(strftime('%s', 'now') AS REAL)
            WHERE ref_at IS NULL AND (
                EXISTS (SELECT 1 FROM messages m WHERE m.file_id = files.id)
                OR EXISTS (SELECT 1 FROM story_items si WHERE si.file_id = files.id))
        ''')
        cursor.execute("UPDATE files SET layout = 'chunked' WHERE layout IS NULL AND storage_path IS NOT NULL")
        cursor.execute("UPDATE files SET layout = 'dbblob' WHERE layout IS NULL AND storage_path IS NULL")
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v2', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v3(self, cursor):
        for _ddl in (
            'ALTER TABLE messages ADD COLUMN server_ms INTEGER',
            'ALTER TABLE archive ADD COLUMN server_ms INTEGER',
        ):
            try:
                cursor.execute(_ddl)
            except sqlite3.OperationalError:
                pass
        cursor.execute("SELECT value FROM schema_meta WHERE key = 'v3'")
        if cursor.fetchone():
            return
        cursor.execute("UPDATE messages SET server_ms = CAST(strftime('%s', timestamp) AS INTEGER) * 1000 "
                       "WHERE server_ms IS NULL AND timestamp IS NOT NULL")
        cursor.execute("DELETE FROM user_encrypted_blobs WHERE kind LIKE 'device_recovery%' OR kind = 'device_owners'")
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v3', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v4(self, cursor):
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_user_id INTEGER NOT NULL,
                owner_login TEXT NOT NULL,
                name TEXT NOT NULL,
                avatar_file_id INTEGER,
                epoch INTEGER NOT NULL DEFAULT 1,
                settings TEXT,
                created_ms INTEGER NOT NULL DEFAULT 0,
                deleted_at REAL
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_groups_owner ON groups (owner_user_id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS group_members (
                group_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                login TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'member',
                rights TEXT,
                restricted TEXT,
                until_ms INTEGER,
                joined_ms INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (group_id, user_id)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_gmem_user ON group_members (user_id, group_id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS group_keys (
                group_id INTEGER NOT NULL,
                epoch INTEGER NOT NULL,
                recipient_user_id INTEGER NOT NULL,
                wrapped_key TEXT NOT NULL,
                PRIMARY KEY (group_id, epoch, recipient_user_id)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS group_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                sender_user_id INTEGER NOT NULL,
                sender_login TEXT NOT NULL,
                mgid TEXT,
                ct TEXT,
                nonce TEXT,
                epoch INTEGER,
                topic_id INTEGER,
                reply_to INTEGER,
                server_ms INTEGER NOT NULL DEFAULT 0,
                edited_ms INTEGER,
                deleted_at REAL
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_gmsg_feed ON group_messages (group_id, id)')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_gmsg_mgid ON group_messages (group_id, mgid) WHERE mgid IS NOT NULL')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS group_topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                icon TEXT,
                closed INTEGER NOT NULL DEFAULT 0,
                pinned INTEGER NOT NULL DEFAULT 0,
                created_ms INTEGER NOT NULL DEFAULT 0,
                deleted_at REAL
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_gtopic_group ON group_topics (group_id, id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS group_invites (
                code TEXT PRIMARY KEY,
                group_id INTEGER NOT NULL,
                created_by TEXT,
                expires_ms INTEGER,
                limit_uses INTEGER,
                uses INTEGER NOT NULL DEFAULT 0,
                revoked INTEGER NOT NULL DEFAULT 0,
                created_ms INTEGER NOT NULL DEFAULT 0
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_ginv_group ON group_invites (group_id, created_ms)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS group_admin_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                actor_login TEXT,
                action TEXT,
                target TEXT,
                created_ms INTEGER NOT NULL DEFAULT 0
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_glog_group ON group_admin_log (group_id, id)')
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v4', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v5(self, cursor):
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_user_id INTEGER NOT NULL,
                owner_login TEXT NOT NULL,
                name TEXT NOT NULL,
                username TEXT,
                description TEXT,
                is_public INTEGER NOT NULL DEFAULT 1,
                avatar_file_id INTEGER,
                author_sign INTEGER NOT NULL DEFAULT 0,
                comments_mode TEXT NOT NULL DEFAULT 'subs',
                reactions TEXT,
                topics TEXT,
                epoch INTEGER NOT NULL DEFAULT 1,
                created_ms INTEGER NOT NULL DEFAULT 0,
                deleted_at REAL
            )
        ''')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_channels_username ON channels (username) WHERE username IS NOT NULL')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_channels_owner ON channels (owner_user_id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS channel_subscribers (
                channel_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                login TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'sub',
                rights TEXT,
                muted INTEGER NOT NULL DEFAULT 0,
                comment_banned INTEGER NOT NULL DEFAULT 0,
                joined_ms INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (channel_id, user_id)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_chsub_user ON channel_subscribers (user_id, channel_id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS channel_keys (
                channel_id INTEGER NOT NULL,
                epoch INTEGER NOT NULL,
                recipient_user_id INTEGER NOT NULL,
                wrapped_key TEXT NOT NULL,
                PRIMARY KEY (channel_id, epoch, recipient_user_id)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS channel_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                author_user_id INTEGER NOT NULL,
                author_login TEXT NOT NULL,
                mgid TEXT,
                text TEXT,
                attachments TEXT,
                ct TEXT,
                nonce TEXT,
                epoch INTEGER,
                options TEXT,
                video_id INTEGER,
                state TEXT NOT NULL DEFAULT 'published',
                publish_ms INTEGER,
                server_ms INTEGER NOT NULL DEFAULT 0,
                edited_ms INTEGER,
                pinned INTEGER NOT NULL DEFAULT 0,
                silent INTEGER NOT NULL DEFAULT 0,
                comments_off INTEGER NOT NULL DEFAULT 0,
                deleted_at REAL
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_chpost_feed ON channel_posts (channel_id, id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_chpost_due ON channel_posts (state, publish_ms)')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_chpost_mgid ON channel_posts (channel_id, mgid) WHERE mgid IS NOT NULL')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS channel_post_views (
                post_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY (post_id, user_id)
            ) WITHOUT ROWID
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS channel_reactions (
                post_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                reaction TEXT NOT NULL,
                PRIMARY KEY (post_id, user_id)
            ) WITHOUT ROWID
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS channel_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_kind TEXT NOT NULL,
                target_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                root_id INTEGER,
                parent_id INTEGER,
                author_user_id INTEGER NOT NULL,
                author_login TEXT NOT NULL,
                as_channel_id INTEGER,
                text TEXT,
                ct TEXT,
                nonce TEXT,
                epoch INTEGER,
                created_ms INTEGER NOT NULL DEFAULT 0,
                edited_ms INTEGER,
                pinned INTEGER NOT NULL DEFAULT 0,
                hearted INTEGER NOT NULL DEFAULT 0,
                deleted_at REAL
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_chcom_target ON channel_comments (target_kind, target_id, id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_chcom_root ON channel_comments (root_id, id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS comment_reactions (
                comment_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                reaction TEXT NOT NULL,
                PRIMARY KEY (comment_id, user_id)
            ) WITHOUT ROWID
        ''')
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v5', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v6(self, cursor):
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                author_user_id INTEGER NOT NULL,
                author_login TEXT NOT NULL,
                title TEXT,
                description TEXT,
                is_short INTEGER NOT NULL DEFAULT 0,
                visibility TEXT NOT NULL DEFAULT 'public',
                comments_enabled INTEGER NOT NULL DEFAULT 1,
                downloads_enabled INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                width INTEGER,
                height INTEGER,
                source_file_id INTEGER,
                cover_file_id INTEGER,
                board_file_id INTEGER,
                board_cols INTEGER,
                board_rows INTEGER,
                board_step_ms INTEGER,
                state TEXT NOT NULL DEFAULT 'uploading',
                stage TEXT,
                progress REAL NOT NULL DEFAULT 0,
                error TEXT,
                job_id INTEGER,
                ladder_done INTEGER NOT NULL DEFAULT 0,
                transcript TEXT,
                transcript_state TEXT,
                views INTEGER NOT NULL DEFAULT 0,
                created_ms INTEGER NOT NULL DEFAULT 0,
                published_ms INTEGER,
                deleted_at REAL
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_videos_channel ON videos (channel_id, id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_videos_state ON videos (state, id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_videos_author ON videos (author_user_id, id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS video_variants (
                video_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                width INTEGER,
                height INTEGER,
                bitrate INTEGER,
                codecs TEXT,
                file_id INTEGER,
                bytes INTEGER NOT NULL DEFAULT 0,
                init_len INTEGER NOT NULL DEFAULT 0,
                seg_count INTEGER NOT NULL DEFAULT 0,
                ready INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (video_id, name)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS video_segments (
                video_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                idx INTEGER NOT NULL,
                offset INTEGER NOT NULL,
                length INTEGER NOT NULL,
                start_ms INTEGER NOT NULL,
                dur_ms INTEGER NOT NULL,
                PRIMARY KEY (video_id, name, idx)
            ) WITHOUT ROWID
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS video_rates (
                video_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                value INTEGER NOT NULL,
                PRIMARY KEY (video_id, user_id)
            ) WITHOUT ROWID
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS video_views (
                video_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                created_ms INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (video_id, user_id)
            ) WITHOUT ROWID
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS video_saved (
                user_id INTEGER NOT NULL,
                video_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                created_ms INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, video_id, kind)
            ) WITHOUT ROWID
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS video_pos (
                user_id INTEGER NOT NULL,
                video_id INTEGER NOT NULL,
                position_ms INTEGER NOT NULL DEFAULT 0,
                updated_ms INTEGER NOT NULL DEFAULT 0,
                device_label TEXT,
                PRIMARY KEY (user_id, video_id)
            ) WITHOUT ROWID
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS video_hidden (
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                target_id INTEGER NOT NULL,
                created_ms INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, kind, target_id)
            ) WITHOUT ROWID
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS watch_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                video_id INTEGER NOT NULL,
                position_ms INTEGER NOT NULL DEFAULT 0,
                watched_ms INTEGER NOT NULL DEFAULT 0,
                stalls INTEGER NOT NULL DEFAULT 0,
                stall_ms INTEGER NOT NULL DEFAULT 0,
                ttff_ms INTEGER NOT NULL DEFAULT 0,
                quality TEXT,
                created_ms INTEGER NOT NULL DEFAULT 0
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_watch_user ON watch_events (user_id, id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_watch_video ON watch_events (video_id, id)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS video_stats (
                video_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                impressions INTEGER NOT NULL DEFAULT 0,
                views INTEGER NOT NULL DEFAULT 0,
                watch_ms INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (video_id, day)
            ) WITHOUT ROWID
        ''')
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v6', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v7(self, cursor):
        cursor.execute('CREATE TABLE IF NOT EXISTS topics (slug TEXT PRIMARY KEY, parent TEXT, title TEXT NOT NULL, markers TEXT) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS video_topics (video_id INTEGER NOT NULL, topic TEXT NOT NULL, weight REAL NOT NULL DEFAULT 1, PRIMARY KEY (video_id, topic)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS channel_topic_weights (channel_id INTEGER NOT NULL, topic TEXT NOT NULL, weight REAL NOT NULL DEFAULT 1, manual INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (channel_id, topic)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS impressions (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, video_id INTEGER NOT NULL, place TEXT, source TEXT, created_ms INTEGER NOT NULL DEFAULT 0, opened INTEGER NOT NULL DEFAULT 0)')
        cursor.execute('CREATE TABLE IF NOT EXISTS video_agg (video_id INTEGER PRIMARY KEY, topic TEXT, dur_bucket TEXT, views_counted INTEGER NOT NULL DEFAULT 0, impressions INTEGER NOT NULL DEFAULT 0, opens INTEGER NOT NULL DEFAULT 0, share_sum REAL NOT NULL DEFAULT 0, rel_ret REAL NOT NULL DEFAULT 0, ret30 REAL NOT NULL DEFAULT 0, likes INTEGER NOT NULL DEFAULT 0, dislikes INTEGER NOT NULL DEFAULT 0, not_interested INTEGER NOT NULL DEFAULT 0, skips INTEGER NOT NULL DEFAULT 0, subs_after INTEGER NOT NULL DEFAULT 0, level REAL NOT NULL DEFAULT 2.7, level_fixed INTEGER NOT NULL DEFAULT 0, evergreen INTEGER NOT NULL DEFAULT 0, early_rel REAL NOT NULL DEFAULT 0, stage INTEGER NOT NULL DEFAULT 1, stage_reason TEXT, stage_ms INTEGER NOT NULL DEFAULT 0, shown_subs INTEGER NOT NULL DEFAULT 0, shown_new INTEGER NOT NULL DEFAULT 0, updated_ms INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS bucket_median (topic TEXT NOT NULL, dur_bucket TEXT NOT NULL, median_share REAL NOT NULL DEFAULT 0, samples INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (topic, dur_bucket)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS cowatch (video_a INTEGER NOT NULL, video_b INTEGER NOT NULL, strength REAL NOT NULL DEFAULT 0, updated_ms INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (video_a, video_b)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS user_interests (user_id INTEGER NOT NULL, topic TEXT NOT NULL, weight REAL NOT NULL DEFAULT 0, level REAL, done INTEGER NOT NULL DEFAULT 0, updated_ms INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, topic)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS user_negatives (user_id INTEGER NOT NULL, kind TEXT NOT NULL, ref_id INTEGER NOT NULL, until_ms INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, kind, ref_id)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS user_prefs (user_id INTEGER PRIMARY KEY, watch_history INTEGER NOT NULL DEFAULT 1, search_history INTEGER NOT NULL DEFAULT 1, interests INTEGER NOT NULL DEFAULT 1, picked_topics TEXT, langs TEXT, updated_ms INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS search_terms (kind TEXT NOT NULL, ref_id INTEGER NOT NULL, term TEXT NOT NULL, weight REAL NOT NULL DEFAULT 1, PRIMARY KEY (kind, ref_id, term)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS search_vocab (kind TEXT NOT NULL, term TEXT NOT NULL, docs INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (kind, term)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS transcript_marks (video_id INTEGER NOT NULL, at_ms INTEGER NOT NULL, text TEXT, PRIMARY KEY (video_id, at_ms)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS search_queries (norm TEXT PRIMARY KEY, accounts INTEGER NOT NULL DEFAULT 0, hits INTEGER NOT NULL DEFAULT 0, updated_ms INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS search_query_users (norm TEXT NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY (norm, user_id)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS search_history (user_id INTEGER NOT NULL, norm TEXT NOT NULL, created_ms INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, norm)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS query_channel (norm TEXT NOT NULL, channel_id INTEGER NOT NULL, weight REAL NOT NULL DEFAULT 0, accounts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (norm, channel_id)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS query_channel_users (norm TEXT NOT NULL, channel_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY (norm, channel_id, user_id)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS channel_profile (channel_id INTEGER PRIMARY KEY, phrases TEXT, dropped TEXT, level REAL NOT NULL DEFAULT 2.7, alive REAL NOT NULL DEFAULT 0, engagement REAL NOT NULL DEFAULT 0, returns_share REAL NOT NULL DEFAULT 0, median_rel REAL NOT NULL DEFAULT 0, last_post_ms INTEGER NOT NULL DEFAULT 0, stuffing REAL NOT NULL DEFAULT 0, updated_ms INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS channel_audience (channel_id INTEGER NOT NULL, topic TEXT NOT NULL, weight REAL NOT NULL DEFAULT 0, level REAL, PRIMARY KEY (channel_id, topic)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS rec_limits (kind TEXT NOT NULL, ref_id INTEGER NOT NULL, reason TEXT, factor REAL NOT NULL DEFAULT 1, block_stage INTEGER NOT NULL DEFAULT 0, until_ms INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (kind, ref_id)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS feed_snapshots (id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, kind TEXT, items TEXT, created_ms INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS rec_counters (day TEXT NOT NULL, name TEXT NOT NULL, value REAL NOT NULL DEFAULT 0, PRIMARY KEY (day, name)) WITHOUT ROWID')
        for _ddl in (
            'ALTER TABLE watch_events ADD COLUMN duration_ms INTEGER NOT NULL DEFAULT 0',
            'ALTER TABLE watch_events ADD COLUMN source TEXT',
            'ALTER TABLE watch_events ADD COLUMN counted INTEGER NOT NULL DEFAULT 0',
            'ALTER TABLE watch_events ADD COLUMN skipped INTEGER NOT NULL DEFAULT 0',
            'ALTER TABLE watch_events ADD COLUMN share REAL NOT NULL DEFAULT 0',
            'ALTER TABLE watch_events ADD COLUMN reached30 INTEGER NOT NULL DEFAULT 0',
        ):
            try:
                cursor.execute(_ddl)
            except sqlite3.OperationalError:
                pass
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_vtopic_topic ON video_topics (topic, weight)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_imp_user ON impressions (user_id, video_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_imp_video ON impressions (video_id, created_ms)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_agg_topic ON video_agg (topic, rel_ret)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_agg_level ON video_agg (topic, level)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_cowatch_a ON cowatch (video_a, strength)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_terms_lookup ON search_terms (kind, term, weight)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_qch_norm ON query_channel (norm, weight)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_watch_counted ON watch_events (video_id, counted, created_ms)')
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v7', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v8(self, cursor):
        cursor.execute('CREATE TABLE IF NOT EXISTS rooms (id INTEGER PRIMARY KEY AUTOINCREMENT, scope_kind TEXT NOT NULL, scope_id INTEGER NOT NULL, title TEXT, mode TEXT NOT NULL DEFAULT "all", owner_user_id INTEGER NOT NULL, owner_login TEXT, epoch INTEGER NOT NULL DEFAULT 1, state TEXT NOT NULL DEFAULT "live", mute_new INTEGER NOT NULL DEFAULT 0, created_ms INTEGER NOT NULL DEFAULT 0, ended_ms INTEGER NOT NULL DEFAULT 0)')
        cursor.execute('CREATE TABLE IF NOT EXISTS room_members (room_id INTEGER NOT NULL, user_id INTEGER NOT NULL, login TEXT, role TEXT NOT NULL DEFAULT "listener", muted INTEGER NOT NULL DEFAULT 0, hand INTEGER NOT NULL DEFAULT 0, joined_ms INTEGER NOT NULL DEFAULT 0, left_ms INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (room_id, user_id)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS room_keys (room_id INTEGER NOT NULL, epoch INTEGER NOT NULL, user_id INTEGER NOT NULL, wrapped_key TEXT NOT NULL, created_ms INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (room_id, epoch, user_id)) WITHOUT ROWID')
        cursor.execute('CREATE TABLE IF NOT EXISTS room_log (id INTEGER PRIMARY KEY AUTOINCREMENT, room_id INTEGER NOT NULL, actor_login TEXT, action TEXT, target TEXT, created_ms INTEGER NOT NULL DEFAULT 0)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_rooms_scope ON rooms (scope_kind, scope_id, state)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_room_members_user ON room_members (user_id, left_ms)')
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v8', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v9(self, cursor):
        for stmt in ('ALTER TABLE videos ADD COLUMN ai_made INTEGER NOT NULL DEFAULT 0',
                     'ALTER TABLE user_prefs ADD COLUMN hide_ai INTEGER NOT NULL DEFAULT 0'):
            try:
                cursor.execute(stmt)
            except Exception:
                pass
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_watch_user ON watch_events (user_id, created_ms)')
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v9', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v10(self, cursor):
        for stmt in ('ALTER TABLE channels ADD COLUMN settings TEXT',):
            try:
                cursor.execute(stmt)
            except Exception:
                pass
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v10', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v16(self, cursor):
        cursor.execute("CREATE TABLE IF NOT EXISTS live_streams (id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL, owner_user_id INTEGER NOT NULL, title TEXT NOT NULL, mime TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'starting', created_ms INTEGER NOT NULL, heartbeat_ms INTEGER NOT NULL, ended_ms INTEGER NOT NULL DEFAULT 0, last_seq INTEGER NOT NULL DEFAULT -1, consumed_seq INTEGER NOT NULL DEFAULT -1, last_digest TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', FOREIGN KEY(channel_id) REFERENCES channels(id) ON DELETE CASCADE)")
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_live_state ON live_streams(state, heartbeat_ms)')
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v16', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v15(self, cursor):
        cursor.execute('CREATE TABLE IF NOT EXISTS file_upload_keys (uploaded_by TEXT NOT NULL, upload_key TEXT NOT NULL, digest TEXT NOT NULL, file_id INTEGER NOT NULL, PRIMARY KEY(uploaded_by, upload_key), FOREIGN KEY(file_id) REFERENCES files(id) ON DELETE CASCADE) WITHOUT ROWID')
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v15', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v14(self, cursor):
        cursor.execute("CREATE TABLE IF NOT EXISTS channel_playlists (id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', visibility TEXT NOT NULL DEFAULT 'public', updated_ms INTEGER NOT NULL, FOREIGN KEY(channel_id) REFERENCES channels(id) ON DELETE CASCADE)")
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_channel_playlists_channel ON channel_playlists(channel_id, id)')
        cursor.execute('CREATE TABLE IF NOT EXISTS channel_playlist_items (playlist_id INTEGER NOT NULL, video_id INTEGER NOT NULL, position INTEGER NOT NULL, PRIMARY KEY(playlist_id, video_id), FOREIGN KEY(playlist_id) REFERENCES channel_playlists(id) ON DELETE CASCADE, FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE CASCADE) WITHOUT ROWID')
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v14', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v13(self, cursor):
        cursor.execute("CREATE TABLE IF NOT EXISTS content_reports (id INTEGER PRIMARY KEY AUTOINCREMENT, reporter_user_id INTEGER NOT NULL, target_kind TEXT NOT NULL, target_id INTEGER NOT NULL, reason TEXT NOT NULL, details TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'new', created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL)")
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_content_reports_user ON content_reports(reporter_user_id, created_ms)')
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_content_reports_open ON content_reports(reporter_user_id, target_kind, target_id) WHERE state = 'new'")
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v13', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v12(self, cursor):
        cursor.execute('CREATE TABLE IF NOT EXISTS profile_photos (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, image BLOB NOT NULL, is_primary INTEGER NOT NULL DEFAULT 0, created_ms INTEGER NOT NULL DEFAULT 0)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_profile_photos_owner ON profile_photos(user_id, id)')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_profile_photo_primary ON profile_photos(user_id) WHERE is_primary = 1')
        cursor.execute('CREATE TABLE IF NOT EXISTS profile_appearance (user_id INTEGER PRIMARY KEY, background_photo_id INTEGER)')
        cursor.execute('INSERT INTO profile_photos (user_id, image, is_primary, created_ms) SELECT a.user_id, a.avatar_data, 1, CAST(strftime(\'%s\', \'now\') AS INTEGER) * 1000 FROM user_avatars a WHERE a.avatar_data IS NOT NULL AND NOT EXISTS (SELECT 1 FROM profile_photos p WHERE p.user_id = a.user_id)')
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v12', CAST(strftime('%s', 'now') AS TEXT))")

    def _migrate_v11(self, cursor):
        columns = {row[1] for row in cursor.execute('PRAGMA table_info(videos)')}
        if 'media_kind' not in columns:
            cursor.execute("ALTER TABLE videos ADD COLUMN media_kind TEXT NOT NULL DEFAULT 'video' CHECK(media_kind IN ('video','audio'))")
        cursor.execute("CREATE TABLE IF NOT EXISTS music_metadata (media_id INTEGER PRIMARY KEY, artist TEXT NOT NULL DEFAULT '', album TEXT NOT NULL DEFAULT '', updated_ms INTEGER NOT NULL DEFAULT 0, FOREIGN KEY(media_id) REFERENCES videos(id))")
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_videos_kind_state ON videos(media_kind,state,id)')
        cursor.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('v11', CAST(strftime('%s', 'now') AS TEXT))")
