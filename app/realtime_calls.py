"""Process-local signaling for foreground calls, colocated with the WS manager."""
import asyncio
import logging
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
from jose import jwt

from app.ws_manager import ws_manager

EVENT = 'ws_event_realtime_call'
RING_SECONDS = 30
LEASE_SECONDS = 40
TERMINAL_SECONDS = 90
TOKEN_SECONDS = 60
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LiveKitConfig:
    url: str
    api_key: str
    secret: str = field(repr=False)

    def _token(self, video: dict, user_id: int | None = None) -> str:
        now = int(time.time())
        claims = {'iss': self.api_key, 'nbf': now, 'exp': now + TOKEN_SECONDS, 'video': video}
        if user_id is not None:
            claims['sub'] = str(user_id)
        return jwt.encode(claims, self.secret, algorithm='HS256')

    def join(self, room: str, user_id: int) -> dict:
        token = self._token({
            'roomJoin': True, 'room': room, 'canSubscribe': True,
            'canPublish': True, 'canPublishSources': ['camera', 'microphone'],
            'canPublishData': False,
        }, user_id)
        return {'url': self.url, 'token': token}

    async def delete_room(self, room: str) -> None:
        parsed = urlsplit(self.url)
        url = urlunsplit(('https' if parsed.scheme == 'wss' else 'http', parsed.netloc,
                          parsed.path.rstrip('/') + '/twirp/livekit.RoomService/DeleteRoom', '', ''))
        headers = {'Authorization': 'Bearer ' + self._token({'roomAdmin': True, 'room': room})}
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                response = await client.post(url, headers=headers, json={'room': room})
                if response.status_code != 404:
                    response.raise_for_status()
        except httpx.HTTPError:
            logger.warning('realtime_call.room_cleanup_failed')


@dataclass
class RealtimeCall:
    id: str
    caller: int
    callee: int
    caller_name: str
    caller_avatar: str
    devices: dict[int, str]
    expires: float
    state: str = 'ringing'
    leases: dict[int, float] = field(default_factory=dict)
    timer: asyncio.TimerHandle | None = field(default=None, repr=False)

    @property
    def room(self) -> str:
        return 'chatstar-1v1-' + self.id


class RealtimeCalls:
    def __init__(self, notify=ws_manager.send_to_user):
        self.calls: dict[str, RealtimeCall] = {}
        self.active: dict[int, RealtimeCall] = {}
        self.notify = notify
        self.tasks: set[asyncio.Task] = set()

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _emit(self, user: int, data: dict) -> int:
        try:
            return await asyncio.wait_for(self.notify(user, EVENT, data), timeout=3)
        except asyncio.TimeoutError:
            return 0

    def _schedule(self, call: RealtimeCall, config: LiveKitConfig) -> None:
        if call.timer:
            call.timer.cancel()
        loop = asyncio.get_running_loop()
        call.timer = loop.call_later(max(0, call.expires - loop.time()), self._expire, call, config)

    def _expire(self, call: RealtimeCall, config: LiveKitConfig) -> None:
        if call.state == 'ringing':
            self.finish(call, 'timeout', config)
        elif call.state == 'accepted':
            self.finish(call, 'ended', config)
        else:
            self.calls.pop(call.id, None)

    async def create(self, caller: int, callee: int, caller_name: str, caller_avatar: str,
                     device: str, config: LiveKitConfig) -> dict:
        if caller in self.active or callee in self.active:
            return {'state': 'busy'}
        call = RealtimeCall(uuid4().hex, caller, callee, caller_name, caller_avatar,
                            {caller: device}, asyncio.get_running_loop().time() + RING_SECONDS)
        self.calls[call.id] = call
        self.active[caller] = self.active[callee] = call
        self._schedule(call, config)
        delivered = await self._emit(callee, {
            'call_id': call.id, 'state': 'ringing', 'caller_id': caller,
            'caller_name': caller_name, 'caller_avatar': caller_avatar,
        })
        if not delivered and call.state == 'ringing':
            self.finish(call, 'unavailable', config)
        return self.snapshot(call, caller, device)

    def for_user(self, call_id: str, user: int, device: str) -> RealtimeCall | None:
        call = self.calls.get(call_id)
        if call is None or user not in (call.caller, call.callee):
            return None
        if user == call.caller and call.devices[user] != device:
            return None
        return call

    def snapshot(self, call: RealtimeCall, user: int, device: str) -> dict:
        state = call.state
        if user in call.devices and call.devices[user] != device:
            state = 'handled_elsewhere'
        return {'call_id': call.id, 'state': state}

    def heartbeat(self, call: RealtimeCall, user: int, device: str, config: LiveKitConfig) -> None:
        if self.snapshot(call, user, device)['state'] != 'accepted':
            return
        call.leases[user] = asyncio.get_running_loop().time() + LEASE_SECONDS
        call.expires = min(call.leases.values())
        self._schedule(call, config)

    def accept(self, call: RealtimeCall, user: int, device: str, config: LiveKitConfig) -> None:
        if user != call.callee or call.state != 'ringing':
            return
        call.devices[user] = device
        call.state = 'accepted'
        call.expires = asyncio.get_running_loop().time() + LEASE_SECONDS
        call.leases = {call.caller: call.expires, call.callee: call.expires}
        self._schedule(call, config)
        self._publish(call)

    def end(self, call: RealtimeCall, user: int, device: str, config: LiveKitConfig) -> None:
        state = self.snapshot(call, user, device)['state']
        if state == 'accepted':
            self.finish(call, 'ended', config)
        elif state == 'ringing':
            self.finish(call, 'canceled' if user == call.caller else 'rejected', config)

    def finish(self, call: RealtimeCall, state: str, config: LiveKitConfig) -> None:
        accepted = call.state == 'accepted'
        call.state = state
        self.active.pop(call.caller, None)
        self.active.pop(call.callee, None)
        call.expires = asyncio.get_running_loop().time() + TERMINAL_SECONDS
        self._schedule(call, config)
        self._publish(call)
        if accepted:
            self._spawn(config.delete_room(call.room))

    def _publish(self, call: RealtimeCall) -> None:
        # Never include room credentials on the multi-device WebSocket.
        for user in (call.caller, call.callee):
            self._spawn(self._emit(user, {'call_id': call.id, 'state': call.state}))
