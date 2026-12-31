"""Process-local signaling for foreground calls, colocated with the WS manager."""
import asyncio
import datetime as dt
import logging
import re
import time
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
from jose import jwt

from app.logging_config import log_event
from app.match_rotation import MATCH_SKIP_WINDOW
from app.ws_manager import ws_manager
from app.realtime_billing import MeterUpdate, RealtimeMeter, now

EVENT = 'ws_event_realtime_call'
BILLING_VERSION = 3
RING_SECONDS = 30
LEASE_SECONDS = 40
TERMINAL_SECONDS = 90
TOKEN_SECONDS = 60
WARMUP_TOKEN_SECONDS = 12
MEDIA_READY_SECONDS = 35
MEDIA_CONFIRM_SECONDS = 15
MEDIA_RECEIPT_REPLY_SECONDS = 1.5
MEDIA_REPAIR_DELAY_SECONDS = 3
MEDIA_AUTO_SUBSCRIBE_GRACE_SECONDS = 2
# Bound direct setup including both join attempts, publication and verification.
MEDIA_ACCEPT_TO_CONFIRM_SECONDS = 35
MEDIA_DIRECT_REPAIR_DELAYS = (1, 3)
MEDIA_SETUP_POLL_SECONDS = 0.25
MEDIA_POLL_SECONDS = 3
PARTICIPANT_RETRY_DELAYS = (0.25, 0.75)
PARTICIPANT_RETRY_TIMEOUT_SECONDS = 8
RENEWAL_RECOVERY_SECONDS = 8
RENEWAL_RECHECK_SECONDS = 0.5
PAYMENT_ACK_SECONDS = 10
logger = logging.getLogger(__name__)
_CALL_ROOM = re.compile(r'chatstar-1v1-([0-9a-f]{32})')


async def participants_with_retry(config, room: str) -> dict:
    """Bound the total time spent rechecking the room before a debit."""
    return await room_operation_with_retry(config.participants, room)


async def room_operation_with_retry(operation, *args):
    async with asyncio.timeout(PARTICIPANT_RETRY_TIMEOUT_SECONDS):
        for delay in (*PARTICIPANT_RETRY_DELAYS, None):
            try:
                return await operation(*args)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                if delay is None:
                    raise
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (429, 502, 503, 504) or delay is None:
                    raise
            await asyncio.sleep(delay)
    raise RuntimeError('LiveKit RoomService retry exhausted')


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
    permission_first: bool = False
    subscribe_on_accept: bool = False

    def _token(self, video: dict, identity: int | str | None = None, *, ttl: int = TOKEN_SECONDS) -> str:
        now = int(time.time())
        claims = {'iss': self.api_key, 'nbf': now, 'exp': now + ttl, 'video': video}
        if identity is not None:
            claims['sub'] = str(identity)
        return jwt.encode(claims, self.secret, algorithm='HS256')

    def join(self, room: str, user_id: int, *, warmup: bool = False, subscribe: bool = False) -> dict:
        grants = {
            'roomJoin': True, 'room': room, 'canSubscribe': subscribe and not warmup,
            'canPublish': True, 'canPublishSources': ['camera', 'microphone'],
            'canPublishData': False,
        }
        data = {'url': self.url,
                'token': self._token(grants, user_id, ttl=WARMUP_TOKEN_SECONDS if warmup else TOKEN_SECONDS)}
        if subscribe and not warmup:
            # A late handshake from attempt one cannot replace attempt two.
            data['retry_token'] = self._token(grants, retry_identity(user_id))
        return data

    async def _room_request(self, method: str, room: str, **data) -> dict | None:
        parsed = urlsplit(self.url)
        url = urlunsplit(('https' if parsed.scheme == 'wss' else 'http', parsed.netloc,
                          parsed.path.rstrip('/') + '/twirp/livekit.RoomService/' + method, '', ''))
        grant = ({'roomList': True} if method == 'ListRooms' else
                 {'roomCreate': True} if method == 'DeleteRoom' else {'roomAdmin': True, 'room': room})
        headers = {'Authorization': 'Bearer ' + self._token(grant)}
        start = time.perf_counter()
        status = error_type = None
        outcome = 'ok'
        try:
            payload = {'names': [room]} if method == 'ListRooms' else {'room': room, **data}
            response = await self.client.post(url, headers=headers, json=payload)
            status = response.status_code
            if status == 404:
                outcome = 'not_found'
                return None
            response.raise_for_status()
            return response.json()
        except (Exception, asyncio.CancelledError) as exc:
            error_type = type(exc).__name__
            outcome = 'cancelled' if isinstance(exc, asyncio.CancelledError) else 'error'
            raise
        finally:
            # Setup polls ListParticipants frequently; keep per-attempt polling logs at DEBUG.
            level = logging.DEBUG if method == 'ListParticipants' else logging.INFO
            if logger.isEnabledFor(level):
                match = _CALL_ROOM.fullmatch(room)
                log_event(logger, level, 'realtime_call.room_rpc', call_id=match[1] if match else None,
                          operation=method, duration_ms=round((time.perf_counter() - start) * 1000, 2),
                          status=status, outcome=outcome, error_type=error_type)

    async def participants(self, room: str) -> dict:
        response = await self._room_request('ListParticipants', room)
        return {p['identity']: p for p in (response or {}).get('participants', [])
                if p.get('state') in ('ACTIVE', 2)}

    async def grant_subscription(self, room: str, user: int | str) -> None:
        response = await self._room_request('UpdateParticipant', room, identity=str(user), permission={
            'canSubscribe': True, 'canPublish': True, 'canPublishData': False,
            'canPublishSources': ['CAMERA', 'MICROPHONE'],
        })
        if response is None:
            raise RuntimeError('LiveKit participant left before media opened')
        if not can_subscribe(response):
            raise RuntimeError('LiveKit did not grant media subscription')

    async def subscribe_to_peer(self, room: str, user: int | str, peer: dict) -> None:
        track_sids = [track['sid'] for track in peer.get('tracks', [])]
        if track_sids and await self._room_request('UpdateSubscriptions', room, identity=str(user),
                                                  trackSids=track_sids, subscribe=True) is None:
            raise RuntimeError('LiveKit participant left before media opened')

    async def open_media(self, room: str, user: int | str, peer: dict) -> None:
        await self.grant_subscription(room, user)
        await self.subscribe_to_peer(room, user, peer)

    async def delete_room(self, room: str) -> None:
        await self._room_request('DeleteRoom', room)


