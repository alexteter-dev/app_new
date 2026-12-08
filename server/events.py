import collections
import json
import os
import queue
import socket
import threading
import time

from server.config import (EVENTS_BUFFER_SIZE, EVENTS_BUFFER_TTL, EVENTS_MAX_PER_DEVICE, EVENTS_MODE,
                           EVENTS_PUBLISH_ADDR)
from server.db import db

MESSAGE_EVENT_FIELDS = ('id', 'message_group_id', 'sender_user_id', 'sender_login', 'sender_device_id',
                        'receiver_user_id', 'receiver_login', 'target_device_id', 'file_id', 'timestamp',
                        'client_timestamp')


def message_event_payload(row):
    return {k: row.get(k) for k in MESSAGE_EVENT_FIELDS if k in row}


REPLAY_RECENT_SECONDS = 30


def replay_items(buffer, delivered, now):
    picked = [it for it in buffer
              if now - it[1] <= EVENTS_BUFFER_TTL and (it[0] > delivered or now - it[1] <= REPLAY_RECENT_SECONDS)]
    out = []
    seen = set()
    for it in reversed(picked):
        if it[2] == 'new_message' and isinstance(it[3], dict):
            k = ('new_message', it[3].get('sender_login'), it[3].get('receiver_login'))
            if k in seen:
                continue
            seen.add(k)
        out.append(it)
    out.reverse()
    return out


def _device_key(user_id, device_id):
    return (int(user_id), str(device_id))


class DeviceChannel:
    __slots__ = ('buffer', 'subscribers', 'seq', 'delivered', 'touched')

    def __init__(self):
        self.buffer = collections.deque(maxlen=EVENTS_BUFFER_SIZE)
        self.subscribers = []
        self.seq = 0
        self.delivered = 0
        self.touched = time.time()


class LocalHub:
    def __init__(self):
        self.lock = threading.Condition()
        self.channels = {}
        self.published = 0
        self._last_prune = time.time()

    def publish(self, user_id, device_id, event_type, data):
        key = _device_key(user_id, device_id)
        now = time.time()
        with self.lock:
            ch = self.channels.get(key)
            if ch is None:
                ch = self.channels[key] = DeviceChannel()
            ch.seq += 1
            ch.buffer.append((ch.seq, now, event_type, data))
            ch.touched = now
            self.published += 1
            if now - self._last_prune > 30:
                self._prune(now)
            self.lock.notify_all()

    def _prune(self, now):
        self._last_prune = now
        stale = [k for k, ch in self.channels.items()
                 if not ch.subscribers and now - ch.touched > EVENTS_BUFFER_TTL]
        for k in stale:
            del self.channels[k]

    def drop(self, user_id, device_id=None):
        with self.lock:
            if device_id is None:
                for k in [k for k in self.channels if k[0] == int(user_id)]:
                    self.channels[k].subscribers = []
                    del self.channels[k]
            else:
                ch = self.channels.pop(_device_key(user_id, device_id), None)
                if ch:
                    ch.subscribers = []
            self.lock.notify_all()

    def subscribe(self, user_id, device_id):
        key = _device_key(user_id, device_id)
        token = object()
        with self.lock:
            ch = self.channels.get(key)
            if ch is None:
                ch = self.channels[key] = DeviceChannel()
            ch.subscribers.append(token)
            while len(ch.subscribers) > EVENTS_MAX_PER_DEVICE:
                ch.subscribers.pop(0)
            ch.touched = time.time()
        return key, token

    def unsubscribe(self, key, token):
        with self.lock:
            ch = self.channels.get(key)
            if ch and token in ch.subscribers:
                ch.subscribers.remove(token)
                ch.touched = time.time()

    def next_events(self, key, token, cursor, timeout):
        deadline = time.time() + timeout
        with self.lock:
            while True:
                ch = self.channels.get(key)
                if ch is None or token not in ch.subscribers:
                    return None, cursor
                now = time.time()
                if cursor is None:
                    replay = replay_items(ch.buffer, ch.delivered, now)
                    cursor = ch.seq
                    if replay:
                        return [(s, t, d) for (s, ts, t, d) in replay], cursor
                    continue
                fresh = [(s, t, d) for (s, ts, t, d) in ch.buffer if s > cursor and now - ts <= EVENTS_BUFFER_TTL]
                if fresh:
                    cursor = fresh[-1][0]
                    return fresh, cursor
                left = deadline - now
                if left <= 0:
                    return [], cursor
                self.lock.wait(left)

    def mark_delivered(self, key, seq):
        with self.lock:
            ch = self.channels.get(key)
            if ch and seq > ch.delivered:
                ch.delivered = seq

    def stats(self):
        with self.lock:
            return {'devices': len(self.channels),
                    'connections': sum(len(c.subscribers) for c in self.channels.values()),
                    'published': self.published}


