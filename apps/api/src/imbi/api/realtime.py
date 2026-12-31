"""The ``/realtime`` WebSocket of imbi-api (ADR 0023).

One :class:`Hub` in each process holds one Valkey pub/sub connection for
all its sockets. A socket subscribes to topics. Each topic type has one
entry in :data:`TOPICS`, with the permission to read it and the shape of
its presence state.
"""

import asyncio
import collections
import contextlib
import dataclasses
import json
import logging
import time
import typing
import urllib.parse
import uuid
from collections import abc

import fastapi
import jwt
import pydantic
from fastapi import websockets

from imbi.api.auth import organizations, permissions
from imbi.common import graph, lifespan, realtime, valkey
from imbi.common import settings as common_settings
from imbi.common.auth import core
from imbi.common.auth import permissions as common_permissions

LOGGER = logging.getLogger(__name__)

PATH = '/realtime'

#: Close codes.
UNAUTHORIZED = 4401
TRY_AGAIN_LATER = 1013
POLICY_VIOLATION = 1008

PING_SECONDS = 25
PRESENCE_TTL = 30
PRESENCE_REFRESH = 10
#: A socket is checked again at least this often, because a
#: ``permissions`` event can be lost.
REAUTHORIZE_SECONDS = 60
#: Limits of one socket.
MAX_TOPICS = 50
MAX_MESSAGE = 4096
MAX_PRESENCE_PER_SECOND = 10
MAX_QUEUED = 256


class TypingState(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra='forbid')

    typing: bool


@dataclasses.dataclass(frozen=True)
class TopicType:
    permission: str
    #: The number of parts of the topic, its type included. The second
    #: part is the organization.
    parts: int
    state: type[pydantic.BaseModel]


TOPICS: dict[str, TopicType] = {
    'initiative': TopicType('initiative:read', 3, TypingState),
}


def initiative_topic(org_slug: str, key: str) -> str:
    return f'initiative:{org_slug}:{key}'


# A member is one socket. ``data`` holds what the others see of it, and
# ``states`` its state alone, to find a change. The script publishes the
# snapshot, so that snapshots arrive in the order of the changes.
_PRESENCE = """
local zset, data, states = KEYS[1], KEYS[2], KEYS[3]
local op, ttl = ARGV[1], tonumber(ARGV[2])
local channel, topic = ARGV[3], ARGV[4]
local now = tonumber(redis.call('TIME')[1])
local changed = op == 'sync'
local function remove(member)
  if redis.call('ZREM', zset, member) == 1 then changed = true end
  redis.call('HDEL', data, member)
  redis.call('HDEL', states, member)
end
for _, member in ipairs(redis.call('ZRANGEBYSCORE', zset, '-inf', now)) do
  remove(member)
end
if op == 'set' then
  local member, state, value = ARGV[5], ARGV[6], ARGV[7]
  if redis.call('HGET', states, member) ~= state then
    changed = true
    redis.call('HSET', states, member, state)
    redis.call('HSET', data, member, value)
  end
  redis.call('ZADD', zset, now + ttl, member)
elseif op == 'remove' then
  remove(ARGV[5])
elseif op == 'refresh' then
  for i = 5, #ARGV do
    redis.call('ZADD', zset, 'XX', now + ttl, ARGV[i])
  end
end
for _, key in ipairs(KEYS) do redis.call('EXPIRE', key, ttl * 2) end
if changed then
  local members = {}
  for _, member in ipairs(redis.call('ZRANGE', zset, 0, -1)) do
    members[#members + 1] = redis.call('HGET', data, member)
  end
  redis.call('PUBLISH', channel, '{"type":"presence","topic":'
    .. cjson.encode(topic) .. ',"members":['
    .. table.concat(members, ',') .. ']}')
end
"""


async def _presence(topic: str, op: str, *args: str) -> None:
    base = f'{realtime.CHANNEL_PREFIX}presence:{topic}'
    try:
        await typing.cast(
            'abc.Awaitable[object]',
            valkey.get_client().eval(  # pyright: ignore[reportUnknownMemberType]
                _PRESENCE,
                3,
                base,
                f'{base}:data',
                f'{base}:states',
                op,
                str(PRESENCE_TTL),
                realtime.channel(topic),
                topic,
                *args,
            ),
        )
    except Exception as exc:  # noqa: BLE001 -- presence is best effort
        LOGGER.warning('Presence %s on %s failed: %s', op, topic, exc)


