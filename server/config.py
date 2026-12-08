import hashlib
import hmac
import os
import secrets

import opaque_ke_py

import settings


def _env_str(name, default):
    v = os.environ.get(name)
    return default if v is None or v == '' else v


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


SERVER_HOST = settings.SERVER_HOST
SERVER_PORT = settings.RUNNING_PORT
SESSION_HASH_SALT = settings.SESSION_HASH_SALT

_SECRET_KEY_FILE = "secret_key.bin"
if os.path.exists(_SECRET_KEY_FILE):
    with open(_SECRET_KEY_FILE, "rb") as _f:
        SECRET_KEY = _f.read()
else:
    SECRET_KEY = secrets.token_bytes(32)
    with open(_SECRET_KEY_FILE, "wb") as _f:
        _f.write(SECRET_KEY)

TOKEN_LIFETIME = 86400
SESSION_ABSOLUTE_MAX = 30 * 86400
MAX_SESSIONS_PER_USER = 50
SESSION_TOUCH_INTERVAL = 60

TURN_STATIC_SECRET = os.environ.get('PHANTOM_TURN_SECRET', '')
TURN_URLS = os.environ.get('PHANTOM_TURN_URLS', 'turn:phantom.phantomchat.fun:3478?transport=udp,'
                           'turn:phantom.phantomchat.fun:3478?transport=tcp,'
                           'turns:phantom.phantomchat.fun:5349?transport=tcp')
TURN_CRED_TTL = 3600

DEVICE_STALE_DAYS = _env_int('PHANTOM_DEVICE_STALE_DAYS', 60)
DEPRECATED_BLOB_KINDS = ('device_recovery', 'device_owners')

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_VIDEO_BYTES = MAX_FILE_BYTES
MAX_THUMBNAIL_BYTES = 1024 * 1024
MAX_BODY_BYTES = 20 * 1024 * 1024

FILESTORE_DIR = os.path.abspath(_env_str('PHANTOM_FILESTORE', "filestore"))
TRASH_DIR = os.path.join(FILESTORE_DIR, '.trash')
MAX_CHUNK_BYTES = 4 * 1024 * 1024
MAX_UPLOAD_BYTES = 1024 * 1024 * 1024
MIN_FREE_DISK_BYTES = _env_int('PHANTOM_MIN_FREE_DISK_BYTES', 3 * 1024 * 1024 * 1024)
USER_STORAGE_QUOTA_BYTES = _env_int('PHANTOM_USER_QUOTA_BYTES', 20 * 1024 * 1024 * 1024)
os.makedirs(FILESTORE_DIR, exist_ok=True)
os.makedirs(TRASH_DIR, exist_ok=True)


def _free_disk_bytes(path):
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize
    except (AttributeError, OSError):
        try:
            import shutil
            return shutil.disk_usage(path).free
        except Exception:
            return None


_SERVER_SETUP_FILE = "server_setup.bin"
if os.path.exists(_SERVER_SETUP_FILE):
    with open(_SERVER_SETUP_FILE, "rb") as _f:
        SERVER_SETUP_BYTES = _f.read()
else:
    SERVER_SETUP_BYTES = opaque_ke_py.server_setup().to_bytes()
    with open(_SERVER_SETUP_FILE, "wb") as _f:
        _f.write(SERVER_SETUP_BYTES)

RATE_BUCKET_CAPACITY = _env_int('PHANTOM_RATE_CAPACITY', 20)
RATE_BUCKET_REFILL_PER_SEC = _env_int('PHANTOM_RATE_REFILL', 20)
RATE_BUCKET_LRU_CAP = 20000
BLOCK_ATTEMPTS = 8
BLOCK_DURATION = 3600
LOGIN_BUCKET_CAPACITY = 12
LOGIN_BUCKET_REFILL_PER_SEC = 0.05
MEDIA_BUCKET_CAPACITY = 60
MEDIA_BUCKET_REFILL_PER_SEC = 30

SEALED_TOKEN_TTL = 600
SEALED_TOKEN_PREFIX = b'PCSealedToken/v1|'

PAIRING_ENTRY_ATTEMPT_LIMIT = 5
PAIRING_TTL_SECONDS = 600

DB_PATH = _env_str('PHANTOM_DB', 'messenger.db')
DB_CACHE_KIB = _env_int('PHANTOM_DB_CACHE_KIB', 4000)
JOBS_DB_PATH = _env_str('PHANTOM_JOBS_DB', 'jobs.db')
METRICS_DB_PATH = _env_str('PHANTOM_METRICS_DB', 'metrics.db')

EVENTS_MODE = _env_str('PHANTOM_EVENTS', 'inproc')
EVENTS_PUBLISH_ADDR = _env_str('PHANTOM_EVENTS_PUB', '127.0.0.1:6668')
EVENTS_HTTP_ADDR = _env_str('PHANTOM_EVENTS_HTTP', '127.0.0.1:6667')
EVENTS_BUFFER_SIZE = 64
EVENTS_BUFFER_TTL = 120
EVENTS_KEEPALIVE = 25
EVENTS_MAX_PER_DEVICE = 4

WORKER_MODE = _env_str('PHANTOM_WORKER', 'inproc')
WORKER_THREADS = _env_int('PHANTOM_WORKER_THREADS', 2)

MEDIA_ACCEL_PREFIX = _env_str('PHANTOM_MEDIA_ACCEL', '')
MEDIA_URL_TTL = 900
MEDIA_URL_KEY = hmac.new(SECRET_KEY, b'PhantomChats/MediaURL/v1', hashlib.sha256).digest()

