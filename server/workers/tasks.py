import os
import time

from server import metrics
from server.config import (DB_PATH, FILESTORE_DIR, JOB_RETENTION_DAYS, MESSAGE_QUEUE_RETENTION_DAYS,
                           METRICS_RETENTION_DAYS, STORY_MEDIA_RETENTION_DAYS, TRASH_RETENTION_DAYS,
                           UNSENT_FILE_RETENTION_DAYS, _free_disk_bytes)
from server.config import (IMPRESSION_RETENTION_DAYS, ROOM_ENDED_RETENTION_DAYS,
                           ROOM_LOG_RETENTION_DAYS, SEARCH_SNAPSHOT_TTL_MS,
                           VIDEO_JOB_LIMIT, WATCH_DETAIL_RETENTION_DAYS)
from server.db import db
from server.events import presence_sweep, publisher_stats
from server.workers import queue as jq
from server.workers import recs
from server.workers import transcode


def maint_fast(ctx):
    db.cleanup_used_nonces()
    db.cleanup_expired_pairings()
    db.cleanup_expired_opaque_login_states()


def maint_slow(ctx):
    db.cleanup_expired_sessions()
    db.cleanup_old_signed_prekeys()
    removed = db.cleanup_abandoned_uploads()
    db.expire_stories()
    return {'abandoned_uploads': removed}


def presence(ctx):
    return {'offline': presence_sweep()}


def retention_hourly(ctx):
    out = {}
    out['messages'] = db.purge_old_messages(MESSAGE_QUEUE_RETENTION_DAYS)
    ctx.progress(0.3, 'messages')
    out['unsent_files'] = db.quarantine_unsent_files(UNSENT_FILE_RETENTION_DAYS)
    out['story_media'] = db.quarantine_story_media(STORY_MEDIA_RETENTION_DAYS)
    ctx.progress(0.6, 'files')
    out['trash_purged'] = db.purge_trash(TRASH_RETENTION_DAYS)
    out['group_autodelete'] = db.group_autodelete_sweep()
    out.update(db.purge_misc())
    out['jobs'] = jq.purge_finished(JOB_RETENTION_DAYS)
    out['metrics'] = metrics.purge(METRICS_RETENTION_DAYS)
    out['vacuum_pages'] = db.incremental_vacuum()
    return out


def retention_daily(ctx):
    return {'orphan_disk_files': db.scan_orphan_disk_files()}


def migrate_blobs(ctx):
    started = time.time()
    moved_total = 0
    left = None
    while time.time() - started < 50:
        moved, left = db.migrate_blob_batch()
        moved_total += moved
        ctx.progress(0.0 if left else 1.0, 'left=%d' % left)
        if not left or not moved:
            break
    if left:
        jq.enqueue('media.migrate_blobs', {}, priority=200, delay=1, dedupe_key='media.migrate_blobs.next')
    return {'moved': moved_total, 'left': left}


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def gauges(ctx):
    values = {
        'disk_free_bytes': _free_disk_bytes(FILESTORE_DIR),
        'db_bytes': _size(DB_PATH),
        'db_wal_bytes': _size(DB_PATH + '-wal'),
    }
    totals = db.storage_totals()
    values.update({'files': totals['files'], 'file_bytes': totals['file_bytes'], 'trash_bytes': totals['trash_bytes'],
                   'dbblob_files': totals['dbblob_files'], 'messages': totals['messages']})
    js = jq.stats()
    values.update({'jobs_queued': js.get('queued', 0), 'jobs_running': js.get('running', 0),
                   'jobs_dead': js.get('dead', 0), 'jobs_oldest_queued_s': js.get('oldest_queued_age', 0)})
    ps = publisher_stats()
    for k in ('connections', 'devices', 'dropped', 'queued'):
        if k in ps:
            values['events_' + k] = ps[k]
    metrics.set_gauges(values)
    return values


def rooms_recs_retention(ctx=None):
    gone = db.rooms_and_recs_cleanup(ROOM_LOG_RETENTION_DAYS, ROOM_ENDED_RETENTION_DAYS,
                                     WATCH_DETAIL_RETENTION_DAYS, IMPRESSION_RETENTION_DAYS,
                                     SEARCH_SNAPSHOT_TTL_MS)
    return {'rows_removed': gone}


def rooms_sweep(ctx=None):
    from server.config import ROOM_IDLE_MS
    gone = 0
    for rid in db.rooms_stale(ROOM_IDLE_MS):
        db.room_set(rid, {'state': 'ended', 'ended_ms': int(time.time() * 1000)})
        gone += 1
    return {'rooms_closed': gone}


HANDLERS = {
    'maint.fast': maint_fast,
    'maint.slow': maint_slow,
    'presence.sweep': presence,
    'retention.hourly': retention_hourly,
    'retention.daily': retention_daily,
    'media.migrate_blobs': migrate_blobs,
    'metrics.gauges': gauges,
    'video.prepare': transcode.prepare,
    'video.ladder': transcode.ladder,
    'video.transcribe': transcode.transcribe,
    'channel.publish_due': transcode.publish_due,
    'video.stuck': transcode.stuck_videos,
    'recs.hot': recs.hot,
    'recs.hourly': recs.channel_profiles,
    'recs.topics': recs.topics_for_new,
    'recs.nightly': recs.nightly,
    'rooms.sweep': rooms_sweep,
    'retention.rooms': rooms_recs_retention,
}

SCHEDULE = {
    'presence.sweep': {'interval': 12, 'inline': True},
    'maint.fast': {'interval': 15, 'inline': True},
    'metrics.gauges': {'interval': 60, 'inline': True},
    'channel.publish_due': {'interval': 30, 'inline': True},
    'maint.slow': {'interval': 300, 'inline': False, 'priority': 50},
    'retention.hourly': {'interval': 3600, 'inline': False, 'priority': 150, 'first_delay': 120},
    'retention.daily': {'interval': 86400, 'inline': False, 'priority': 200, 'first_delay': 900},
    'video.stuck': {'interval': 1800, 'inline': False, 'priority': 180, 'first_delay': 300},
    'recs.hot': {'interval': 300, 'inline': False, 'priority': 120, 'first_delay': 60},
    'recs.topics': {'interval': 900, 'inline': False, 'priority': 130, 'first_delay': 45},
    'recs.hourly': {'interval': 3600, 'inline': False, 'priority': 140, 'first_delay': 180},
    'recs.nightly': {'interval': 86400, 'inline': False, 'priority': 210, 'first_delay': 1200},
    'rooms.sweep': {'interval': 120, 'inline': True},
    'retention.rooms': {'interval': 7200, 'inline': False, 'priority': 160,
                        'first_delay': 300},
}

LIMITS = {
    'media.migrate_blobs': 1,
    'retention.hourly': 1,
    'retention.daily': 1,
    'maint.slow': 1,
    'video.prepare': VIDEO_JOB_LIMIT,
    'video.ladder': VIDEO_JOB_LIMIT,
    'video.transcribe': 1,
    'channel.publish_due': 1,
    'video.stuck': 1,
    'recs.hot': 1,
    'recs.hourly': 1,
    'recs.topics': 1,
    'recs.nightly': 1,
    'rooms.sweep': 1,
    'retention.rooms': 1,
}
