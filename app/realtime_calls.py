"""Process-local signaling for foreground calls, colocated with the WS manager."""
import asyncio
import datetime as dt
import logging
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
from jose import jwt

from app.logging_config import log_event
from app.ws_manager import ws_manager
from app.realtime_billing import MeterUpdate, RealtimeMeter, now

EVENT = 'ws_event_realtime_call'
BILLING_VERSION = 3
RING_SECONDS = 30
LEASE_SECONDS = 40
TERMINAL_SECONDS = 90
TOKEN_SECONDS = 60
MEDIA_READY_SECONDS = 35
MEDIA_CONFIRM_SECONDS = 15
MEDIA_SETUP_POLL_SECONDS = 0.25
MEDIA_POLL_SECONDS = 3
PARTICIPANT_RETRY_DELAYS = (0.25, 0.75)
PARTICIPANT_RETRY_TIMEOUT_SECONDS = 8
PAYMENT_ACK_SECONDS = 10
logger = logging.getLogger(__name__)


async def participants_with_retry(config, room: str) -> dict:
    """Bound the total time spent rechecking the room before a debit."""
    async with asyncio.timeout(PARTICIPANT_RETRY_TIMEOUT_SECONDS):
        for delay in (*PARTICIPANT_RETRY_DELAYS, None):
            try:
                return await config.participants(room)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                if delay is None:
                    raise
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (429, 502, 503, 504) or delay is None:
                    raise
            await asyncio.sleep(delay)
    raise RuntimeError('LiveKit participant retry exhausted')


def can_subscribe(participant: dict) -> bool:
    permission = participant.get('permission') or {}
    # LiveKit's Twirp response can use proto field names.
    return permission.get('canSubscribe', permission.get('can_subscribe')) is True


@dataclass(frozen=True)
class LiveKitConfig:
    url: str
    api_key: str
    secret: str = field(repr=False)
    client: httpx.AsyncClient = field(repr=False, compare=False)

    def _token(self, video: dict, user_id: int | None = None) -> str:
        now = int(time.time())
        claims = {'iss': self.api_key, 'nbf': now, 'exp': now + TOKEN_SECONDS, 'video': video}
        if user_id is not None:
            claims['sub'] = str(user_id)
        return jwt.encode(claims, self.secret, algorithm='HS256')

    def join(self, room: str, user_id: int) -> dict:
        token = self._token({
            'roomJoin': True, 'room': room, 'canSubscribe': False,
            'canPublish': True, 'canPublishSources': ['camera', 'microphone'],
            'canPublishData': False,
        }, user_id)
        return {'url': self.url, 'token': token}

    async def _room_request(self, method: str, room: str, **data) -> dict | None:
        parsed = urlsplit(self.url)
        url = urlunsplit(('https' if parsed.scheme == 'wss' else 'http', parsed.netloc,
                          parsed.path.rstrip('/') + '/twirp/livekit.RoomService/' + method, '', ''))
        grant = {'roomCreate': True} if method == 'DeleteRoom' else {'roomAdmin': True, 'room': room}
        headers = {'Authorization': 'Bearer ' + self._token(grant)}
        response = await self.client.post(url, headers=headers, json={'room': room, **data})
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def participants(self, room: str) -> dict:
        response = await self._room_request('ListParticipants', room)
        return {p['identity']: p for p in (response or {}).get('participants', [])
                if p.get('state') in ('ACTIVE', 2)}

    async def open_media(self, room: str, user: int, peer: dict) -> None:
        response = await self._room_request('UpdateParticipant', room, identity=str(user), permission={
            'canSubscribe': True, 'canPublish': True, 'canPublishData': False,
            'canPublishSources': ['CAMERA', 'MICROPHONE'],
        })
        if response is None:
            raise RuntimeError('LiveKit participant left before media opened')
        if not can_subscribe(response):
            raise RuntimeError('LiveKit did not grant media subscription')
        track_sids = [track['sid'] for track in peer.get('tracks', [])]
        if track_sids and await self._room_request('UpdateSubscriptions', room, identity=str(user),
                                                  trackSids=track_sids, subscribe=True) is None:
            raise RuntimeError('LiveKit participant left before media opened')

    async def delete_room(self, room: str) -> None:
        await self._room_request('DeleteRoom', room)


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
    price: int = 0
    is_match: bool = False
    payer_id: int = field(kw_only=True)
    verifying_media: bool = False
    media_receivers: set[int] = field(default_factory=set)
    media_confirmed: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    ended_at: dt.datetime | None = None
    payment: MeterUpdate | None = None
    payment_ack: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    billing_task: asyncio.Task | None = field(default=None, repr=False)

    @property
    def room(self) -> str:
        return 'chatstar-1v1-' + self.id

    @property
    def payer(self) -> int:
        return self.payer_id