def retry_identity(user: int) -> str:
    return f'{user}-retry'


@dataclass(frozen=True)
class MediaReceipt:
    local_sid: str
    peer_sid: str
    video_sid: str
    audio_sid: str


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
    appointment_id: str | None = None
    booking_media_seconds: float = 0
    booking_last_verified: dt.datetime | None = None
    verifying_media: bool = False
    warmup_issued: bool = False
    caller_media_receipt: bool = False
    expected_sessions: tuple[str | None, str | None] | None = field(default=None, repr=False)
    subscribe_on_accept: bool = False
    media_setup_deadline: float | None = None
    media_receipts: dict[int, MediaReceipt] = field(default_factory=dict, repr=False)
    media_receivers: set[int] = field(default_factory=set)
    media_confirmed: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    media_receipt_changed: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    media_setup_resolved: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    dialed_at: dt.datetime = field(default_factory=lambda: now())
    ended_at: dt.datetime | None = None
    ended_by: str | None = None
    audit_reason: str = 'server_error'
    payment: MeterUpdate | None = None
    # Legacy protocol field retained for telemetry, never used to decide card earnings.
    card_income_supported: bool = False
    pushed_until: int = 0
    payment_ack: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    billing_task: asyncio.Task | None = field(default=None, repr=False)

    @property
    def room(self) -> str:
        return 'chatstar-1v1-' + self.id

    @property
    def payer(self) -> int:
        return self.payer_id


