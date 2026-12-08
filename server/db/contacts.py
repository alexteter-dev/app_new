class ContactsDb:
    def add_contact(self, owner_login, contact_login):
        conn = self.get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO contacts (contact_owner, contact_login) VALUES (?, ?)
                ON CONFLICT(contact_owner, contact_login) DO NOTHING
            ''', (owner_login, contact_login))
            conn.commit()
            return True
        finally:
            conn.close()

    def remove_contact(self, owner_login, contact_login):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            DELETE FROM contacts WHERE contact_owner = ? AND contact_login = ?
        ''', (owner_login, contact_login))
        conn.commit()
        conn.close()
        return True

    def get_contacts(self, owner_login):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT u.login, u.username, u.user_id, u.avatar_version,
                   EXISTS(SELECT 1 FROM contacts b WHERE b.contact_owner = c.contact_login AND b.contact_login = c.contact_owner) AS mutual
            FROM contacts c
            JOIN users u ON c.contact_login = u.login
            WHERE c.contact_owner = ?
            ORDER BY u.username
        ''', (owner_login,))
        rows = cursor.fetchall()
        conn.close()
        return [dict(r) for r in rows] if rows else []

    def mutual_contacts(self, a_login, b_login):
        if not a_login or not b_login:
            return False
        if a_login == b_login:
            return True
        return self.is_contact(a_login, b_login) and self.is_contact(b_login, a_login)

    def is_contact(self, owner_login, contact_login):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM contacts WHERE contact_owner = ? AND contact_login = ?',
                       (owner_login, contact_login))
        result = cursor.fetchone() is not None
        conn.close()
        return result

    def search_users(self, query, current_login):
        conn = self.get_connection()
        cursor = conn.cursor()
        pattern = f'%{query}%'
        cursor.execute('''
            SELECT login, username, user_id, avatar_version
            FROM users
            WHERE (login LIKE ? OR username LIKE ?) AND login != ?
            LIMIT 20
        ''', (pattern, pattern, current_login))
        rows = cursor.fetchall()
        conn.close()
        return [dict(r) for r in rows] if rows else []

    def get_contact_settings(self, user_login):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT contact_login, display_name FROM contact_settings WHERE user_login = ?
        ''', (user_login,))
        rows = cursor.fetchall()
        conn.close()
        return {row[0]: {'display_name': row[1]} for row in rows}

    def save_contact_settings(self, user_login, contact_login, display_name):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT OR REPLACE INTO contact_settings (user_login, contact_login, display_name)
            VALUES (?, ?, ?)
        ''', (user_login, contact_login, display_name))
        conn.commit()
        conn.close()
        return True

    def get_watchers_of(self, login):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT DISTINCT u.user_id FROM contacts c JOIN users u ON u.login = c.contact_owner '
                       'WHERE c.contact_login = ?', (login,))
        result = [r[0] for r in cursor.fetchall()]
        conn.close()
        return result

    def contact_requests(self, login):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('''
                SELECT u.login, u.username, u.user_id, u.avatar_version
                FROM contacts c JOIN users u ON u.login = c.contact_owner
                WHERE c.contact_login = ?
                  AND NOT EXISTS(SELECT 1 FROM contacts m WHERE m.contact_owner = ? AND m.contact_login = c.contact_owner)
                ORDER BY u.username LIMIT 200
            ''', (login, login))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