class RemotePublisher:
    def __init__(self, addr):
        host, port = addr.rsplit(':', 1)
        self.addr = (host, int(port))
        self.q = queue.Queue(maxsize=20000)
        self.dropped = 0
        self.sent = 0
        threading.Thread(target=self._run, name='events-publisher', daemon=True).start()

    def send(self, obj):
        try:
            self.q.put_nowait((json.dumps(obj, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8'))
        except queue.Full:
            self.dropped += 1

    def _run(self):
        sock = None
        backoff = 0.5
        pending = None
        while True:
            if pending is None:
                pending = self.q.get()
            if sock is None:
                try:
                    sock = socket.create_connection(self.addr, timeout=3)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    backoff = 0.5
                except OSError:
                    time.sleep(backoff)
                    backoff = min(5.0, backoff * 2)
                    if self.q.qsize() > 10000:
                        pending = None
                        self.dropped += 1
                    continue
            try:
                batch = [pending]
                while len(batch) < 256:
                    try:
                        batch.append(self.q.get_nowait())
                    except queue.Empty:
                        break
                sock.sendall(b''.join(batch))
                self.sent += len(batch)
                pending = None
            except OSError:
                try:
                    sock.close()
                except OSError:
                    pass
                sock = None


hub = LocalHub()
_remote = RemotePublisher(EVENTS_PUBLISH_ADDR) if EVENTS_MODE == 'external' else None


ACCESS_LOG = os.environ.get('PHANTOM_ACCESS_LOG') or ''


def _event_log(user_id, device_id, event_type):
    try:
        with open(ACCESS_LOG, 'a', encoding='utf-8') as f:
            f.write(json.dumps({'t': int(time.time() * 1000), 'ev': event_type, 'u': str(user_id),
                                'd': str(device_id)[:8]}, ensure_ascii=False) + chr(10))
    except OSError:
        pass


def add_event_to_device(user_id, device_id, event_type, data):
    if ACCESS_LOG:
        _event_log(user_id, device_id, event_type)
    if _remote is not None:
        _remote.send({'op': 'pub', 'u': int(user_id), 'd': str(device_id), 't': event_type, 'p': data})
    else:
        hub.publish(user_id, device_id, event_type, data)


def add_event_to_user_devices(user_id, event_type, data):
    for d in db.list_devices_for_user(user_id):
        add_event_to_device(user_id, d['device_id'], event_type, data)


def publish_to_users(user_ids, event_type, data):
    sent = 0
    for uid in {int(u) for u in (user_ids or ()) if u}:
        add_event_to_user_devices(uid, event_type, data)
        sent += 1
    return sent


def push_presence_to_watchers(user_id, login, status, last_seen_ms):
    payload = {'user_id': user_id, 'status': status, 'last_seen_ms': last_seen_ms}
    for wuid in db.get_watchers_of(login):
        add_event_to_user_devices(wuid, 'presence', payload)


def remove_event_queue_for_device(user_id, device_id):
    if _remote is not None:
        _remote.send({'op': 'drop', 'u': int(user_id), 'd': str(device_id)})
    else:
        hub.drop(user_id, device_id)


def remove_event_queues_for_user(user_id):
    if _remote is not None:
        _remote.send({'op': 'drop', 'u': int(user_id)})
    else:
        hub.drop(user_id)


def presence_sweep():
    cutoff = int(time.time() * 1000) - 45000
    n = 0
    for row in db.sweep_stale_presence(cutoff):
        push_presence_to_watchers(row['user_id'], row['login'], 'offline', row['last_seen_ms'])
        n += 1
    return n


def publisher_stats():
    if _remote is not None:
        return {'mode': 'external', 'sent': _remote.sent, 'dropped': _remote.dropped, 'queued': _remote.q.qsize()}
    s = hub.stats()
    s['mode'] = 'inproc'
    return s