class RealtimeCalls:
    def __init__(self, notify=ws_manager.send_to_user, meter=None):
        self.calls: dict[str, RealtimeCall] = {}
        self.active: dict[int, RealtimeCall] = {}
        self.notify = notify
        self.tasks: set[asyncio.Task] = set()
        self._finalizing: set[str] = set()
        self.meter = meter or RealtimeMeter()

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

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
            self.finish(call, 'ended', config, reason='heartbeat_expired')
        else:
            self.calls.pop(call.id, None)

    async def create(self, caller: int, callee: int, caller_name: str, caller_avatar: str,
                     device: str, config: LiveKitConfig, *, payer_id: int, price: int = 0,
                     is_match: bool = False) -> dict:
        if caller in self.active or callee in self.active:
            return {'state': 'busy'}
        call = RealtimeCall(uuid4().hex, caller, callee, caller_name, caller_avatar,
                            {caller: device}, asyncio.get_running_loop().time() + RING_SECONDS,
                            price=price, is_match=is_match, payer_id=payer_id)
        self.calls[call.id] = call
        self.active[caller] = self.active[callee] = call
        self._schedule(call, config)
        try:
            await self.meter.reserve(call)
        except Exception:
            self.finish(call, 'ended', config)
            raise
        if call.state != 'ringing':
            return self.snapshot(call, caller, device)
        invitation = {
            'call_id': call.id, 'state': 'ringing', 'caller_id': caller,
            'caller_name': caller_name, 'caller_avatar': caller_avatar, 'billing_version': BILLING_VERSION,
        }
        if callee == call.payer:
            invitation['offer'] = {'call_price': call.price, 'is_match': call.is_match}
        delivered = await self._emit(callee, invitation)
        if not delivered and call.state == 'ringing':
            log_event(logger, logging.INFO, 'realtime_call.invite_unavailable',
                      reason='delivery_failed', call_id=call.id)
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
        if state == 'payer_balance_insufficient' and user != call.payer:
            state = 'ended'
        data = {'call_id': call.id, 'state': state}
        if state == 'accepted':
            data.update(media_open=call.payment is not None, billing_version=BILLING_VERSION,
                        media_verifying=call.verifying_media and call.payment is None)
            if user == call.payer and call.payment is not None:
                data['payment'] = call.payment.to_wire(call.price, call.is_match)
        return data

    def confirm_media(self, call: RealtimeCall, user: int, device: str) -> None:
        if call.verifying_media and call.devices.get(user) == device and call.state == 'accepted':
            call.media_receivers.add(user)
            if call.media_receivers == {call.caller, call.callee}:
                call.media_confirmed.set()

    async def acknowledge_payment(self, call: RealtimeCall, user: int, device: str, period: int) -> bool:
        if (user != call.payer or call.devices.get(user) != device or call.state != 'accepted'
                or call.payment is None or call.payment.period != period):
            return False
        if not call.payment_ack.is_set():
            if not await self.meter.acknowledge(call.id, period):
                return False
            if call.payment is not None and call.payment.period == period:
                call.payment_ack.set()
        return True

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
        call.billing_task = self._spawn(self._bill(call, config))

    def end(self, call: RealtimeCall, user: int, device: str, config: LiveKitConfig) -> None:
        state = self.snapshot(call, user, device)['state']
        if state == 'accepted':
            self.finish(call, 'ended', config, reason='caller_ended' if user == call.caller else 'callee_ended')
        elif state == 'ringing':
            self.finish(call, 'canceled' if user == call.caller else 'rejected', config)

    def finish(self, call: RealtimeCall, state: str, config: LiveKitConfig,
               *, reason: str | None = None) -> None:
        if call.state not in ('ringing', 'accepted'):
            return
        accepted = call.state == 'accepted'
        if accepted:
            log_event(logger, logging.INFO, 'realtime_call.finished', call_id=call.id,
                      outcome=state, reason=reason, media_receivers=len(call.media_receivers))
        call.state = state
        call.ended_at = now()
        self.active.pop(call.caller, None)
        self.active.pop(call.callee, None)
        call.expires = asyncio.get_running_loop().time() + TERMINAL_SECONDS
        self._schedule(call, config)
        self._publish(call)
        self._start_cleanup(call.id, config, call.ended_at, delete=accepted, call=call)

    async def _bill(self, call: RealtimeCall, config: LiveKitConfig) -> None:
        async def connected(*, retry=False):
            peers = (await participants_with_retry(config, call.room) if retry
                     else await config.participants(call.room))
            pair = [peers.get(str(user)) for user in (call.caller, call.callee)]
            return pair if all(pair) else None

        async def connected_during_setup():
            # The media setup deadline bounds retries for transient RoomService errors.
            while call.state == 'accepted':
                try:
                    return await connected()
                except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                    pass
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code not in (429, 502, 503, 504):
                        raise
                await asyncio.sleep(MEDIA_SETUP_POLL_SECONDS)
            return None

        def has_media_tracks(pair, *, unmuted):
            return all(
                any(track.get('source') in sources and (not unmuted or not track.get('muted'))
                    for track in participant.get('tracks', []))
                for participant in pair
                for sources in (('CAMERA', 1), ('MICROPHONE', 2))
            )

        async def publish_payment(payment):
            call.payment_ack.clear()
            call.payment = payment
            self._publish(call)
            async with asyncio.timeout(PAYMENT_ACK_SECONDS):
                await call.payment_ack.wait()

        clock = asyncio.get_running_loop().time
        started = phase_started = clock()
        phase = 'publish_tracks'

        def advance(next_phase):
            nonlocal phase, phase_started
            current = clock()
            log_event(logger, logging.INFO, 'realtime_call.setup_phase', call_id=call.id,
                      operation=phase, duration_ms=round((current - phase_started) * 1000, 2),
                      elapsed_ms=round((current - started) * 1000, 2))
            phase, phase_started = next_phase, current

        try:
            async with asyncio.timeout(MEDIA_READY_SECONDS):
                while call.state == 'accepted':
                    pair = await connected_during_setup()
                    if pair and has_media_tracks(pair, unmuted=True):
                        break
                    await asyncio.sleep(MEDIA_SETUP_POLL_SECONDS)
                else:
                    return
                if call.state != 'accepted':
                    return
                advance('enable_subscriptions')
                results = await asyncio.gather(
                    config.open_media(call.room, call.caller, pair[1]),
                    config.open_media(call.room, call.callee, pair[0]),
                    return_exceptions=True,
                )
                if call.state != 'accepted':
                    return
                if any(isinstance(result, BaseException) for result in results):
                    self.finish(call, 'media_failed', config, reason=phase)
                    return
            # The authoritative permissions/track recheck happens after both
            # clients confirm receipt and before the meter can debit anything.
            advance('confirm_media')
            call.verifying_media = True
            self._publish(call)
            async with asyncio.timeout(MEDIA_CONFIRM_SECONDS):
                await call.media_confirmed.wait()
            advance('verify_participants')
            confirmed = await connected(retry=True)
            if call.state != 'accepted':
                return
            if (confirmed is None
                    or not has_media_tracks(confirmed, unmuted=True)
                    or not all(map(can_subscribe, confirmed))
                    or any(before.get('sid') != after.get('sid') for before, after in zip(pair, confirmed))):
                self.finish(call, 'media_failed', config, reason=phase)
                return
            # Both authenticated clients must receive media before the first debit.
            advance('first_debit')
            payment = await self.meter.open(call.id)
            if call.state != 'accepted':
                return
            if payment is None:
                self.finish(call, 'payer_balance_insufficient', config, reason=phase)
                return
            advance('payment_acknowledgement')
            await publish_payment(payment)
            advance('renewal')

            while call.state == 'accepted':
                phase = 'renewal'
                remaining = (call.payment.paid_until - now()).total_seconds()
                if remaining > 0:
                    # A full reconnect can replace the participant with publish-only grants.
                    # Restore subscriptions from the server during the paid period.
                    try:
                        async with asyncio.timeout(remaining):
                            peers = await connected()
                            if peers is not None and call.state == 'accepted':
                                for user, participant, peer in ((call.caller, peers[0], peers[1]),
                                                                 (call.callee, peers[1], peers[0])):
                                    if not can_subscribe(participant):
                                        await config.open_media(call.room, user, peer)
                    except (httpx.HTTPError, RuntimeError, TimeoutError):
                        # The participant may leave again during the update. Retry on the next poll.
                        pass
                    remaining = (call.payment.paid_until - now()).total_seconds()
                    await asyncio.sleep(min(MEDIA_POLL_SECONDS, max(0, remaining)))
                    continue

                try:
                    peers = await connected(retry=True)
                except (TimeoutError, httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError,
                        httpx.HTTPStatusError) as exc:
                    log_event(logger, logging.WARNING, 'realtime_call.renewal_check_unavailable',
                              call_id=call.id, error_type=type(exc).__name__)
                    self.finish(call, 'media_failed', config,
                                reason='renewal_livekit_unavailable')
                    return
                if call.state != 'accepted':
                    return
                if peers is None or not all(map(can_subscribe, peers)):
                    self.finish(call, 'ended', config, reason='participant_left')
                    return
                # An intentional mute keeps its publication. Missing tracks indicate
                # the room has not recovered enough to start another paid segment.
                if not has_media_tracks(peers, unmuted=False):
                    self.finish(call, 'media_failed', config, reason='renewal_tracks_missing')
                    return
                payment = await self.meter.debit(call.id)
                if payment is None:
                    self.finish(call, 'payer_balance_insufficient', config)
                    return
                if call.state == 'accepted' and payment.period > call.payment.period:
                    phase = 'payment_acknowledgement'
                    await publish_payment(payment)
        except TimeoutError:
            self.finish(call, 'media_failed', config, reason=f'{phase}_timeout')
        except Exception:
            log_event(logger, logging.WARNING, 'realtime_call.billing_or_media_failed',
                      call_id=call.id, operation=phase, exc_info=True)
            self.finish(call, 'media_failed', config, reason=phase)

    def _start_cleanup(self, call_id, config, ended_at, *, delete=True, call=None):
        if call_id in self._finalizing:
            return
        self._finalizing.add(call_id)
        billing_task = call.billing_task if call is not None else None
        if billing_task is not None and billing_task is not asyncio.current_task():
            billing_task.cancel()
        self._spawn(self._cleanup(call_id, config, ended_at, delete=delete, call=call))

    async def _cleanup(self, call_id, config, ended_at, *, delete=True, call=None):
        async def settle():
            if call is not None and call.billing_task is not None:
                # Let an in-flight debit commit or roll back before settling the meter.
                await asyncio.gather(call.billing_task, return_exceptions=True)
            await self.meter.finish(call_id, ended_at)

        async def close_room():
            if delete:
                await config.delete_room('chatstar-1v1-' + call_id)

        try:
            finished, closed = await asyncio.gather(settle(), close_room(), return_exceptions=True)
            if isinstance(finished, BaseException):
                logger.warning('realtime_call.finalize_failed', extra={'call_id': call_id})
            if isinstance(closed, BaseException):
                logger.warning('realtime_call.room_cleanup_failed', extra={'call_id': call_id})
            if finished is None and closed is None:
                try:
                    await self.meter.room_closed(call_id)
                except Exception:
                    logger.warning('realtime_call.cleanup_marker_failed', extra={'call_id': call_id})
        finally:
            self._finalizing.discard(call_id)

    async def maintain(self, config):
        while True:
            try:
                for call_id in await self.meter.orphaned():
                    call = self.calls.get(call_id)
                    if call is None or call.state not in ('ringing', 'accepted'):
                        self._start_cleanup(call_id, config, call.ended_at if call else now(), call=call)
            except Exception:
                logger.warning('realtime_call.recovery_failed')
            await asyncio.sleep(15)

    def _publish(self, call: RealtimeCall) -> None:
        # Never include room credentials on the multi-device WebSocket.
        for user in (call.caller, call.callee):
            state = call.state if user == call.payer or call.state != 'payer_balance_insufficient' else 'ended'
            self._spawn(self._emit(user, {'call_id': call.id, 'state': state, 'billing_version': BILLING_VERSION}))
