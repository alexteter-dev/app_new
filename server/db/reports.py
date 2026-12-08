import time


class ReportsDb:
    def content_report_add(self, user_id, kind, target_id, reason, details):
        conn = self.get_connection()
        try:
            conn.execute('BEGIN IMMEDIATE')
            stamp = int(time.time() * 1000)
            previous = conn.execute("SELECT id FROM content_reports WHERE reporter_user_id = ? AND target_kind = ? AND target_id = ? AND state = 'new'", (user_id, kind, target_id)).fetchone()
            if previous:
                conn.execute('UPDATE content_reports SET reason = ?, details = ?, updated_ms = ? WHERE id = ?', (reason, details, stamp, previous['id']))
                report_id = previous['id']
            else:
                count = conn.execute('SELECT COUNT(*) FROM content_reports WHERE reporter_user_id = ? AND created_ms > ?', (user_id, stamp - 86400000)).fetchone()[0]
                if count >= 20:
                    return None
                report_id = conn.execute('INSERT INTO content_reports (reporter_user_id, target_kind, target_id, reason, details, created_ms, updated_ms) VALUES (?, ?, ?, ?, ?, ?, ?)', (user_id, kind, target_id, reason, details, stamp, stamp)).lastrowid
            conn.commit()
            return report_id
        finally:
            conn.close()