class RealtimeCalls:
    def __init__(self, notify=ws_manager.send_to_user, meter=None, *, push_invite=None, push_cancel=None):
        self.calls: dict[str, RealtimeCall] = {}
        self.active: dict[int, RealtimeCall] = {}
        self.notify = notify
        self.push_invite = push_invite
        self.push_cancel = push_cancel
        self.tasks: set[asyncio.Task] = set()
        self._finalizing: set[str] = set()
        # Close the race between acknowledging a hangup and async audit settlement.
        self._match_skips: dict[int, dict[int, float]] = {}
        self.meter = meter or RealtimeMeter()

    def recent_match_skips(self, caller: int) -> set[int]:
        now_mono = asyncio.get_running_loop().time()
        return {peer for peer, deadline in self._match_skips.get(caller, {}).items()
                if deadline > now_mono}

    def _remember_match_skip(self, caller: int, peer: int) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + MATCH_SKIP_WINDOW.total_seconds()
        self._match_skips.setdefault(caller, {})[peer] = deadline
        loop.call_at(deadline, self._expire_match_skip, caller, peer, deadline)

    def _expire_match_skip(self, caller: int, peer: int, deadline: float) -> None:
        skips = self._match_skips.get(caller)
        if skips is not None and skips.get(peer) == deadline:
            skips.pop(peer)
            if not skips:
                self._match_skips.pop(caller)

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
                     is_match: bool = False, caller_media_receipt: bool = False, allow_push: bool = False,
                     expected_sessions: tuple[str | None, str | None] | None = None,
                     card_income_supported: bool = False, appointment_id: str | None = None,
                     caller_age: int | None = None, caller_country: str = '',
                     android_call_alerts: bool = False, background_alert: bool = False) -> dict:
        if caller in self.active or callee in self.active:
            return {'state': 'busy'}
        call = RealtimeCall(uuid4().hex, caller, callee, caller_name, caller_avatar,
                            {caller: device}, asyncio.get_running_loop().time() + RING_SECONDS,
                            price=price, is_match=is_match, payer_id=payer_id,
                            caller_media_receipt=caller_media_receipt, expected_sessions=expected_sessions,
                            card_income_supported=card_income_supported, appointment_id=appointment_id)
        self.calls[call.id] = call
        self.active[caller] = self.active[callee] = call
        self._schedule(call, config)
        try:
            if await self.meter.reserve(call) is False:
                self.finish(call, 'unavailable', config)
                return {'state': 'unavailable'}
        except Exception:
            self.finish(call, 'ended', config)
            raise
        if call.state != 'ringing':
            return self.snapshot(call, caller, device)
        expires_at = int(time.time() + max(0, call.expires - asyncio.get_running_loop().time()))
        invitation = {
            'call_id': call.id, 'state': 'ringing', 'caller_id': caller,
            'caller_name': caller_name, 'caller_avatar': caller_avatar, 'billing_version': BILLING_VERSION,
        }
        if android_call_alerts:
            invitation.update(caller_age=caller_age, caller_country=caller_country, expires_at=expires_at)
        if callee == call.payer:
            invitation['offer'] = {'call_price': call.price, 'is_match': call.is_match}
        delivered = await self._emit(callee, invitation)
        if delivered and background_alert and self.push_invite and call.state == 'ringing':
            # Android may suspend Dart while the WebSocket is still registered.
            # Send a redundant alert without making the dial wait on FCM.
            call.pushed_until = expires_at
            self._spawn(self.push_invite(callee, caller, call.id, expires_at))
        if not delivered and (allow_push or background_alert) and self.push_invite and call.state == 'ringing':
            try:
                delivered = await asyncio.wait_for(self.push_invite(callee, caller, call.id, expires_at), timeout=4)
            except TimeoutError:
                delivered = False
            if delivered:
                if call.state == 'ringing':
                    call.pushed_until = expires_at
                elif self.push_cancel:
                    self._spawn(self.push_cancel(callee, call.id, expires_at))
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
        if call.appointment_id:
            data['booking_prepaid'] = True
        if state == 'ringing' and user == call.callee:
            data.update(peer_id=call.caller, peer_name=call.caller_name, peer_avatar=call.caller_avatar)
            if user == call.payer and not call.is_match:
                data['quoted_call_price'] = call.price
        if state == 'accepted':
            data.update(media_open=call.payment is not None, billing_version=BILLING_VERSION,
                        media_verifying=call.verifying_media and call.payment is None)
            if call.subscribe_on_accept:
                data['media_receipt_required'] = True
                if call.payment is None and call.media_setup_deadline is not None:
                    remaining = call.media_setup_deadline - asyncio.get_running_loop().time()
                    data['media_setup_remaining_ms'] = max(0, int(remaining * 1000))
            if call.payment is not None:
                if user == call.payer:
                    data['payment'] = call.payment.to_wire(call.price, call.is_match)
                elif not call.appointment_id:
                    data['host_current_income'] = call.payment.host_current_income(call.price, call.is_match)
                    if (amount := call.payment.host_current_income_amount()) is not None:
                        data['host_current_income_money'] = amount
                    if (call.is_match and call.caller == call.payer
                            and call.payment.period == 1 and call.payment.free_seconds > 0
                            and (not call.payment.used_card or not call.payment.card_income_enabled)):
                        # Diamond match admission and pre-change non-earning segments do not pay.
                        data['host_free_match_seconds'] = call.payment.free_seconds
                    elif call.payment.host_free_call_card:
                        data['host_free_call_card'] = True
        return data

    def confirm_media(self, call: RealtimeCall, user: int, device: str,
                      receipt: MediaReceipt | None = None) -> bool:
        if (not call.verifying_media or call.devices.get(user) != device
                or call.state != 'accepted' or (call.subscribe_on_accept and receipt is None)):
            return False
        if call.media_confirmed.is_set():
            # An HTTP retry may wait for the original confirmation to resolve.
            return not call.subscribe_on_accept or call.media_receipts.get(user) == receipt
        if call.subscribe_on_accept:
            call.media_receipts[user] = receipt
        first_for_device = user not in call.media_receivers
        call.media_receivers.add(user)
        call.media_receipt_changed.set()
        if first_for_device and call.media_setup_deadline is not None:
            accepted_at = call.media_setup_deadline - MEDIA_ACCEPT_TO_CONFIRM_SECONDS
            elapsed = asyncio.get_running_loop().time() - accepted_at
            log_event(logger, logging.INFO, 'realtime_call.media_receipt', call_id=call.id,
                      operation='caller' if user == call.caller else 'callee',
                      elapsed_ms=round(elapsed * 1000, 2), media_receivers=len(call.media_receivers))
        if call.media_receivers == {call.caller, call.callee}:
            call.media_confirmed.set()
        return True

    async def wait_for_media_setup_reply(self, call: RealtimeCall) -> None:
        # Let the normal billing task finish verification and the first debit.
        # If it takes longer, the existing WS notification/status checks apply.
        if call.media_setup_resolved.is_set() or call.media_setup_deadline is None:
            return
        remaining = call.media_setup_deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return
        try:
            async with asyncio.timeout(min(remaining, MEDIA_RECEIPT_REPLY_SECONDS)):
                await call.media_setup_resolved.wait()
        except TimeoutError:
            pass

    async def acknowledge_payment(self, call: RealtimeCall, user: int, device: str, period: int) -> bool:
        if (user != call.payer or call.devices.get(user) != device or call.state != 'accepted'
                or call.payment is None or call.payment.period != period):
            return False
        if not call.payment_ack.is_set():
            if not await self.meter.acknowledge(call.id, period):
                return False
            if call.payment is not None and call.payment.period == period:
                call.payment = replace(call.payment, applied_period=period)
                call.payment_ack.set()
                self._publish(call)
        return True

    def heartbeat(self, call: RealtimeCall, user: int, device: str, config: LiveKitConfig) -> None:
        if self.snapshot(call, user, device)['state'] != 'accepted':
            return
        call.leases[user] = asyncio.get_running_loop().time() + LEASE_SECONDS
        call.expires = min(call.leases.values())
        self._schedule(call, config)

    def accept(self, call: RealtimeCall, user: int, device: str, config: LiveKitConfig,
               *, callee_media_receipt: bool = False, card_income_supported: bool = False) -> None:
        if user != call.callee or call.state != 'ringing':
            return
        if call.appointment_id and not callee_media_receipt:
            self.finish(call, 'unavailable', config, reason='booking_client_unsupported')
            return
        call.devices[user] = device
        if user == call.callee and call.callee != call.payer:
            # The host is the callee for ordinary user-initiated calls. For
            # host-initiated calls the capability is already captured on invite.
            call.card_income_supported = bool(card_income_supported)
        call.subscribe_on_accept = (call.caller_media_receipt and callee_media_receipt
                                    and config.subscribe_on_accept and not call.warmup_issued)
        call.verifying_media = call.subscribe_on_accept
        call.state = 'accepted'
        accepted_at = asyncio.get_running_loop().time()
        if call.subscribe_on_accept:
            call.media_setup_deadline = accepted_at + MEDIA_ACCEPT_TO_CONFIRM_SECONDS
        call.expires = accepted_at + LEASE_SECONDS
        call.leases = {call.caller: call.expires, call.callee: call.expires}
        self._schedule(call, config)
        self._publish(call)
        call.billing_task = self._spawn(self._bill(call, config))

    def decline(self, call: RealtimeCall, user: int, device: str, config: LiveKitConfig) -> None:
        # A stale system button cannot end a call already answered on any device.
        if user == call.callee and self.snapshot(call, user, device)['state'] == 'ringing':
            self.end(call, user, device, config, end_reason='manual')

    def end(self, call: RealtimeCall, user: int, device: str, config: LiveKitConfig,
            *, end_reason: str | None = None) -> None:
        state = self.snapshot(call, user, device)['state']
        if state not in ('accepted', 'ringing'):
            return
        is_caller = user == call.caller
        ended_by = 'user' if user == call.payer else 'anchor'
        audit_reason = f'{ended_by}_manual' if end_reason == 'manual' else (end_reason or 'client_end_unclassified')
        if call.is_match and is_caller and user == call.payer and end_reason == 'manual':
            self._remember_match_skip(user, call.callee)
        if state == 'accepted':
            self.finish(call, 'ended', config, reason='caller_ended' if is_caller else 'callee_ended',
                        audit_reason=audit_reason, ended_by=ended_by)
        else:
            self.finish(call, 'canceled' if is_caller else 'rejected', config,
                        audit_reason=audit_reason, ended_by=ended_by)

    def finish(self, call: RealtimeCall, state: str, config: LiveKitConfig,
               *, reason: str | None = None, audit_reason: str | None = None,
               ended_by: str | None = None) -> None:
        if call.state not in ('ringing', 'accepted'):
            return
        accepted = call.state == 'accepted'
        if accepted:
            log_event(logger, logging.INFO, 'realtime_call.finished', call_id=call.id,
                      outcome=state, reason=reason, media_receivers=len(call.media_receivers))
        call.state = state
        call.media_setup_resolved.set()
        call.ended_at = now()
        call.ended_by = ended_by
        call.audit_reason = audit_reason or (
            'insufficient_balance' if state == 'payer_balance_insufficient'
            else reason or ('server_error' if state == 'ended' else state)
        )
        self.active.pop(call.caller, None)
        self.active.pop(call.callee, None)
        call.expires = asyncio.get_running_loop().time() + TERMINAL_SECONDS
        self._schedule(call, config)
        self._publish(call)
        self._start_cleanup(call.id, config, call.ended_at,
                            delete=accepted or call.warmup_issued, call=call)

    async def _bill(self, call: RealtimeCall, config: LiveKitConfig) -> None:
        users = (call.caller, call.callee)
        paid_identities: dict[int, str] = {}

        def identity_for(user, participants):
            if user in paid_identities:
                return paid_identities[user]
            if call.subscribe_on_accept and retry_identity(user) in participants:
                return retry_identity(user)
            return str(user)

        def participant_pair(peers):
            return [peers.get(identity_for(user, peers)) for user in users]

        async def connected(*, retry=False):
            peers = (await participants_with_retry(config, call.room) if retry
                     else await config.participants(call.room))
            pair = participant_pair(peers)
            return pair if all(pair) else None

        camera = ('CAMERA', 1)
        microphone = ('MICROPHONE', 2)

        def has_source(participant, sources, *, unmuted):
            return any(track.get('source') in sources and (not unmuted or not track.get('muted'))
                       for track in participant.get('tracks', []))

        def has_media_tracks(pair, *, unmuted):
            return all(has_source(participant, sources, unmuted=unmuted)
                       for participant in pair for sources in (camera, microphone))

        def media_signature(pair):
            return tuple((participant.get('sid'), frozenset(
                track.get('sid') for track in participant.get('tracks', [])
                if track.get('source') in camera + microphone and not track.get('muted')
            )) for participant in pair)

        def track_state(participant, *, unmuted=True):
            if not participant:
                return 'not_active'
            video = has_source(participant, camera, unmuted=unmuted)
            audio = has_source(participant, microphone, unmuted=unmuted)
            if video and audio:
                return 'both_published'
            if video:
                return 'camera_only'
            return 'microphone_only' if audio else ('no_unmuted_tracks' if unmuted else 'no_tracks')

        async def restore_subscriptions(pair):
            for user, participant, peer in ((call.caller, pair[0], pair[1]),
                                            (call.callee, pair[1], pair[0])):
                if call.state == 'accepted' and not can_subscribe(participant):
                    await config.open_media(call.room, paid_identities.get(user, user), peer)

        async def check_renewal():
            # One budget for all rechecks and repairs, including RoomService retries.
            # Do not debit from a cached snapshot or from the result of a repair RPC.
            started = clock()
            pair = [None, None]
            attempts = 0
            failure = None
            error_type = None
            checking_room = False
            try:
                async with asyncio.timeout(RENEWAL_RECOVERY_SECONDS):
                    while call.state == 'accepted':
                        attempts += 1
                        checking_room = True
                        peers = await participants_with_retry(config, call.room)
                        checking_room = False
                        pair = participant_pair(peers)
                        if not all(pair):
                            failure = 'participant_left'
                        elif not has_media_tracks(pair, unmuted=False):
                            # Intentionally muted tracks still count as publications.
                            failure = 'renewal_tracks_missing'
                        elif not all(map(can_subscribe, pair)):
                            failure = 'renewal_subscription_missing'
                            try:
                                await restore_subscriptions(pair)
                            except (httpx.HTTPError, RuntimeError, TimeoutError) as exc:
                                error_type = type(exc).__name__
                        else:
                            failure = None
                            break
                        await asyncio.sleep(RENEWAL_RECHECK_SECONDS)
            except (TimeoutError, httpx.HTTPError) as exc:
                if checking_room:
                    failure = 'renewal_livekit_unavailable'
                error_type = type(exc).__name__
            if attempts > 1 or failure is not None:
                log_event(logger, logging.WARNING if failure else logging.INFO,
                          'realtime_call.renewal_check', call_id=call.id,
                          billing_period=call.payment.period, attempt_count=attempts,
                          outcome='failed' if failure else 'recovered', reason=failure,
                          elapsed_ms=round((clock() - started) * 1000, 2), error_type=error_type,
                          caller_track_state=track_state(pair[0], unmuted=False),
                          callee_track_state=track_state(pair[1], unmuted=False),
                          caller_can_subscribe=can_subscribe(pair[0]) if pair[0] else None,
                          callee_can_subscribe=can_subscribe(pair[1]) if pair[1] else None)
            return failure

        async def wait_for_tracks():
            attempts = both_active = errors = 0
            rpc_time = 0.0
            ready = False
            last_pair = None
            try:
                # The media setup deadline bounds retries for transient RoomService errors.
                while call.state == 'accepted':
                    attempts += 1
                    poll_start = clock()
                    try:
                        peers = await config.participants(call.room)
                    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                        errors += 1
                    except httpx.HTTPStatusError as exc:
                        errors += 1
                        if exc.response.status_code not in (429, 502, 503, 504):
                            raise
                    else:
                        last_pair = [peers.get(str(user)) for user in (call.caller, call.callee)]
                        if all(last_pair):
                            both_active += 1
                            if has_media_tracks(last_pair, unmuted=True):
                                ready = True
                                return last_pair
                    finally:
                        rpc_time += clock() - poll_start
                    await asyncio.sleep(MEDIA_SETUP_POLL_SECONDS)
            finally:
                caller_tracks, callee_tracks = (map(track_state, last_pair) if last_pair is not None
                                                else ('not_sampled', 'not_sampled'))
                log_event(logger, logging.INFO, 'realtime_call.setup_track_checks', call_id=call.id,
                          attempt_count=attempts, both_active_count=both_active, error_count=errors,
                          caller_track_state=caller_tracks, callee_track_state=callee_tracks,
                          duration_ms=round(rpc_time * 1000, 2),
                          elapsed_ms=round((clock() - started) * 1000, 2),
                          outcome='ready' if ready else 'incomplete')

        async def publish_payment(payment):
            call.payment_ack.clear()
            if call.payment is not None:
                # Keep the first quote (including no quote) for the whole call.
                payment = replace(payment, host_income_fx=call.payment.host_income_fx)
            call.payment = payment
            call.media_setup_resolved.set()
            self._publish(call)
            async with asyncio.timeout(PAYMENT_ACK_SECONDS):
                await call.payment_ack.wait()

        permission_first = config.permission_first

        async def open_subscriptions(pair, *, only_missing=False):
            pairs = ((call.caller, pair[1]), (call.callee, pair[0]))
            if permission_first and not only_missing:
                return await asyncio.gather(*(
                    room_operation_with_retry(config.grant_subscription, call.room, user)
                    for user, _ in pairs
                ), return_exceptions=True)
            operation = config.subscribe_to_peer if permission_first else config.open_media
            return await asyncio.gather(*(
                room_operation_with_retry(operation, call.room, user, peer)
                for user, peer in pairs
                if not only_missing or user not in call.media_receivers
            ), return_exceptions=True)

        async def confirm_with_subscription_repair(pair):
            try:
                delay = MEDIA_AUTO_SUBSCRIBE_GRACE_SECONDS if permission_first else MEDIA_REPAIR_DELAY_SECONDS
                async with asyncio.timeout(delay):
                    await call.media_confirmed.wait()
                return
            except TimeoutError:
                pass
            if call.media_confirmed.is_set():
                return
            # Explicitly subscribe only the sides still waiting. In the experiment,
            # successful permission grants need not be repeated.
            # Do not make a slow RoomService response block either confirmation.
            log_event(logger, logging.INFO, 'realtime_call.subscription_repair',
                      call_id=call.id, media_receivers=len(call.media_receivers))
            repair = asyncio.create_task(open_subscriptions(pair, only_missing=True))
            try:
                await call.media_confirmed.wait()
            finally:
                repair.cancel()
                await asyncio.gather(repair, return_exceptions=True)

        async def repair_direct_subscriptions():
            for delay in MEDIA_DIRECT_REPAIR_DELAYS:
                await asyncio.sleep(delay)
                if call.media_confirmed.is_set():
                    return
                try:
                    participants = await config.participants(call.room)
                except httpx.HTTPError:
                    continue
                targets = [(identity_for(user, participants), participants.get(identity_for(peer, participants)))
                           for user, peer in ((call.caller, call.callee), (call.callee, call.caller))
                           if user not in call.media_receivers and identity_for(user, participants) in participants]
                targets = [(user, peer) for user, peer in targets if peer and peer.get('tracks')]
                if targets:
                    log_event(logger, logging.INFO, 'realtime_call.subscription_repair',
                              call_id=call.id, media_receivers=len(call.media_receivers))
                    await asyncio.gather(*(
                        room_operation_with_retry(config.subscribe_to_peer, call.room, user, peer)
                        for user, peer in targets
                    ), return_exceptions=True)

        def matches_receipts(pair):
            for user, local, remote in ((call.caller, pair[0], pair[1]),
                                        (call.callee, pair[1], pair[0])):
                receipt = call.media_receipts[user]
                if receipt.local_sid != local.get('sid') or receipt.peer_sid != remote.get('sid'):
                    return False
                unmuted = {track.get('sid'): track.get('source')
                           for track in remote.get('tracks', []) if not track.get('muted')}
                if unmuted.get(receipt.video_sid) not in camera or unmuted.get(receipt.audio_sid) not in microphone:
                    return False
            return True

        def valid_direct_pair(pair):
            return (pair is not None and has_media_tracks(pair, unmuted=True)
                    and all(map(can_subscribe, pair)) and matches_receipts(pair))

        async def verify_direct_participants():
            # Start the slow RoomService read as soon as the first device has
            # received media, so it can overlap the other device's startup.
            while call.state == 'accepted':
                if not call.media_receivers:
                    call.media_receipt_changed.clear()
                    try:
                        await asyncio.wait_for(call.media_receipt_changed.wait(), timeout=0.5)
                    except TimeoutError:
                        continue
                    continue
                had_both_receipts = call.media_confirmed.is_set()
                try:
                    pair = await connected(retry=True)
                except (httpx.HTTPError, RuntimeError, TimeoutError):
                    if had_both_receipts:
                        raise
                    if not call.media_confirmed.is_set():
                        await asyncio.sleep(0.25)
                    continue
                if call.media_confirmed.is_set():
                    if had_both_receipts or valid_direct_pair(pair):
                        return pair
                    # The second device may have started receiving after the
                    # overlapping RPC took its snapshot. Check again with both receipts.
                    continue
                call.media_receipt_changed.clear()
                try:
                    await asyncio.wait_for(call.media_receipt_changed.wait(), timeout=0.5)
                except TimeoutError:
                    pass
            return None

        clock = asyncio.get_running_loop().time
        started = phase_started = clock()
        phase = 'confirm_media' if call.subscribe_on_accept else 'publish_tracks'

        def advance(next_phase):
            nonlocal phase, phase_started
            current = clock()
            log_event(logger, logging.INFO, 'realtime_call.setup_phase', call_id=call.id,
                      operation=phase, duration_ms=round((current - phase_started) * 1000, 2),
                      elapsed_ms=round((current - started) * 1000, 2))
            phase, phase_started = next_phase, current

        try:
            direct_verification = None
            if call.subscribe_on_accept:
                # On capable devices, receive media directly after accept. RoomService
                # tracking/permission mutations are not on the media startup path.
                repair = asyncio.create_task(repair_direct_subscriptions())
                direct_verification = asyncio.create_task(verify_direct_participants())
                try:
                    async with asyncio.timeout_at(call.media_setup_deadline):
                        await call.media_confirmed.wait()
                        advance('verify_participants')
                        confirmed = await direct_verification
                finally:
                    repair.cancel()
                    direct_verification.cancel()
                    await asyncio.gather(repair, direct_verification, return_exceptions=True)
            else:
                async with asyncio.timeout(MEDIA_READY_SECONDS):
                    pair = await wait_for_tracks()
                    if pair is None or call.state != 'accepted':
                        return
                    initial_tracks = media_signature(pair)
                    advance('enable_subscriptions')
                    results = await open_subscriptions(pair)
                    if call.state != 'accepted':
                        return
                    if any(isinstance(result, BaseException) for result in results):
                        for result in results:
                            if isinstance(result, BaseException):
                                log_event(logger, logging.WARNING, 'realtime_call.subscription_failed',
                                          call_id=call.id, error_type=type(result).__name__)
                        self.finish(call, 'media_failed', config, reason=phase)
                        return
                advance('confirm_media')
                call.verifying_media = True
                self._publish(call)
                async with asyncio.timeout(MEDIA_CONFIRM_SECONDS):
                    await confirm_with_subscription_repair(pair)
                advance('verify_participants')
                confirmed = await connected(retry=True)
            if call.state != 'accepted':
                return
            if call.subscribe_on_accept:
                valid = valid_direct_pair(confirmed)
            else:
                valid = (confirmed is not None and has_media_tracks(confirmed, unmuted=True)
                         and all(map(can_subscribe, confirmed)) and initial_tracks == media_signature(confirmed))
            if not valid:
                self.finish(call, 'media_failed', config, reason=phase)
                return
            if call.subscribe_on_accept:
                # Keep billing bound to the verified attempt even if an abandoned
                # attempt is still visible in the room during the paid period.
                paid_identities.update((user, participant['identity'])
                                       for user, participant in zip(users, confirmed))
            # Both authenticated clients must receive media before starting the prepaid clock or debiting.
            advance('first_debit')
            payment = await self.meter.open(call.id, card_income_supported=call.card_income_supported)
            if call.state != 'accepted':
                return
            if payment is None:
                self.finish(call, 'media_failed' if call.appointment_id else 'payer_balance_insufficient',
                            config, reason='booking_media_not_connected' if call.appointment_id else phase)
                return
            if call.appointment_id:
                call.booking_last_verified = now()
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
                            if peers is not None:
                                await restore_subscriptions(peers)
                            if call.appointment_id:
                                verified = (peers is not None and has_media_tracks(peers, unmuted=False)
                                            and all(can_subscribe(peer) for peer in peers))
                                at = min(now(), call.payment.paid_until)
                                previous = call.booking_last_verified
                                if verified and previous is not None:
                                    gap = (at - previous).total_seconds()
                                    if 0 <= gap <= max(PAYMENT_ACK_SECONDS + 1, MEDIA_POLL_SECONDS * 2):
                                        call.booking_media_seconds += gap
                                call.booking_last_verified = at if verified else None
                    except (httpx.HTTPError, RuntimeError, TimeoutError):
                        # The participant may leave again during the update. Retry on the next poll.
                        call.booking_last_verified = None
                    remaining = (call.payment.paid_until - now()).total_seconds()
                    await asyncio.sleep(min(MEDIA_POLL_SECONDS, max(0, remaining)))
                    continue

                if call.appointment_id:
                    self.finish(call, 'ended', config, reason='booking_duration_complete')
                    return
                failure = await check_renewal()
                if call.state != 'accepted':
                    return
                if failure is not None:
                    self.finish(call, 'ended' if failure == 'participant_left' else 'media_failed',
                                config, reason=failure)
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
            if call is None:
                await self.meter.finish(call_id, ended_at)
            else:
                booking = {}
                if call.appointment_id:
                    seconds = call.booking_media_seconds
                    if call.payment and call.booking_last_verified and call.audit_reason in (
                            'booking_duration_complete', 'user_manual', 'anchor_manual'):
                        tail = (min(ended_at, call.payment.paid_until) - call.booking_last_verified).total_seconds()
                        if 0 <= tail <= MEDIA_POLL_SECONDS + 1:
                            seconds += tail
                    booking['booking_media_seconds'] = int(seconds)
                await self.meter.finish(call_id, ended_at, reason=call.audit_reason, ended_by=call.ended_by, **booking)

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
        if call.pushed_until and call.state != 'ringing' and self.push_cancel:
            self._spawn(self.push_cancel(call.callee, call.id, call.pushed_until))
            call.pushed_until = 0
        for user in (call.caller, call.callee):
            state = call.state if user == call.payer or call.state != 'payer_balance_insufficient' else 'ended'
            self._spawn(self._emit(user, {'call_id': call.id, 'state': state, 'billing_version': BILLING_VERSION}))
