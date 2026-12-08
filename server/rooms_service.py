import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import struct
import time
from urllib.parse import unquote

from server.config import (ROOM_ACTIVE_SPEAKERS, ROOM_FRAME_MAX, ROOM_MAX_MEMBERS, ROOM_TEST_LOSS,
                           ROOM_TOKEN_TTL, ROOM_URL_KEY, ROOMS_BIND)

log = logging.getLogger('phantom.rooms')

WS_MAGIC = b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
MAX_HEADER_BYTES = 8192
PING_SECONDS = 20
IDLE_SECONDS = 70

STATS = {'connections': 0, 'rooms': 0, 'frames': 0, 'bytes': 0, 'dropped': 0, 'rejected': 0}


def now_ms():
    return int(time.time() * 1000)


def check_token(token):
    parts = str(token or '').split('|')
    if len(parts) != 5:
        return None
    room_id, user_id, login, exp, sig = parts
    body = '%s|%s|%s|%s' % (room_id, user_id, login, exp)
    want = hmac.new(ROOM_URL_KEY, body.encode('utf-8'), hashlib.sha256).hexdigest()[:40]
    if not hmac.compare_digest(want, sig):
        return None
    try:
        if int(exp) < int(time.time()):
            return None
        return {'room': int(room_id), 'user': int(user_id), 'login': login}
    except (TypeError, ValueError):
        return None


class Peer:
    def __init__(self, writer, room, user, login):
        self.writer = writer
        self.room = room
        self.user = user
        self.login = login
        self.queue = asyncio.Queue(maxsize=48)
        self.alive = True
        self.last_ms = now_ms()
        self.level = 0
        self.speaking_ms = 0


class Relay:
    def __init__(self):
        self.rooms = {}

    def add(self, peer):
        room = self.rooms.setdefault(peer.room, {})
        old = room.get(peer.user)
        if old:
            old.alive = False
            try:
                old.queue.put_nowait(None)
            except asyncio.QueueFull:
                pass
        room[peer.user] = peer
        STATS['rooms'] = len(self.rooms)
        return len(room)

    def drop(self, peer):
        room = self.rooms.get(peer.room)
        if not room:
            return 0
        if room.get(peer.user) is peer:
            room.pop(peer.user, None)
        if not room:
            self.rooms.pop(peer.room, None)
        STATS['rooms'] = len(self.rooms)
        return len(room)

    def members(self, room_id):
        return list((self.rooms.get(room_id) or {}).values())

    def active(self, room_id):
        peers = self.members(room_id)
        peers.sort(key=lambda p: -p.speaking_ms)
        return {p.user for p in peers[:ROOM_ACTIVE_SPEAKERS]}

    def spread(self, peer, payload):
        room = self.rooms.get(peer.room) or {}
        allow = self.active(peer.room)
        if peer.user not in allow:
            STATS['dropped'] += 1
            return 0
        sent = 0
        for other in room.values():
            if other is peer or not other.alive:
                continue
            if ROOM_TEST_LOSS and (os.urandom(1)[0] / 255.0) < ROOM_TEST_LOSS:
                STATS['dropped'] += 1
                continue
            try:
                other.queue.put_nowait(payload)
                sent += 1
            except asyncio.QueueFull:
                STATS['dropped'] += 1
        return sent


relay = Relay()


def ws_frame(data, opcode=0x2):
    head = bytearray([0x80 | opcode])
    size = len(data)
    if size < 126:
        head.append(size)
    elif size < 65536:
        head.append(126)
        head += struct.pack('>H', size)
    else:
        head.append(127)
        head += struct.pack('>Q', size)
    return bytes(head) + data


async def ws_read(reader):
    head = await reader.readexactly(2)
    final = head[0] & 0x80
    opcode = head[0] & 0x0F
    masked = head[1] & 0x80
    size = head[1] & 0x7F
    if size == 126:
        size = struct.unpack('>H', await reader.readexactly(2))[0]
    elif size == 127:
        size = struct.unpack('>Q', await reader.readexactly(8))[0]
    if size > ROOM_FRAME_MAX:
        raise ValueError('кадр большой')
    mask = await reader.readexactly(4) if masked else None
    body = await reader.readexactly(size) if size else b''
    if mask:
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(body))
    return opcode, body, bool(final)


def http_head(code, reason, body, extra=''):
    data = body.encode('utf-8')
    return (('HTTP/1.1 %d %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n%s'
             'Connection: close\r\n\r\n' % (code, reason, len(data), extra)).encode('ascii') + data)


