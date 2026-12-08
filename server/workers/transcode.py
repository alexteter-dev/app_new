import os
import time

from server.config import MIN_FREE_DISK_BYTES, _free_disk_bytes, FILESTORE_DIR
from server.db import db
from server.workers import recs
from server.events import publish_to_users
from server.media import audio, packaging, storage
from server.workers import queue as jq

PREPARE_PRIORITY = 60
LADDER_PRIORITY = 140
TRANSCRIBE_PRIORITY = 220


def _source_path(row):
    if not row or not row.get('source_file_id'):
        return None
    meta = db.get_file_row(row['source_file_id'])
    if not meta or not meta.get('storage_path'):
        return None
    full = storage._storage_full_path(meta['storage_path'])
    if not full or not os.path.exists(full):
        return None
    return full


def _fail(video_id, message):
    db.video_update(video_id, {'state': 'failed', 'error': str(message)[:300], 'stage': 'error'})
    row = db.video_row(video_id)
    if row:
        publish_to_users([row['author_user_id']], 'video_failed',
                         {'video_id': video_id, 'error': str(message)[:200]})
    return {'video_id': video_id, 'failed': str(message)[:200]}


def index_video(row):
    if not row or row.get('media_kind', 'video') != 'video':
        return
    db.agg_ensure(row['id'], None, row.get('duration_ms') or 0)
    recs.assign_topics(row['id'], row, row['channel_id'])
    db.terms_set('video', row['id'], (
        (row.get('title'), 3.0),
        (row.get('description'), 1.0),
        (row.get('transcript') or '', 0.5),
    ))
    channel_level = db.channel_video_levels(row['channel_id'])
    base = (channel_level if channel_level is not None else 3.0) - 0.3
    db.agg_set(row['id'], {'level': max(1.0, min(5.0, base))})
    siblings = db.video_list('v.channel_id = ? AND v.id != ?', [row['channel_id'], row['id']], limit=1)
    if siblings:
        db.cowatch_inherit(row['id'], siblings[0], 0.5)


def _notify_ready(row):
    targets = [row['author_user_id']]
    targets.extend(db.channel_member_ids(row['channel_id'], skip_muted=True))
    publish_to_users(targets, 'video_ready', {'video_id': row['id'], 'channel_id': row['channel_id']})


def _store_variant(row, variant, src_path, duration_s, has_audio, threads):
    name = storage.new_storage_name()
    out = storage.create_empty(name)
    ok, err = packaging.encode_variant(src_path, out, variant, duration_s, has_audio, threads=threads)
    if not ok:
        storage.remove(name)
        return False, err
    return _register_variant(row, variant, name, out)


def _register_variant(row, variant, name, out):
    size = os.path.getsize(out)
    codecs, error = packaging.encoded_codecs(out)
    if not codecs:
        storage.remove(name)
        return False, error
    segments, init_len = packaging.fragment_index(out, row.get('duration_ms') or 0)
    if not segments:
        storage.remove(name)
        return False, 'Нет сегментов'
    file_id = db.video_register_file(name, 'v_%s.mp4' % variant['name'], 'video/mp4',
                                     row['author_login'], size)
    db.video_variant_put(row['id'], variant['name'], {
        'width': variant.get('width'), 'height': variant['height'], 'bitrate': variant['bitrate'],
        'codecs': codecs, 'file_id': file_id, 'bytes': size, 'init_len': init_len,
    }, segments)
    return True, None


def _encode_many(row, variants, src, duration_s, has_audio, beat=None):
    slots = []
    for variant in variants:
        name = storage.new_storage_name()
        slots.append((name, storage.create_empty(name), variant))
    ok, err = packaging.encode_multi(src, [(path, v) for _n, path, v in slots], duration_s, has_audio,
                                     threads=1, beat=beat)
    if not ok:
        for name, _p, _v in slots:
            storage.remove(name)
        return None, err
    done, broken, paths = [], [], {}
    for name, path, variant in slots:
        good, why = _register_variant(row, variant, name, path)
        if good:
            done.append(variant['name'])
            paths[variant['name']] = path
        else:
            storage.remove(name)
            broken.append({'name': variant['name'], 'error': str(why)[:200]})
    return {'done': done, 'broken': broken, 'paths': paths}, None


def _board_from(row, video_path, duration_s):
    board_name = storage.new_storage_name()
    board_path = storage.create_empty(board_name)
    board, _ = packaging.make_board(video_path, duration_s, board_path)
    if board and os.path.getsize(board_path) > 0:
        board_id = db.video_register_file(board_name, 'board.jpg', 'image/jpeg', row['author_login'],
                                          os.path.getsize(board_path))
        db.video_update(row['id'], {'board_file_id': board_id, 'board_cols': board['cols'],
                                    'board_rows': board['rows'], 'board_step_ms': board['step_ms']})
        return True
    storage.remove(board_name)
    return False


