import datetime
import logging
import sqlite3
import threading

from server.config import DB_CACHE_KIB, DB_PATH
from server.db.channels import ChannelsDb
from server.db.contacts import ContactsDb
from server.db.groups import GroupsDb
from server.db.keys import KeysDb
from server.db.maintenance import MaintenanceDb
from server.db.media import MediaDb
from server.db.messages import MessagesDb
from server.db.music import MusicDb
from server.db.schema import SchemaDb
from server.db.rooms import RoomsDb
from server.db.search import SearchDb
from server.db.users import UsersDb
from server.db.video import VideoDb
from server.db.profile_photos import ProfilePhotosDb
from server.db.reports import ReportsDb
from server.db.playlists import PlaylistsDb
from server.db.live import LiveDb


def adapt_datetime(dt):
    return dt.isoformat()


sqlite3.register_adapter(datetime.datetime, adapt_datetime)


log = logging.getLogger('phantom.db')


class PooledConnection(sqlite3.Connection):
    pool = None

    def close(self):
        pool = self.pool
        if pool is None:
            return super().close()
        try:
            if self.in_transaction:
                self.rollback()
        except sqlite3.Error:
            self.discard()
            return
        pool.release(self)

    def discard(self):
        pool, self.pool = self.pool, None
        if pool is not None:
            pool.forget(self)
        try:
            super().close()
        except sqlite3.Error:
            pass


class ConnectionPool:
    def __init__(self, path, keep=2, synchronous='FULL', cache_kib=DB_CACHE_KIB):
        self.path = path
        self.keep = keep
        self.synchronous = synchronous
        self.cache_kib = cache_kib
        self.local = threading.local()

    def open(self):
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30, factory=PooledConnection)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=15000')
        conn.execute('PRAGMA synchronous=%s' % self.synchronous)
        conn.execute('PRAGMA temp_store=MEMORY')
        conn.execute('PRAGMA cache_size=-%d' % self.cache_kib)
        conn.pool = self
        return conn

    def acquire(self):
        idle = getattr(self.local, 'idle', None)
        conn = idle.pop() if idle else self.open()
        live = getattr(self.local, 'live', None)
        if live is None:
            live = self.local.live = []
        live.append(conn)
        return conn

    def forget(self, conn):
        live = getattr(self.local, 'live', None)
        if not live:
            return
        try:
            live.remove(conn)
        except ValueError:
            pass

    def release(self, conn):
        self.forget(conn)
        idle = getattr(self.local, 'idle', None)
        if idle is None:
            idle = self.local.idle = []
        if len(idle) < self.keep:
            idle.append(conn)
        else:
            conn.discard()

    def reclaim(self):
        live = getattr(self.local, 'live', None)
        if not live:
            return 0
        leaked = 0
        for conn in list(live):
            leaked += 1
            try:
                conn.close()
            except Exception:
                conn.discard()
        del live[:]
        return leaked


class Database(SchemaDb, MaintenanceDb, UsersDb, MediaDb, MessagesDb, KeysDb, ContactsDb, ChannelsDb, VideoDb, MusicDb, GroupsDb, SearchDb, RoomsDb, ProfilePhotosDb, ReportsDb, PlaylistsDb, LiveDb):
    def __init__(self, db_path=DB_PATH):
        self.db_path = db_path
        self.pool = ConnectionPool(db_path)
        self.fast_pool = ConnectionPool(db_path, synchronous='NORMAL')
        self.init_db()

    def get_connection(self):
        return self.pool.acquire()

    def get_fast_connection(self):
        return self.fast_pool.acquire()

    def reclaim(self, where=''):
        leaked = self.pool.reclaim() + self.fast_pool.reclaim()
        if leaked:
            log.warning('reclaimed %d leaked connection(s) after %s', leaked, where or 'unit of work')
        return leaked