async def pump(peer):
    try:
        while peer.alive:
            try:
                item = await asyncio.wait_for(peer.queue.get(), timeout=PING_SECONDS)
            except asyncio.TimeoutError:
                peer.writer.write(ws_frame(b'', 0x9))
                await peer.writer.drain()
                continue
            if item is None:
                break
            peer.writer.write(ws_frame(item, 0x1 if item[:1] == b'{' else 0x2))
            await peer.writer.drain()
    except (ConnectionError, asyncio.CancelledError, OSError):
        pass
    finally:
        peer.alive = False


async def serve_ws(reader, writer, claim, key):
    accept = base64.b64encode(hashlib.sha1(key.encode('ascii') + WS_MAGIC).digest()).decode('ascii')
    writer.write(('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                  'Sec-WebSocket-Accept: %s\r\n\r\n' % accept).encode('ascii'))
    await writer.drain()
    peer = Peer(writer, claim['room'], claim['user'], claim['login'])
    count = relay.add(peer)
    STATS['connections'] += 1
    task = asyncio.ensure_future(pump(peer))
    hello = json.dumps({'t': 'hello', 'room': peer.room, 'user': peer.user, 'members': count})
    peer.queue.put_nowait(hello.encode('utf-8'))
    try:
        while peer.alive:
            try:
                opcode, body, _final = await asyncio.wait_for(ws_read(reader), timeout=IDLE_SECONDS)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError,
                    ConnectionError, OSError):
                break
            peer.last_ms = now_ms()
            if opcode == 0x8:
                break
            if opcode == 0x9:
                writer.write(ws_frame(body, 0xA))
                await writer.drain()
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1:
                try:
                    msg = json.loads(body.decode('utf-8'))
                except Exception:
                    continue
                if msg.get('t') == 'level':
                    peer.level = int(msg.get('v') or 0)
                    if peer.level > 0:
                        peer.speaking_ms = now_ms()
                continue
            if not body or len(body) < 5:
                continue
            peer.speaking_ms = now_ms()
            head = struct.pack('>I', peer.user & 0xFFFFFFFF)
            STATS['frames'] += 1
            STATS['bytes'] += len(body)
            relay.spread(peer, head + body)
    finally:
        peer.alive = False
        try:
            peer.queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        relay.drop(peer)
        task.cancel()
        try:
            writer.close()
        except Exception:
            pass


async def handle(reader, writer):
    try:
        raw = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), timeout=10)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError,
            ConnectionError, OSError):
        writer.close()
        return
    if len(raw) > MAX_HEADER_BYTES:
        writer.close()
        return
    lines = raw.decode('latin-1').split('\r\n')
    try:
        method, path, _ver = lines[0].split(' ')
    except ValueError:
        writer.close()
        return
    headers = {}
    for line in lines[1:]:
        if ': ' in line:
            name, value = line.split(': ', 1)
            headers[name.lower()] = value
    if path.startswith('/healthz'):
        writer.write(http_head(200, 'OK', json.dumps(STATS)))
        await writer.drain()
        writer.close()
        return
    if headers.get('upgrade', '').lower() != 'websocket':
        writer.write(http_head(404, 'Error', '{"success":false}'))
        await writer.drain()
        writer.close()
        return
    token = ''
    if '?' in path:
        for part in path.split('?', 1)[1].split('&'):
            if part.startswith('t='):
                token = unquote(part[2:])
    claim = check_token(token)
    if not claim:
        STATS['rejected'] += 1
        writer.write(http_head(403, 'Error', '{"success":false,"error":"Нет доступа"}'))
        await writer.drain()
        writer.close()
        return
    if len(relay.members(claim['room'])) >= ROOM_MAX_MEMBERS:
        STATS['rejected'] += 1
        writer.write(http_head(429, 'Error', '{"success":false,"error":"Комната полна"}'))
        await writer.drain()
        writer.close()
        return
    await serve_ws(reader, writer, claim, headers.get('sec-websocket-key', ''))


async def main():
    host, port = ROOMS_BIND.rsplit(':', 1)
    server = await asyncio.start_server(handle, host, int(port), limit=ROOM_FRAME_MAX + 4096)
    log.warning('phantom.rooms слушает %s', ROOMS_BIND)
    async with server:
        await server.serve_forever()


if __name__ == '__main__':
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(name)s %(message)s')
    asyncio.run(main())
