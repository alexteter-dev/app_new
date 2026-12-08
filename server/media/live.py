import hashlib
import hmac
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from server.config import FILESTORE_DIR, SECRET_KEY


def directory(stream_id):
    stream_id = int(stream_id)
    if stream_id <= 0:
        raise ValueError('Нет эфира')
    return Path(FILESTORE_DIR) / 'live' / str(stream_id)


def token(stream_id, user_id, device_id):
    value = f'live-publish:{stream_id}:{user_id}:{device_id}'.encode('utf-8')
    return hmac.new(SECRET_KEY, value, hashlib.sha256).hexdigest()


def launch(stream_id):
    options = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL, 'close_fds': True}
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NO_WINDOW
    else:
        options['start_new_session'] = True
    subprocess.Popen([sys.executable, '-B', '-m', 'server.media.live_worker', str(int(stream_id))], **options)


def cleanup():
    from server.db import db
    root = Path(FILESTORE_DIR) / 'live'
    if not root.is_dir():
        return
    for path in root.iterdir():
        if not path.name.isascii() or not path.name.isdecimal() or not path.is_dir() or path.is_symlink():
            continue
        row = db.live_row(int(path.name))
        if row and row['state'] in ('starting', 'live') and row['heartbeat_ms'] > int(time.time() * 1000) - 45000:
            continue
        if time.time() - path.stat().st_mtime > 3600:
            shutil.rmtree(path)


MEDIA_NAME = re.compile(r'^(?:index\.m3u8|init\.mp4|seg[0-9]{1,10}\.m4s)$')