MESSAGE_QUEUE_RETENTION_DAYS = _env_int('PHANTOM_MESSAGE_RETENTION_DAYS', 45)
UNSENT_FILE_RETENTION_DAYS = _env_int('PHANTOM_UNSENT_FILE_RETENTION_DAYS', 30)
STORY_MEDIA_RETENTION_DAYS = _env_int('PHANTOM_STORY_MEDIA_RETENTION_DAYS', 30)
TRASH_RETENTION_DAYS = _env_int('PHANTOM_TRASH_RETENTION_DAYS', 14)
ABANDONED_UPLOAD_HOURS = 24
AUDIT_RETENTION_DAYS = 90
INACTIVE_SESSION_RETENTION_DAYS = 30
LOGIN_ATTEMPT_RETENTION_DAYS = 7
JOB_RETENTION_DAYS = 7
METRICS_RETENTION_DAYS = 30
RETENTION_BATCH = 2000

MAX_VIDEO_UPLOAD_BYTES = _env_int('PHANTOM_MAX_VIDEO_BYTES', 4 * 1024 * 1024 * 1024)
VIDEO_JOB_LIMIT = _env_int('PHANTOM_VIDEO_JOBS', 2)
VIDEO_TITLE_MAX = 100
VIDEO_DESC_MAX = 5000
VIDEO_URL_TTL = _env_int('PHANTOM_VIDEO_URL_TTL', 3600)
VIDEO_URL_KEY = hmac.new(SECRET_KEY, b'PhantomChats/VideoURL/v1', hashlib.sha256).digest()
CHANNEL_POST_TEXT_MAX = 8000
CHANNEL_COMMENT_MAX = 2000
CHANNEL_FEED_LIMIT = 30
CHANNEL_MAX_PER_USER = _env_int('PHANTOM_CHANNEL_LIMIT', 20)
GROUP_MAX_PER_USER = _env_int('PHANTOM_GROUP_LIMIT', 200)
GROUP_MAX_MEMBERS = _env_int('PHANTOM_GROUP_MEMBERS', 10000)
GROUP_TEXT_MAX = 8000

METRICS_ENABLED = _env_str('PHANTOM_METRICS', '1') == '1'
METRICS_TOKEN = _env_str('PHANTOM_METRICS_TOKEN', '')
METRICS_FLUSH_SECONDS = 30

REC_LEVEL_CUTOFF = float(_env_str('PHANTOM_REC_LEVEL_CUTOFF', '-1.0'))
REC_EXPLORE_SHARE = float(_env_str('PHANTOM_REC_EXPLORE', '0.12'))
REC_NEW_VIEWER_EXPLORE = float(_env_str('PHANTOM_REC_EXPLORE_NEW', '0.20'))
REC_OLD_PER_CARDS = _env_int('PHANTOM_REC_OLD_PER', 10)
REC_FEED_SNAPSHOT_MS = _env_int('PHANTOM_REC_SNAPSHOT_MS', 600000)
REC_SEARCH_SNAPSHOT_MS = _env_int('PHANTOM_REC_SEARCH_SNAPSHOT_MS', 300000)
REC_STAGE1_IMPRESSIONS = _env_int('PHANTOM_REC_STAGE1', 200)
REC_STAGE2_IMPRESSIONS = _env_int('PHANTOM_REC_STAGE2', 2000)
REC_NEW_AUDIENCE_SHARE = float(_env_str('PHANTOM_REC_NEW_AUDIENCE', '0.20'))
REC_SOURCE_QUOTAS = {'cowatch': 150, 'topic': 120, 'subs': 80, 'fresh': 80, 'explore': 60,
                     'old': 40, 'popular': 120}
REC_QUERY_MIN_ACCOUNTS = _env_int('PHANTOM_REC_QUERY_MIN_ACC', 20)
SEARCH_HISTORY_KEEP = 8

ROOMS_BIND = _env_str('PHANTOM_ROOMS_BIND', '127.0.0.1:6669')
ROOMS_PUBLIC_URL = _env_str('PHANTOM_ROOMS_URL', '/api/rooms_ws')
ROOM_URL_KEY = hmac.new(SECRET_KEY, b'PhantomChats/RoomToken/v1', hashlib.sha256).digest()
ROOM_TOKEN_TTL = _env_int('PHANTOM_ROOM_TOKEN_TTL', 3600)
ROOM_MAX_MEMBERS = _env_int('PHANTOM_ROOM_MEMBERS', 12)
ROOM_ACTIVE_SPEAKERS = _env_int('PHANTOM_ROOM_SPEAKERS', 4)
ROOM_FRAME_MAX = _env_int('PHANTOM_ROOM_FRAME', 16384)
ROOM_IDLE_MS = _env_int('PHANTOM_ROOM_IDLE_MS', 600000)
ROOM_TEST_LOSS = float(_env_str('PHANTOM_ROOM_TEST_LOSS', '0'))
ROOM_LOG_RETENTION_DAYS = _env_int('PHANTOM_ROOM_LOG_DAYS', 30)
ROOM_ENDED_RETENTION_DAYS = _env_int('PHANTOM_ROOM_ENDED_DAYS', 7)
IMPRESSION_RETENTION_DAYS = _env_int('PHANTOM_IMPRESSION_DAYS', 7)
WATCH_DETAIL_RETENTION_DAYS = _env_int('PHANTOM_WATCH_DETAIL_DAYS', 14)
SEARCH_SNAPSHOT_TTL_MS = _env_int('PHANTOM_SNAPSHOT_TTL_MS', 3600000)