class Socket:
    """One connected browser tab."""

    def __init__(self, websocket: websockets.WebSocket) -> None:
        self.websocket = websocket
        self.id = str(uuid.uuid4())
        self.auth: permissions.AuthContext
        self.topics: set[str] = set()
        #: The topics where this socket is a presence member.
        self.present: set[str] = set()
        #: A reauthorization waits to run.
        self.stale = False
        #: Subscribes and reauthorizations run one at a time.
        self.lock = asyncio.Lock()
        self.queue: asyncio.Queue[str | int] = asyncio.Queue(MAX_QUEUED)
        self.presence_times: collections.deque[float] = collections.deque(
            maxlen=MAX_PRESENCE_PER_SECOND
        )

    def send(self, message: str) -> None:
        try:
            self.queue.put_nowait(message)
        except asyncio.QueueFull:
            # The browser reads too slowly. It reads all data again
            # after it connects.
            self.close(TRY_AGAIN_LATER)

    def close(self, code: int) -> None:
        while not self.queue.empty():
            self.queue.get_nowait()
        self.queue.put_nowait(code)

    def reply(self, type_: str, topic: str, **extra: str) -> None:
        self.send(json.dumps({'type': type_, 'topic': topic, **extra}))


class Hub:
    """The sockets of this process, and its one pub/sub connection."""

    def __init__(self) -> None:
        self.sockets: set[Socket] = set()
        self.topics: dict[str, set[Socket]] = {}
        #: Set when Valkey confirms the subscription of a channel.
        self.confirmed: dict[str, asyncio.Event] = {}
        self.lock = asyncio.Lock()
        self.pubsub: typing.Any = None
        #: Set when the pub/sub connection was made again.
        self.lost = asyncio.Event()
        self.tasks: set[asyncio.Task[None]] = set()

    def spawn(self, work: abc.Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def drop_all(self) -> None:
        """Close each socket: it can miss events now."""
        for socket in self.sockets:
            socket.close(TRY_AGAIN_LATER)

    async def reconnected(self, _connection: object) -> None:
        self.lost.set()

    async def read(self) -> None:
        """Keep the pub/sub connection, and send each event on."""
        delay = 1.0
        while True:
            try:
                async with valkey.get_client().pubsub() as pubsub:  # pyright: ignore[reportUnknownMemberType]
                    await pubsub.subscribe(realtime.PERMISSIONS_CHANNEL)  # pyright: ignore[reportUnknownMemberType]
                    # valkey-py connects again by itself, and subscribes
                    # again. The events between are lost.
                    self.lost.clear()
                    pubsub.connection.register_connect_callback(  # pyright: ignore
                        self.reconnected
                    )
                    self.pubsub, delay = pubsub, 1.0
                    while not self.lost.is_set():
                        message = await pubsub.get_message(timeout=1.0)  # pyright: ignore
                        if message is not None:
                            self.receive(
                                typing.cast('dict[str, typing.Any]', message)
                            )
            except Exception:  # noqa: BLE001 -- connect again
                LOGGER.warning('Realtime subscriber failed', exc_info=True)
            self.pubsub = None
            self.drop_all()
            self.topics.clear()
            self.confirmed.clear()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)

    def receive(self, message: dict[str, typing.Any]) -> None:
        channel = message['channel'].decode()
        if message['type'] == 'subscribe':
            if event := self.confirmed.get(channel):
                event.set()
        elif message['type'] != 'message':
            return
        elif channel == realtime.PERMISSIONS_CHANNEL:
            self.reauthorize_all()
        else:
            data = message['data'].decode()
            topic = channel.removeprefix(realtime.CHANNEL_PREFIX)
            for socket in self.topics.get(topic, ()):
                socket.send(data)

    def reauthorize_all(self) -> None:
        for socket in self.sockets:
            # A socket with no topics can be in a subscribe now, so
            # check it too. One check that waits covers any number of
            # calls.
            if not socket.stale:
                socket.stale = True
                self.spawn(self.reauthorize(socket))

    async def join(self, socket: Socket, topic: str) -> None:
        channel = realtime.channel(topic)
        async with self.lock:
            if self.pubsub is None:
                raise ConnectionError('No realtime subscriber')
            members = self.topics.setdefault(topic, set())
            members.add(socket)
            # Before the awaits, so that a socket that fails still leaves.
            socket.topics.add(topic)
            event = self.confirmed.get(channel)
            if event is None:
                event = self.confirmed[channel] = asyncio.Event()
                await self.pubsub.subscribe(channel)
        await asyncio.wait_for(event.wait(), 5)

    async def leave(self, socket: Socket, topic: str) -> None:
        socket.topics.discard(topic)
        if topic in socket.present:
            socket.present.discard(topic)
            await _presence(topic, 'remove', socket.id)
        async with self.lock:
            members = self.topics.get(topic)
            if members is None:
                return
            members.discard(socket)
            if not members:
                del self.topics[topic]
                self.confirmed.pop(realtime.channel(topic), None)
                if self.pubsub is not None:
                    await self.pubsub.unsubscribe(realtime.channel(topic))

    async def refresh(self) -> None:
        """Keep the members of this process, and remove those that
        expired. Also check the sockets again from time to time."""
        checked = time.monotonic()
        while True:
            await asyncio.sleep(PRESENCE_REFRESH)
            if time.monotonic() - checked >= REAUTHORIZE_SECONDS:
                checked = time.monotonic()
                self.reauthorize_all()
            await asyncio.gather(
                *(
                    _presence(
                        topic,
                        'refresh',
                        *(s.id for s in sockets if topic in s.present),
                    )
                    for topic, sockets in self.topics.items()
                )
            )

    async def authenticate(
        self, socket: Socket
    ) -> tuple[graph.Graph, permissions.AuthContext]:
        """Read the access cookie of the handshake, with the resolver of
        ``allow_cookie``.

        Raises:
            fastapi.HTTPException: The token is not good.

        """
        request = typing.cast('fastapi.Request', socket.websocket)
        db = _db(socket)
        auth = await common_permissions.get_current_user_cookie_fallback(
            db, request, None
        )
        return db, auth

    async def allowed(
        self, db: graph.Graph, auth: permissions.AuthContext, topic: str
    ) -> bool:
        parts = topic.split(':')
        entry = TOPICS[parts[0]]
        # check_member narrows the permissions to one organization.
        auth = auth.model_copy()
        try:
            await organizations.check_member(parts[1], db, auth)
        except fastapi.HTTPException:
            return False
        return auth.is_admin or common_permissions.holds(
            entry.permission, auth.permissions
        )

    async def reauthorize(self, socket: Socket) -> None:
        async with socket.lock:
            socket.stale = False
            try:
                try:
                    db, socket.auth = await self.authenticate(socket)
                except fastapi.HTTPException:
                    socket.close(UNAUTHORIZED)
                    return
                for topic in list(socket.topics):
                    if not await self.allowed(db, socket.auth, topic):
                        await self.leave(socket, topic)
                        socket.reply('error', topic, code='forbidden')
            except Exception:  # noqa: BLE001 -- fail closed
                LOGGER.warning('Reauthorization failed', exc_info=True)
                socket.close(TRY_AGAIN_LATER)

    async def handle(self, socket: Socket, text: str) -> None:
        """Do one message of the browser."""
        try:
            parsed: object = (
                json.loads(text) if len(text) <= MAX_MESSAGE else None
            )
            message = typing.cast('dict[str, object]', parsed)
            type_, topic = message['type'], message['topic']
            if not isinstance(topic, str):
                raise TypeError(topic)
            parts = topic.split(':')
            entry = TOPICS[parts[0]]
            if len(parts) != entry.parts or not all(parts):
                raise ValueError(topic)
        except (ValueError, TypeError, KeyError):
            socket.reply('error', '', code='bad_message')
            return
        async with socket.lock:
            if type_ == 'subscribe':
                await self.subscribe(socket, topic)
            elif type_ == 'unsubscribe':
                await self.leave(socket, topic)
            elif type_ == 'presence' and topic in socket.topics:
                await self.presence(socket, topic, entry, message.get('state'))
            else:
                socket.reply('error', topic, code='bad_message')

    async def subscribe(self, socket: Socket, topic: str) -> None:
        db = _db(socket)
        if topic not in socket.topics and len(socket.topics) >= MAX_TOPICS:
            socket.reply('error', topic, code='too_many_topics')
        elif not await self.allowed(db, socket.auth, topic):
            socket.reply('error', topic, code='forbidden')
        else:
            await self.join(socket, topic)
            socket.reply('subscribed', topic)
            # The snapshot of who is here now.
            await _presence(topic, 'sync')

    async def presence(
        self,
        socket: Socket,
        topic: str,
        entry: TopicType,
        state: object,
    ) -> None:
        if state is None:
            socket.present.discard(topic)
            await _presence(topic, 'remove', socket.id)
            return
        now = time.monotonic()
        times = socket.presence_times
        if len(times) == times.maxlen and now - times[0] < 1:
            socket.reply('error', topic, code='rate_limited')
            return
        times.append(now)
        try:
            value = entry.state.model_validate(state).model_dump(mode='json')
        except pydantic.ValidationError:
            socket.reply('error', topic, code='bad_message')
            return
        member = {
            'user': socket.auth.principal_name,
            'state': value,
            'changed_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        }
        socket.present.add(topic)
        await _presence(
            topic, 'set', socket.id, json.dumps(value), json.dumps(member)
        )

    async def serve(self, websocket: websockets.WebSocket) -> None:
        if not _origin_allowed(websocket):
            await websocket.close(POLICY_VIOLATION)
            return
        await websocket.accept()
        if self.pubsub is None:
            await websocket.close(TRY_AGAIN_LATER)
            return
        socket = Socket(websocket)
        # Added before the token is read, so that a permission change
        # during the read checks the socket again.
        self.sockets.add(socket)
        try:
            async with socket.lock:
                _, socket.auth = await self.authenticate(socket)
            expires = _expires(websocket)
        except (fastapi.HTTPException, jwt.InvalidTokenError, KeyError):
            self.sockets.discard(socket)
            await websocket.close(UNAUTHORIZED)
            return
        except BaseException:
            self.sockets.discard(socket)
            raise
        receiver = asyncio.create_task(self._receive(socket))
        try:
            code = await self._send(socket, receiver, expires)
            if code is not None:
                await websocket.close(code)
        except (websockets.WebSocketDisconnect, RuntimeError):
            pass
        finally:
            receiver.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await receiver
            self.sockets.discard(socket)
            for topic in list(socket.topics):
                await self.leave(socket, topic)

    async def _receive(self, socket: Socket) -> None:
        try:
            while True:
                text = await socket.websocket.receive_text()
                await self.handle(socket, text)
        except (websockets.WebSocketDisconnect, KeyError):
            pass
        except Exception:  # noqa: BLE001 -- the browser connects again
            LOGGER.warning('Realtime socket failed', exc_info=True)
            socket.close(TRY_AGAIN_LATER)

    async def _send(
        self,
        socket: Socket,
        receiver: asyncio.Task[None],
        expires: float,
    ) -> int | None:
        """Send the queue and the pings. Return the code to close with,
        or None when the browser closed."""
        # The first ping shows the browser that the socket was taken.
        ping = time.monotonic()
        while True:
            if time.time() >= expires:
                return UNAUTHORIZED
            if time.monotonic() >= ping:
                await socket.websocket.send_text('{"type":"ping"}')
                ping = time.monotonic() + PING_SECONDS
            wait = max(
                0.0, min(ping - time.monotonic(), expires - time.time())
            )
            get = asyncio.ensure_future(socket.queue.get())
            done, _ = await asyncio.wait(
                {get, receiver},
                timeout=wait,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if get in done:
                item = get.result()
                if isinstance(item, int):
                    return item
                await socket.websocket.send_text(item)
            else:
                get.cancel()
                if receiver in done and socket.queue.empty():
                    return None


def _db(socket: Socket) -> graph.Graph:
    request = typing.cast('fastapi.Request', socket.websocket)
    return lifespan.get_lifespan(request).get_state(graph.graph_lifespan)


def _expires(websocket: websockets.WebSocket) -> float:
    """The ``exp`` of the access cookie. Only a JWT has one."""
    token = websocket.cookies[common_permissions.ACCESS_COOKIE_NAME]
    claims = core.verify_token(token, common_permissions.auth_settings())
    return float(claims['exp'])


def _origin_allowed(websocket: websockets.WebSocket) -> bool:
    """Whether the ``Origin`` is a trusted origin of imbi-api. Without a
    public URL, the origin can also be the host of the request."""
    # Imported here: the endpoints import this module.
    from imbi.api.endpoints import _request_urls

    origin = websocket.headers.get('origin', '')
    if origin in _request_urls.trusted_origins():
        return True
    if common_settings.InternalApi().api_public_url:
        return False
    host = websocket.headers.get('host', '')
    return bool(origin) and urllib.parse.urlsplit(origin).netloc == host


@contextlib.asynccontextmanager
async def hub_lifespan() -> abc.AsyncIterator[Hub]:
    """Run the hub. It comes after ``valkey_lifespan``."""
    hub = Hub()
    hub.spawn(hub.read())
    hub.spawn(hub.refresh())
    try:
        yield hub
    finally:
        for task in list(hub.tasks):
            task.cancel()
        await asyncio.gather(*hub.tasks, return_exceptions=True)


async def endpoint(websocket: websockets.WebSocket) -> None:
    context = lifespan.get_lifespan(typing.cast('fastapi.Request', websocket))
    await context.get_state(hub_lifespan).serve(websocket)


async def publishes_permissions(
    request: fastapi.Request,
) -> abc.AsyncIterator[None]:
    """A router dependency: after a write, each process checks its
    subscriptions again. Also after a failed write, because it can have
    changed something before it failed."""
    try:
        yield
    finally:
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            await realtime.publish_permissions()