def _passthrough(row):
    meta = db.get_file_row(row['source_file_id']) if row.get('source_file_id') else None
    if not meta:
        return _fail(row['id'], 'Нет исходника')
    db.video_register_existing(row['id'], 'source', meta['id'], meta.get('file_size') or 0,
                               row.get('height') or 0, row.get('width') or 0)
    db.video_update(row['id'], {'state': 'ready', 'stage': 'original', 'progress': 1.0,
                                'ladder_done': 1, 'error': None,
                                'published_ms': int(time.time() * 1000)})
    fresh = db.video_row(row['id'])
    if fresh:
        index_video(fresh)
        _notify_ready(fresh)
    return {'video_id': row['id'], 'passthrough': True}


def prepare(ctx):
    video_id = int(ctx.payload.get('video_id') or 0)
    row = db.video_row(video_id)
    if not row:
        return {'skipped': 'нет ролика'}
    if row['state'] not in ('queued', 'processing', 'failed'):
        return {'skipped': row['state']}
    src = _source_path(row)
    if not src:
        return _fail(video_id, 'Нет исходника')
    free = _free_disk_bytes(FILESTORE_DIR)
    if free is not None and free < MIN_FREE_DISK_BYTES:
        raise RuntimeError('Мало места')
    db.video_update(video_id, {'state': 'processing', 'stage': 'probe', 'progress': 0.05, 'error': None})
    ctx.progress(0.05, 'probe')
    if row.get('media_kind') == 'audio':
        return prepare_audio(ctx, row, src)
    if not packaging.available():
        return _passthrough(row)
    info, err = packaging.probe(src)
    if not info:
        return _fail(video_id, err or 'Файл не читается')
    fields = {'duration_ms': info['duration_ms'] or (row.get('duration_ms') or 0),
              'width': info['width'], 'height': info['height']}
    db.video_update(video_id, fields)
    row.update(fields)
    duration_s = max(0.2, (row['duration_ms'] or 0) / 1000.0)
    ladder = packaging.pick_ladder(info['height'], info['width'])
    db.video_update(video_id, {'stage': 'cover', 'progress': 0.12})
    ctx.progress(0.12, 'cover')
    if not row.get('cover_file_id'):
        cover_name = storage.new_storage_name()
        cover_path = storage.create_empty(cover_name)
        ok, _ = packaging.make_cover(src, duration_s * 0.1, cover_path)
        if ok and os.path.getsize(cover_path) > 0:
            cover_id = db.video_register_file(cover_name, 'cover.jpg', 'image/jpeg', row['author_login'],
                                              os.path.getsize(cover_path))
            db.video_update(video_id, {'cover_file_id': cover_id})
        else:
            storage.remove(cover_name)
    db.video_update(video_id, {'stage': 'quality', 'progress': 0.2})
    ctx.progress(0.2, 'quality')
    first = ladder[0]
    beat = lambda spent: ctx.progress(0.2, 'quality')
    got, err = _encode_many(row, [first], src, duration_s, info['has_audio'], beat=beat)
    if got and got['done']:
        if not _board_from(row, got['paths'][first['name']], duration_s):
            _board_from(row, src, duration_s)
    else:
        _board_from(row, src, duration_s)
        ok, err = _store_variant(row, first, src, duration_s, info['has_audio'], threads=1)
        if not ok:
            return _fail(video_id, err or 'Обработка не удалась')
    db.video_update(video_id, {'state': 'ready', 'stage': 'quality', 'progress': 0.35,
                               'published_ms': int(time.time() * 1000)})
    fresh = db.video_row(video_id)
    if fresh:
        index_video(fresh)
        _notify_ready(fresh)
    rest = [v['name'] for v in ladder[1:]]
    if rest:
        jq.enqueue('video.ladder', {'video_id': video_id, 'queue': rest}, priority=LADDER_PRIORITY,
                   owner_user_id=row['author_user_id'], dedupe_key='video.ladder.%d' % video_id)
    else:
        db.video_update(video_id, {'ladder_done': 1, 'progress': 1.0})
        _drop_source(video_id)
    jq.enqueue('video.transcribe', {'video_id': video_id}, priority=TRANSCRIBE_PRIORITY,
               owner_user_id=row['author_user_id'], dedupe_key='video.transcribe.%d' % video_id)
    return {'video_id': video_id, 'variants': 1, 'queued': len(rest)}


