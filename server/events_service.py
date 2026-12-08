import asyncio
import collections
import json
import signal
import time

from server.config import (EVENTS_BUFFER_SIZE, EVENTS_BUFFER_TTL, EVENTS_HTTP_ADDR, EVENTS_KEEPALIVE,
                           EVENTS_MAX_PER_DEVICE, EVENTS_PUBLISH_ADDR)
from server.events import replay_items

MAX_HEADER_BYTES = 16384
WRITE_BUFFER_LIMIT = 1024 * 1024
CONNECT_RATE_WINDOW = 60
CONNECT_RATE_MAX = 30


class Channel:
    __slots__ = ('buffer', 'subs', 'seq', 'delivered', 'touched', 'connects')

    def __init__(self):
        self.buffer = collections.deque(maxlen=EVENTS_BUFFER_SIZE)
        self.subs = []
        self.seq = 0
        self.delivered = 0
        self.touched = time.time()
        self.connects = collections.deque()


class Sub:
    __slots__ = ('queue', 'closed')

    def __init__(self):
        self.queue = asyncio.Queue(maxsize=512)
        self.closed = False


class Hub:
    def __init__(self):
        self.channels = {}
        self.published = 0
        self.dropped = 0
        self.connections = 0
        self.rejected = 0

    def channel(self, key):
        ch = self.channels.get(key)
        if ch is None:
            ch = self.channels[key] = Channel()
        return ch

    def publish(self, key, event_type, payload):
        now = time.time()
        ch = self.channel(key)
        ch.seq += 1
        item = (ch.seq, now, event_type, payload)
        ch.buffer.append(item)
        ch.touched = now
        self.published += 1
        for sub in list(ch.subs):
            try:
                sub.queue.put_nowait(item)
            except asyncio.QueueFull:
                sub.closed = True
                self.dropped += 1

    def drop(self, user_id, device_id=None):
        keys = [k for k in self.channels if k[0] == user_id and (device_id is None or k[1] == device_id)]
        for k in keys:
            ch = self.channels.pop(k)
            for sub in ch.subs:
                sub.closed = True
                try:
                    sub.queue.put_nowait(None)
                except asyncio.QueueFull:
                    pass

    def prune(self):
        now = time.time()
        for k in [k for k, ch in self.channels.items() if not ch.subs and now - ch.touched > EVENTS_BUFFER_TTL]:
            del self.channels[k]


hub = Hub()


def parse_addr(addr):
    host, port = addr.rsplit(':', 1)
    return host, int(port)


async def handle_publisher(reader, writer):
    try:
        while True:
            line = await reader.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            op = msg.get('op')
            if op == 'pub':
                hub.publish((int(msg['u']), str(msg['d'])), str(msg['t']), msg.get('p'))
            elif op == 'drop':
                hub.drop(int(msg['u']), msg.get('d'))
    except (ConnectionError, asyncio.IncompleteReadError, KeyError, TypeError, ValueError):
        pass
    finally:
        writer.close()


def auth_sync(headers):
    from server.api.events import authenticate_stream
    user, device_id, err = authenticate_stream(headers)
    if err:
        return None, None, err
    return user['user_id'], device_id, None


def http_response(writer, code, reason, body, content_type='application/json'):
    data = body.encode('utf-8')
    writer.write(('HTTP/1.1 %d %s\r\nContent-Type: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n'
                  % (code, reason, content_type, len(data))).encode('ascii') + data)


