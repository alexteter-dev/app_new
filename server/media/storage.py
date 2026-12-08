import os
import re
import secrets
import time

from server.config import FILESTORE_DIR, TRASH_DIR

_LEGACY = re.compile(r'^[0-9a-f]{32}$')
_SHARDED = re.compile(r'^[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{32}$')


def new_storage_name():
    h = secrets.token_hex(16)
    return '%s/%s/%s' % (h[:2], h[2:4], h)


def valid_storage_name(storage_path):
    sp = str(storage_path or '')
    return bool(_LEGACY.match(sp) or _SHARDED.match(sp))


def _storage_full_path(storage_path):
    sp = str(storage_path or '')
    if not valid_storage_name(sp):
        return None
    full = os.path.abspath(os.path.join(FILESTORE_DIR, *sp.split('/')))
    if not full.startswith(FILESTORE_DIR + os.sep):
        return None
    return full


def trash_full_path(storage_path):
    sp = str(storage_path or '')
    if not valid_storage_name(sp):
        return None
    return os.path.join(TRASH_DIR, sp.replace('/', '_'))


def create_empty(storage_path):
    full = _storage_full_path(storage_path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    open(full, 'wb').close()
    return full


def write_atomic(storage_path, data):
    full = _storage_full_path(storage_path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    tmp = full + '.part'
    with open(tmp, 'wb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, full)
    return full


def read_bytes(storage_path):
    full = _storage_full_path(storage_path)
    if not full:
        return None
    try:
        with open(full, 'rb') as f:
            return f.read()
    except OSError:
        return None


def file_size(storage_path):
    full = _storage_full_path(storage_path)
    try:
        return os.path.getsize(full) if full else None
    except OSError:
        return None


def remove(storage_path):
    full = _storage_full_path(storage_path)
    if not full:
        return False
    try:
        os.remove(full)
        return True
    except OSError:
        return False


def move_to_trash(storage_path):
    full = _storage_full_path(storage_path)
    dst = trash_full_path(storage_path)
    if not full or not dst:
        return False
    try:
        os.replace(full, dst)
        return True
    except OSError:
        return False


def restore_from_trash(storage_path):
    full = _storage_full_path(storage_path)
    src = trash_full_path(storage_path)
    if not full or not src:
        return False
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        os.replace(src, full)
        return True
    except OSError:
        return False


def remove_trash(storage_path):
    dst = trash_full_path(storage_path)
    try:
        if dst:
            os.remove(dst)
        return True
    except OSError:
        return False


def iter_disk_files():
    for root, dirs, files in os.walk(FILESTORE_DIR):
        if os.path.abspath(root) == os.path.abspath(TRASH_DIR):
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, FILESTORE_DIR).replace(os.sep, '/')
            yield rel, full


def orphan_disk_files(known, min_age_seconds):
    now = time.time()
    out = []
    for rel, full in iter_disk_files():
        base = rel[:-5] if rel.endswith('.part') else rel
        if base in known:
            continue
        try:
            if now - os.path.getmtime(full) > min_age_seconds:
                out.append(full)
        except OSError:
            pass
    return out