def prepare_audio(ctx, row, src):
    video_id = row['id']
    info, error = audio.probe_audio(src)
    if not info:
        return _fail(video_id, error or 'Аудиофайл не читается')
    metadata = db.music_metadata(video_id)
    if metadata is None:
        metadata = {'artist': info['artist'], 'album': info['album']}
    metadata = dict(metadata, title=row.get('title') or info['title'])
    generated, variants, cover = [], [], None
    try:
        for index, quality in enumerate(audio.AUDIO_PROFILES):
            name = storage.new_storage_name()
            out = storage.create_empty(name)
            generated.append(name)
            result, error = audio.encode_audio(src, out, quality, metadata=metadata,
                                               beat=lambda spent: ctx.progress(0.1 + index * 0.35, quality))
            if not result:
                return _fail(video_id, error or 'Не удалось обработать аудио')
            variants.append(dict(result, name=quality, storage_path=name))
        if not row.get('cover_file_id') and info.get('cover_stream') is not None:
            name = storage.new_storage_name()
            out = storage.create_empty(name)
            generated.append(name)
            result, _error = audio.extract_cover(src, out)
            if result:
                cover = dict(result, storage_path=name)
            else:
                storage.remove(name)
                generated.remove(name)
        metadata['duration_ms'] = variants[0]['duration_ms']
        unused = db.music_publish(video_id, variants, metadata, cover)
        if unused is None:
            return {'skipped': 'запись уже закрыта'}
        generated.clear()
        for name in unused:
            storage.remove(name)
        _drop_source(video_id)
        fresh = db.video_row(video_id)
        if fresh:
            _notify_ready(fresh)
        return {'video_id': video_id, 'media_kind': 'audio', 'variants': len(variants)}
    finally:
        for name in generated:
            storage.remove(name)


def _drop_source(video_id):
    row = db.video_row(video_id)
    if not row or not row.get('source_file_id'):
        return
    variants = db.video_variants(video_id)
    if any(v['name'] == 'source' for v in variants):
        return
    db.video_drop_source(video_id)


def ladder(ctx):
    video_id = int(ctx.payload.get('video_id') or 0)
    names = list(ctx.payload.get('queue') or ())
    row = db.video_row(video_id)
    if not row or not names:
        return {'skipped': 'нечего делать'}
    src = _source_path(row)
    if not src:
        db.video_update(video_id, {'ladder_done': 1, 'progress': 1.0})
        return {'skipped': 'нет исходника'}
    info, err = packaging.probe(src)
    if not info:
        return _fail(video_id, err or 'Файл не читается')
    duration_s = max(0.2, (row['duration_ms'] or 0) / 1000.0)
    by_name = {v['name']: v for v in packaging.pick_ladder(info['height'], info['width'])}
    broken = list(ctx.payload.get('broken') or ())
    total = len(names) + len(broken)
    done = 0
    started = time.time()
    wanted = [by_name[n] for n in names if n in by_name]
    if len(wanted) > 1:
        beat = lambda spent: ctx.progress(0.5, 'ladder')
        got, _err = _encode_many(row, wanted, src, duration_s, info['has_audio'], beat=beat)
        if got:
            done = len(got['done'])
            broken.extend(got['broken'])
            names = []
            if got['broken']:
                db.video_update(video_id, {'error': 'Качество %s не собралось' % got['broken'][0]['name']})
    while names and time.time() - started < 240:
        name = names.pop(0)
        variant = by_name.get(name)
        if not variant:
            continue
        ok, err = _store_variant(row, variant, src, duration_s, info['has_audio'], threads=1)
        if not ok:
            broken.append({'name': name, 'error': str(err)[:200]})
            db.video_update(video_id, {'error': 'Качество %s не собралось' % name})
            continue
        done += 1
        share = 0.35 + 0.65 * (done / float(max(1, total)))
        db.video_update(video_id, {'progress': round(min(0.99, share), 3), 'stage': name})
        ctx.progress(share, name)
    if names:
        jq.enqueue('video.ladder', {'video_id': video_id, 'queue': names, 'broken': broken},
                   priority=LADDER_PRIORITY, delay=2, owner_user_id=row['author_user_id'],
                   dedupe_key='video.ladder.%d.%s' % (video_id, names[0]))
    else:
        db.video_update(video_id, {'ladder_done': 1, 'progress': 1.0, 'stage': 'ready'})
        _drop_source(video_id)
    return {'video_id': video_id, 'encoded': done, 'left': len(names), 'broken': broken}


def transcribe(ctx):
    video_id = int(ctx.payload.get('video_id') or 0)
    row = db.video_row(video_id)
    if not row:
        return {'skipped': 'нет ролика'}
    db.video_update(video_id, {'transcript_state': 'off'})
    return {'video_id': video_id, 'transcript': 'off'}


def publish_due(ctx):
    due = db.channel_due_posts()
    sent = 0
    for item in due:
        db.channel_publish_now(item['id'])
        post = db.channel_post_row(item['id'])
        if not post:
            continue
        targets = db.channel_member_ids(item['channel_id'], skip_muted=True)
        if targets and not post.get('silent'):
            publish_to_users(targets, 'channel_post',
                             {'channel_id': item['channel_id'], 'post_id': item['id']})
        sent += 1
    return {'published': sent}


def stuck_videos(ctx):
    cutoff = int((time.time() - 3600) * 1000)
    rows = db.videos_stuck(cutoff)
    requeued = 0
    for row in rows:
        jq.enqueue('video.prepare', {'video_id': row['id']}, priority=PREPARE_PRIORITY,
                   dedupe_key='video.prepare.%d' % row['id'])
        requeued += 1
    return {'requeued': requeued}