async def handle_http(reader, writer):
    try:
        raw = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), timeout=10)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
        writer.close()
        return
    if len(raw) > MAX_HEADER_BYTES:
        writer.close()
        return
    lines = raw.decode('latin-1').split('\r\n')
    parts = lines[0].split(' ')
    if len(parts) < 2:
        writer.close()
        return
    method, path = parts[0], parts[1].split('?', 1)[0]
    headers = {}
    for l in lines[1:]:
        if ':' in l:
            k, v = l.split(':', 1)
            headers[k.strip().lower()] = v.strip()
    if path == '/healthz':
        body = json.dumps({'connections': hub.connections, 'devices': len(hub.channels), 'published': hub.published,
                           'dropped': hub.dropped, 'rejected': hub.rejected})
        http_response(writer, 200, 'OK', body)
        await writer.drain()
        writer.close()
        return
    if method != 'GET' or path != '/api/events':
        http_response(writer, 404, 'Нет такого', '{"success":false}')
        await writer.drain()
        writer.close()
        return

    class H(dict):
        def get(self, k, d=None):
            return dict.get(self, k.lower(), d)

    try:
        uid, device_id, err = await asyncio.to_thread(auth_sync, H(headers))
    except Exception:
        uid, device_id, err = None, None, (500, 'Сбой проверки')
    if err:
        http_response(writer, err[0], 'Error', json.dumps({'success': False, 'error': err[1]}))
        await writer.drain()
        writer.close()
        return
    key = (int(uid), str(device_id))
    ch = hub.channel(key)
    now = time.time()
    while ch.connects and now - ch.connects[0] > CONNECT_RATE_WINDOW:
        ch.connects.popleft()
    if len(ch.connects) >= CONNECT_RATE_MAX:
        hub.rejected += 1
        http_response(writer, 429, 'Too Many Requests', '{"success":false,"error":"Слишком часто"}')
        await writer.drain()
        writer.close()
        return
    ch.connects.append(now)
    sub = Sub()
    ch.subs.append(sub)
    while len(ch.subs) > EVENTS_MAX_PER_DEVICE:
        old = ch.subs.pop(0)
        old.closed = True
        try:
            old.queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
    for item in replay_items(ch.buffer, ch.delivered, now):
        try:
            sub.queue.put_nowait(item)
        except asyncio.QueueFull:
            break
    hub.connections += 1
    try:
        writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\n'
                     b'X-Accel-Buffering: no\r\nConnection: close\r\n\r\n: ok\n\n')
        await writer.drain()
        while not sub.closed:
            try:
                item = await asyncio.wait_for(sub.queue.get(), timeout=EVENTS_KEEPALIVE)
            except asyncio.TimeoutError:
                writer.write(b': keepalive\n\n')
                await writer.drain()
                continue
            if item is None:
                break
            chunks = [item]
            while not sub.queue.empty() and len(chunks) < 64:
                nxt = sub.queue.get_nowait()
                if nxt is None:
                    sub.closed = True
                    break
                chunks.append(nxt)
            data = ''.join('event: %s\ndata: %s\n\n' % (t, json.dumps(p, ensure_ascii=False)) for _, _, t, p in chunks)
            writer.write(data.encode('utf-8'))
            if writer.transport.get_write_buffer_size() > WRITE_BUFFER_LIMIT:
                break
            await writer.drain()
            last = chunks[-1][0]
            if last > ch.delivered:
                ch.delivered = last
    except (ConnectionError, asyncio.CancelledError, OSError):
        pass
    finally:
        hub.connections -= 1
        if sub in ch.subs:
            ch.subs.remove(sub)
        ch.touched = time.time()
        try:
            writer.close()
        except Exception:
            pass


async def pruner():
    while True:
        await asyncio.sleep(30)
        hub.prune()


async def main():
    ph, pp = parse_addr(EVENTS_PUBLISH_ADDR)
    hh, hp = parse_addr(EVENTS_HTTP_ADDR)
    pub = await asyncio.start_server(handle_publisher, ph, pp)
    http = await asyncio.start_server(handle_http, hh, hp, limit=MAX_HEADER_BYTES)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (getattr(signal, 'SIGTERM', None), getattr(signal, 'SIGINT', None)):
        if s is not None:
            try:
                loop.add_signal_handler(s, stop.set)
            except (NotImplementedError, RuntimeError):
                pass
    task = asyncio.create_task(pruner())
    async with pub, http:
        await stop.wait()
    task.cancel()


if __name__ == '__main__':
    asyncio.run(main())
