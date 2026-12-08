import threading
import time

from server.config import METRICS_DB_PATH, METRICS_ENABLED, METRICS_FLUSH_SECONDS
from server.db.core import ConnectionPool

BUCKETS = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 30000)
NB = len(BUCKETS) + 1
CLIENT_EVENTS = {
    'app_start', 'login', 'chat_open', 'fetch_new', 'send_text', 'send_file', 'send_voice', 'send_circle',
    'upload_chunk', 'media_url', 'media_first_byte', 'media_download', 'image_full', 'video_first_frame',
    'story_open', 'sse_connect', 'call_connect',
}
_pool = ConnectionPool(METRICS_DB_PATH, keep=1, synchronous='NORMAL', cache_kib=1000)


def _init():
    conn = _pool.acquire()
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        cols = ', '.join('b%d INTEGER NOT NULL DEFAULT 0' % i for i in range(NB))
        conn.execute('''
            CREATE TABLE IF NOT EXISTS stats (
                minute INTEGER NOT NULL,
                source TEXT NOT NULL,
                name TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                errors INTEGER NOT NULL DEFAULT 0,
                err5 INTEGER NOT NULL DEFAULT 0,
                sum_ms REAL NOT NULL DEFAULT 0,
                max_ms REAL NOT NULL DEFAULT 0,
                %s,
                PRIMARY KEY (minute, source, name)
            ) WITHOUT ROWID
        ''' % cols)
        conn.execute('''
            CREATE TABLE IF NOT EXISTS gauges (
                minute INTEGER NOT NULL,
                name TEXT NOT NULL,
                value REAL NOT NULL,
                PRIMARY KEY (minute, name)
            ) WITHOUT ROWID
        ''')
        conn.commit()
    finally:
        conn.close()


def bucket_index(ms):
    for i, b in enumerate(BUCKETS):
        if ms <= b:
            return i
    return NB - 1


class Aggregator:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {}
        self.started = False

    def record(self, source, name, ms, ok=True, err5=False):
        if not METRICS_ENABLED:
            return
        minute = int(time.time() // 60)
        key = (minute, source, name)
        with self.lock:
            e = self.data.get(key)
            if e is None:
                e = self.data[key] = [0, 0, 0, 0.0, 0.0, [0] * NB]
            e[0] += 1
            if not ok:
                e[1] += 1
            if err5:
                e[2] += 1
            e[3] += ms
            if ms > e[4]:
                e[4] = ms
            e[5][bucket_index(ms)] += 1
        if not self.started:
            self.start()

    def start(self):
        with self.lock:
            if self.started:
                return
            self.started = True
        threading.Thread(target=self._loop, name='metrics-flush', daemon=True).start()

    def _loop(self):
        while True:
            time.sleep(METRICS_FLUSH_SECONDS)
            try:
                self.flush()
            except Exception:
                pass

    def flush(self):
        with self.lock:
            data, self.data = self.data, {}
        if not data:
            return 0
        bcols = ', '.join('b%d' % i for i in range(NB))
        bvals = ', '.join('?' * NB)
        bupd = ', '.join('b%d = b%d + excluded.b%d' % (i, i, i) for i in range(NB))
        sql = ('INSERT INTO stats (minute, source, name, count, errors, err5, sum_ms, max_ms, %s) '
               'VALUES (?, ?, ?, ?, ?, ?, ?, ?, %s) '
               'ON CONFLICT(minute, source, name) DO UPDATE SET count = count + excluded.count, '
               'errors = errors + excluded.errors, err5 = err5 + excluded.err5, sum_ms = sum_ms + excluded.sum_ms, '
               'max_ms = MAX(max_ms, excluded.max_ms), %s' % (bcols, bvals, bupd))
        conn = _pool.acquire()
        try:
            conn.executemany(sql, [(k[0], k[1], k[2], v[0], v[1], v[2], v[3], v[4], *v[5]) for k, v in data.items()])
            conn.commit()
        finally:
            conn.close()
        return len(data)


aggregator = Aggregator()


def record_request(route, ms, status):
    aggregator.record('http', route, ms, ok=status < 400, err5=status >= 500)


def record_client(name, ms, ok):
    aggregator.record('client', name, ms, ok=ok)


def record_job(kind, ms, ok):
    aggregator.record('job', kind, ms, ok=ok)


def set_gauges(values):
    if not METRICS_ENABLED or not values:
        return
    minute = int(time.time() // 60)
    conn = _pool.acquire()
    try:
        conn.executemany('INSERT OR REPLACE INTO gauges (minute, name, value) VALUES (?, ?, ?)',
                         [(minute, k, float(v)) for k, v in values.items() if v is not None])
        conn.commit()
    finally:
        conn.close()


def purge(days):
    cutoff = int(time.time() // 60) - days * 1440
    conn = _pool.acquire()
    try:
        n = conn.execute('DELETE FROM stats WHERE minute < ?', (cutoff,)).rowcount
        n += conn.execute('DELETE FROM gauges WHERE minute < ?', (cutoff,)).rowcount
        conn.commit()
        return n
    finally:
        conn.close()


def _percentile(buckets, count, p):
    if count <= 0:
        return 0.0
    target = p * count
    acc = 0
    lower = 0.0
    for i, n in enumerate(buckets):
        upper = BUCKETS[i] if i < len(BUCKETS) else BUCKETS[-1] * 2
        if n and acc + n >= target:
            frac = (target - acc) / n
            return lower + (upper - lower) * frac
        acc += n
        lower = upper
    return float(BUCKETS[-1] * 2)


def summary(minutes=60, source=None):
    aggregator.flush()
    since = int(time.time() // 60) - int(minutes)
    bsum = ', '.join('SUM(b%d)' % i for i in range(NB))
    conn = _pool.acquire()
    try:
        q = ('SELECT source, name, SUM(count), SUM(errors), SUM(err5), SUM(sum_ms), MAX(max_ms), %s FROM stats '
             'WHERE minute >= ?' % bsum)
        args = [since]
        if source:
            q += ' AND source = ?'
            args.append(source)
        q += ' GROUP BY source, name ORDER BY source, SUM(count) DESC'
        rows = conn.execute(q, args).fetchall()
        gauges = {}
        for r in conn.execute('SELECT name, value, minute FROM gauges WHERE minute >= ? ORDER BY minute', (since,)):
            gauges[r[0]] = r[1]
    finally:
        conn.close()
    out = []
    span = max(60.0, minutes * 60.0)
    for r in rows:
        count = r[2] or 0
        b = [x or 0 for x in r[7:7 + NB]]
        out.append({'source': r[0], 'name': r[1], 'count': count, 'errors': r[3] or 0, 'err5': r[4] or 0,
                    'rps': round(count / span, 3), 'mean_ms': round((r[5] or 0) / count, 1) if count else 0,
                    'p50_ms': round(_percentile(b, count, 0.50), 1), 'p95_ms': round(_percentile(b, count, 0.95), 1),
                    'p99_ms': round(_percentile(b, count, 0.99), 1), 'max_ms': round(r[6] or 0, 1)})
    return {'minutes': minutes, 'rows': out, 'gauges': gauges}


_init()
