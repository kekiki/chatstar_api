"""RTC metering. A reservation persists before room credentials can be issued."""
import asyncio
import datetime as dt
import math
from dataclasses import dataclass, field, replace

from sqlalchemy import select, update

from app import database
from app.call_fees import (
    CALL_TYPE_RTC, CALL_TYPE_RTC_MATCH, MATCH_FREE_SECONDS, CallDebit, anchor_income, apply_call_debit, call_wallets,
    change_anchor_income, initial_debit, period_wallet_income, prorated_income, refund_call_debit,
)
from app.models import Call, CallAudit, HostApplication, HostEarning, HostGuildMembership, RealtimeBilling
from app.host_identity import are_paired, host_party, hosting_binding, login_binding
from app.host_income_fx import HostIncomeQuote, host_income_amount, stored_host_income_quote
from app.host_guild import active_membership
from app.host_appointments import finish_realtime, link_realtime
from app.models.host_appointment import HostAppointment
from app.host_settlement import (HOST_BLOCKED_STATES, adjust_call_earnings, discard_segment, host_status,
                                 is_paused, recognize_segment, record_earning, share_micros)
from app.models.task import TYPE_ACTIVE_CALL, TYPE_MATCH_TIMES
from app.models.transaction import ASSET_CALL_CARD, ASSET_DIAMOND
from app.routers.tasks import add_task_progress
from app.tools import send_userinfo_assets_notification
from app.wallet import locked_wallet


def now():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class HostSegmentRate:
    diamonds: int
    diamonds_per_usd: int
    share_bps: int
    net_revenue_bps: int

    @classmethod
    def from_earning(cls, earning):
        return cls(earning.diamonds, earning.diamonds_per_usd, earning.share_bps, earning.net_revenue_bps)

    def for_seconds(self, seconds):
        return share_micros(prorated_income(self.diamonds, seconds), self.diamonds_per_usd,
                            self.share_bps, self.net_revenue_bps)


@dataclass(frozen=True)
class MeterUpdate:
    paid_until: dt.datetime
    used_card: bool
    free_seconds: int
    opened: bool
    period: int = 1
    host_free_call_card: bool = False
    card_income_enabled: bool = False
    applied_period: int = field(default=0, compare=False)
    host_income_enabled: bool = True
    completed_host_usd_micros: int | None = None
    current_host_rate: HostSegmentRate | None = None
    host_income_fx: HostIncomeQuote | None = None

    def to_wire(self, price, is_match):
        return {'remaining_ms': max(0, math.ceil((self.paid_until - now()).total_seconds() * 1000)),
                'used_card': self.used_card, 'free_seconds': self.free_seconds,
                'call_price': price, 'is_match': is_match, 'billing_period': self.period}

    def host_current_income(self, price: int, is_match: bool) -> int:
        """Return settled plus currently accrued host income in diamonds.

        Only acknowledged billing periods count. The active period is rounded
        down to the existing ten-second income interval, so a call that ends
        before ten seconds still produces zero income.
        """
        if not self.host_income_enabled or not self.opened or self.applied_period <= 0:
            return 0

        def segment_income(period: int) -> int:
            if period == 1:
                if self.host_free_call_card:
                    return 0
                if is_match and not (self.used_card and self.card_income_enabled):
                    return 0
            return max(0, int(price or 0))

        income = sum(segment_income(period) for period in range(1, self.applied_period + 1))
        if is_match and self.period > 1:
            # A completed match-card segment covers only its initial match window.
            first = segment_income(1)
            income += prorated_income(first, self.free_seconds) - first
        if self.applied_period == self.period:
            income -= segment_income(self.period)
            income += prorated_income(segment_income(self.period), self._current_elapsed())
        return income

    def _current_elapsed(self):
        seconds = self.free_seconds if self.period == 1 and self.free_seconds else 60
        remaining = max(0.0, (self.paid_until - now()).total_seconds())
        return min(seconds, max(0.0, seconds - remaining))

    def host_current_income_amount(self):
        if self.completed_host_usd_micros is None:
            return None
        micros = self.completed_host_usd_micros
        if self.current_host_rate is not None and self.applied_period == self.period:
            micros += self.current_host_rate.for_seconds(self._current_elapsed())
        return host_income_amount(micros, self.host_income_fx)


class RealtimeMeter:
    def __init__(self, session_factory=None):
        self._factory = session_factory

    @property
    def factory(self):
        return self._factory or database.AsyncSessionLocal

    async def reserve(self, call):
        async with self.factory.begin() as db:
            expected = getattr(call, 'expected_sessions', None)
            booking_id = getattr(call, 'appointment_id', None)
            if booking_id and expected is None:
                return False
            if expected is not None:
                # Serialize reservation with account changes and use the same
                # public-ID lock order as other two-party wallet operations.
                users = {uid: await locked_wallet(db, uid) for uid in sorted((call.caller, call.callee))}
                caller, callee = users[call.caller], users[call.callee]
                if (not caller or not callee or not caller.login_session_id or
                        (caller.login_session_id, callee.login_session_id) != expected):
                    return False
                # A role change keeps the session, so the preflight roles may
                # be stale even when the login sessions still match.
                payer, anchor = (caller, callee) if call.payer_id == call.caller else (callee, caller)
                if payer.is_anchor or not anchor.is_anchor:
                    return False
                if (not callee.login_session_id and
                        (await hosting_binding(db, callee) or await login_binding(db, callee))):
                    return False  # This paired profile isn't the active identity.
                if (await are_paired(db, call.caller, call.callee) or
                        await is_paused(db, caller) or await is_paused(db, callee)):
                    return False
                if booking_id and (call.is_match or call.payer_id != call.caller or
                                   not await link_realtime(db, call, payer, anchor)):
                    return False
            if await db.get(RealtimeBilling, call.id) is None:
                user_id = call.payer_id
                db.add(CallAudit(rtc_session_id=call.id, user_id=user_id,
                                 anchor_id=call.callee if call.caller == user_id else call.caller,
                                 call_type='real', is_match=call.is_match, tracks_assets=not booking_id,
                                 dialed_by='user' if call.caller == user_id else 'anchor',
                                 dialed_at=getattr(call, 'dialed_at', None) or now()))
                db.add(RealtimeBilling(session_id=call.id, caller_id=call.caller, callee_id=call.callee,
                                       payer_id=call.payer_id, is_match=call.is_match, price=call.price,
                                       billing_period=0, applied_period=0,
                                       card_income_supported=bool(getattr(call, 'card_income_supported', False))))

    @staticmethod
    def _parties(row):
        payer = row.payer_id if row.payer_id is not None else row.caller_id
        return payer, row.callee_id if payer == row.caller_id else row.caller_id

    @staticmethod
    async def _booking(db, session_id):
        return await db.scalar(select(HostAppointment).where(HostAppointment.rtc_session_id == session_id))

    async def _open_booking(self, db, row, booking, payer_id, anchor_id):
        from app.host_appointments import GRACE_SECONDS

        started = now()
        if (booking.status != 'reserved' or
                started.replace(tzinfo=dt.timezone.utc).timestamp() >= booking.starts_at + GRACE_SECONDS):
            return None
        call = Call(user_id=payer_id, anchor_id=anchor_id, url='', call_type=CALL_TYPE_RTC,
                    created_time=started, updated_time=started, is_paid=True)
        db.add(call)
        await db.flush()
        row.call_id = call.id
        audit = await db.scalar(select(CallAudit).where(CallAudit.rtc_session_id == row.session_id))
        if audit is not None:
            audit.call_id = call.id
        row.first_asset, row.first_amount, row.first_seconds = ASSET_DIAMOND, 0, booking.minutes * 60
        row.paid_until = started + dt.timedelta(seconds=row.first_seconds)
        row.opened, row.billing_period, row.applied_period = True, 1, 0
        row.host_wallet_income_disabled = True
        return self._snapshot(row)

    async def open(self, session_id: str, *, card_income_supported: bool | None = None) -> MeterUpdate | None:
        """Charge and credit the first segment together after both clients confirm reception."""
        wallets = []
        async with self.factory(expire_on_commit=False) as db, db.begin():
            row = await self._locked_meter(db, session_id)
            if row is None or row.finished:
                return None
            if row.opened:
                return await self._income_snapshot(db, row)
            payer_id, anchor_id = self._parties(row)
            payer, anchor = await call_wallets(db, payer_id, anchor_id)
            if (payer is None or anchor is None or await is_paused(db, anchor)
                    or await are_paired(db, payer_id, anchor_id)):
                return None
            booking = await self._booking(db, session_id)
            if booking is not None:
                if payer.id != booking.guest_id or anchor.id != booking.host_id or await host_status(db, anchor) != 'active':
                    return None
                return await self._open_booking(db, row, booking, payer_id, anchor_id)
            debit = initial_debit(payer, row.price, row.is_match)
            if debit is None:
                return None
            started = now()
            # Compatibility telemetry only; no longer controls card earnings.
            if card_income_supported is not None:
                row.card_income_supported = card_income_supported
            call = Call(user_id=payer_id, anchor_id=anchor_id, url='',
                        call_type=CALL_TYPE_RTC_MATCH if row.is_match else CALL_TYPE_RTC,
                        created_time=started, updated_time=started, is_paid=not row.is_match and not debit.used_card)
            db.add(call)
            await db.flush()
            row.call_id = call.id
            audit = await db.scalar(select(CallAudit).where(CallAudit.rtc_session_id == session_id))
            if audit is not None:
                audit.call_id = call.id
            row.first_asset, row.first_amount, row.first_seconds = debit.asset, debit.amount, debit.seconds
            row.paid_until = started + dt.timedelta(seconds=debit.seconds)
            row.opened = True
            row.billing_period = 1
            row.applied_period = 0
            await apply_call_debit(db, payer, debit, row.is_match, notify=False, audit=audit)
            row.host_wallet_income_disabled = bool(anchor.is_real)
            row.host_usd_managed = await host_status(db, anchor) == 'active'
            if row.host_usd_managed:
                membership = await active_membership(db, anchor)
                row.guild_membership_id = membership.id if membership else None
            # Freeze eligibility for this call. A confirmed card segment for an
            # active settlement host pays regardless of client version.
            row.card_income_enabled = row.host_usd_managed and debit.used_card
            income = (anchor_income(debit, row.price, is_match=row.is_match, first=True)
                      if row.credits_host_wallet else 0)
            await change_anchor_income(db, anchor, income, row.is_match)
            if row.host_usd_managed:
                if debit.asset == ASSET_DIAMOND and not row.is_match:
                    await record_earning(db, anchor, kind='call', source_key=f'call:{session_id}:1',
                                         diamonds=debit.amount, recognized=False,
                                         guild_membership_id=row.guild_membership_id)
                elif row.card_income_enabled:
                    await record_earning(db, anchor, kind='call', source_key=f'call:{session_id}:1',
                                         diamonds=row.price, recognized=False,
                                         guild_membership_id=row.guild_membership_id)
            wallets = [payer] if debit.amount else []
            if income:
                wallets.append(anchor)
            result = await self._income_snapshot(db, row)
            if result.completed_host_usd_micros is not None:
                country = await db.scalar(select(HostApplication.country).where(host_party(anchor)))
                result = replace(result, host_income_fx=await stored_host_income_quote(db, country))
        await self._notify(*wallets)
        return result

    async def debit(self, session_id: str) -> MeterUpdate | None:
        """Renew an opened call. Repeated work in the same interval is a no-op."""
        wallets = []
        async with self.factory(expire_on_commit=False) as db, db.begin():
            row = await self._locked_meter(db, session_id)
            if row is None or row.finished or not row.opened or row.billing_period is None:
                return None
            if await self._booking(db, session_id) is not None:
                return None  # A prepaid booking can never renew from the consumer wallet.
            if row.applied_period != row.billing_period or now() < row.paid_until:
                return await self._income_snapshot(db, row)
            payer_id, anchor_id = self._parties(row)
            payer, anchor = await call_wallets(db, payer_id, anchor_id)
            if payer is None or anchor is None or (payer.balance or 0) < row.price:
                return None
            status = await host_status(db, anchor)
            if status in HOST_BLOCKED_STATES and not (status == 'exiting' and row.host_usd_managed):
                return None
            debit = CallDebit(ASSET_DIAMOND, row.price, 60)
            call = await db.get(Call, row.call_id)
            audit = await db.scalar(select(CallAudit).where(CallAudit.rtc_session_id == session_id))
            row.previous_paid_until = row.paid_until
            row.billing_period += 1
            row.last_renewed_at = now()
            row.paid_until = row.last_renewed_at + dt.timedelta(seconds=60)
            call.is_paid = True
            await apply_call_debit(db, payer, debit, row.is_match, notify=False, audit=audit)
            if row.host_usd_managed:
                await record_earning(db, anchor, kind='call', source_key=f'call:{session_id}:{row.billing_period}',
                                     diamonds=debit.amount, recognized=False, existing_call=True,
                                     guild_membership_id=row.guild_membership_id)
            elif row.credits_host_wallet:
                await change_anchor_income(db, anchor, debit.amount, row.is_match)
            if debit.amount:
                wallets = [payer, anchor] if row.credits_host_wallet else [payer]
            result = await self._income_snapshot(db, row)
        await self._notify(*wallets)
        return result

    async def acknowledge(self, session_id: str, period: int) -> bool:
        """Persist the payer device's receipt, idempotently for the same period."""
        async with self.factory.begin() as db:
            row = await self._locked_meter(db, session_id)
            if row is None or row.finished or not row.opened or row.billing_period != period:
                return False
            if row.host_usd_managed and row.applied_period != period:
                await recognize_segment(db, session_id, period)
            row.applied_period = period
            return True

    async def finish(self, session_id: str, ended_at: dt.datetime, *,
                     reason: str = 'service_restart', ended_by: str | None = None,
                     booking_media_seconds: int = 0):
        booking_wallet = await self._finish_booking(session_id, ended_at, reason, ended_by, booking_media_seconds)
        if booking_wallet is not False:
            if booking_wallet is not None:
                await self._notify(booking_wallet)
            return
        wallets = []
        async with self.factory(expire_on_commit=False) as db, db.begin():
            row = await self._locked_meter(db, session_id)
            if row is None or row.finished:
                return
            row.finished = True
            audit = await db.scalar(select(CallAudit).where(CallAudit.rtc_session_id == session_id))
            audit_end = ended_at if reason != 'service_restart' else None
            if row.call_id is None:
                if audit is not None:
                    audit.finish(reason=reason, ended_at=audit_end, ended_by=ended_by, duration_seconds=0)
                return
            call = await db.get(Call, row.call_id)
            payer_id, anchor_id = self._parties(row)
            pending = row.billing_period is not None and row.applied_period != row.billing_period
            if pending and row.host_usd_managed:
                await discard_segment(db, session_id, row.billing_period)
            if row.opened and not (pending and row.billing_period == 1):
                if pending:
                    # The new period committed, but the payer never confirmed it.
                    # This decision does not depend on process-local call state.
                    wallets = await self._reverse(db, row, payer_id, anchor_id,
                                                  CallDebit(ASSET_DIAMOND, row.price, 60),
                                                  row.price if row.credits_host_wallet else 0, audit=audit)
                    row.paid_until = row.previous_paid_until
                    row.billing_period = row.applied_period
                    call.is_paid = row.applied_period > 1 or (not row.is_match and row.first_asset == ASSET_DIAMOND)
                call.is_ended = True
                call.updated_time = max(call.created_time, min(ended_at, row.paid_until))
                duration = int((call.updated_time - call.created_time).total_seconds())
                first_seconds = row.first_seconds or (MATCH_FREE_SECONDS if row.is_match else 60)
                if row.host_usd_managed:
                    await adjust_call_earnings(db, session_id, first_seconds, duration)
                elif row.credits_host_wallet:
                    credited, target = period_wallet_income(
                        self._first_debit(row), row.price, is_match=row.is_match,
                        periods=row.billing_period or 0, first_seconds=first_seconds, duration=duration,
                    )
                    if target != credited:
                        anchor = await locked_wallet(db, anchor_id)
                        if anchor is not None:
                            await change_anchor_income(db, anchor, target - credited, row.is_match)
                            wallets.append(anchor)
                if audit is not None:
                    audit.finish(reason=reason, ended_at=audit_end, ended_by=ended_by,
                                 duration_seconds=duration if audit_end is not None else None)
                if row.is_match:
                    if row.payer_id is not None:  # Older calls recorded this at open.
                        await add_task_progress(db, payer_id, TYPE_MATCH_TIMES)
                elif row.caller_id == payer_id:
                    await add_task_progress(db, payer_id, TYPE_ACTIVE_CALL, duration)
            else:
                # A never-acknowledged first segment (or a pre-v2 pending debit)
                # does not count as a call and must credit back both wallets.
                debit = self._first_debit(row)
                income = (anchor_income(debit, row.price, is_match=row.is_match, first=True)
                          if row.opened and row.credits_host_wallet else 0)
                wallets = await self._reverse(db, row, payer_id, anchor_id, debit, income, audit=audit)
                await db.delete(call)
                if audit is not None:
                    audit.call_id = None
                    audit.finish(reason=reason, ended_at=audit_end, ended_by=ended_by, duration_seconds=0)
                row.call_id = None
                row.opened = False
        await self._notify(*wallets)

    async def _finish_booking(self, session_id, ended_at, reason, ended_by, seconds):
        async with self.factory(expire_on_commit=False) as db, db.begin():
            booking = await self._booking(db, session_id)
            if booking is None:
                return False
            row = await self._locked_meter(db, session_id)
            if row is None or row.finished:
                return None
            seconds = min(max(0, seconds), booking.minutes * 60) if row.applied_period else 0
            if row.call_id is not None:
                call = await db.get(Call, row.call_id)
                seconds = min(seconds, max(0, int((min(ended_at, row.paid_until) - call.created_time).total_seconds())))
                call.is_ended = True
                call.updated_time = max(call.created_time, min(ended_at, row.paid_until))
            else:
                seconds = 0
            wallet = await finish_realtime(db, booking, seconds=seconds)
            if row.call_id is not None:
                call.is_paid = bool(booking.charged_diamonds)
            audit = await db.scalar(select(CallAudit).where(CallAudit.rtc_session_id == session_id))
            if audit is not None:
                audit.finish(reason=reason, ended_at=ended_at, ended_by=ended_by, duration_seconds=seconds)
            row.finished = True
            return wallet

    @staticmethod
    def _first_debit(row):
        return CallDebit(row.first_asset, row.first_amount, row.first_seconds)

    @staticmethod
    async def _reverse(db, row, payer_id, anchor_id, debit, income, *, audit):
        # Refund the wallets originally charged/credited even if roles changed meanwhile.
        wallets = {}
        for user_id in sorted({uid for uid, amount in ((payer_id, debit.amount), (anchor_id, income)) if amount}):
            wallets[user_id] = await locked_wallet(db, user_id)
        if (payer := wallets.get(payer_id)) is not None:
            await refund_call_debit(db, payer, debit, audit=audit)
        if (anchor := wallets.get(anchor_id)) is not None:
            await change_anchor_income(db, anchor, -income, row.is_match)
        return [wallet for wallet in wallets.values() if wallet is not None]

    async def orphaned(self) -> list[str]:
        async with self.factory() as db:
            return list(await db.scalars(select(RealtimeBilling.session_id).where(
                RealtimeBilling.room_closed.is_(False))))

    async def room_closed(self, session_id: str):
        async with self.factory.begin() as db:
            row = await self._locked_meter(db, session_id)
            if row is not None:
                row.room_closed = True

    @staticmethod
    async def _locked_meter(db, session_id):
        if db.get_bind().dialect.name == 'sqlite':
            # SQLite ignores FOR UPDATE; take the write lock before reading the meter.
            await db.execute(update(RealtimeBilling).where(RealtimeBilling.session_id == session_id)
                             .values(finished=RealtimeBilling.finished))
        return await db.scalar(select(RealtimeBilling).where(RealtimeBilling.session_id == session_id).with_for_update())

    async def _income_snapshot(self, db, row):
        snapshot = self._snapshot(row)
        if not row.host_usd_managed:
            return snapshot
        if row.guild_membership_id is not None:
            membership = await db.get(HostGuildMembership, row.guild_membership_id)
            if membership is None or membership.guild_commission_bps is None:
                return snapshot  # Never show a legacy guild pool as the host's amount.
        # Build only at billing boundaries, never on each client status poll.
        # The same rate snapshots drive final settlement. Include completed
        # acknowledged periods only; the current one is prorated after ack.
        await db.flush()
        prefix = f'call:{row.session_id}:'
        current_key = f'{prefix}{snapshot.period}'
        earned = (await db.scalars(select(HostEarning).where(
            HostEarning.source_key.startswith(prefix, autoescape=True)
        ))).all()
        completed, current = 0, None
        for earning in earned:
            if earning.source_key == current_key:
                current = HostSegmentRate.from_earning(earning)
            elif earning.recognized_at is not None:
                if earning.source_key == prefix + '1' and row.first_seconds != 60:
                    completed += HostSegmentRate.from_earning(earning).for_seconds(row.first_seconds)
                else:
                    completed += earning.usd_micros
        return replace(snapshot, completed_host_usd_micros=completed, current_host_rate=current)

    @staticmethod
    def _snapshot(row) -> MeterUpdate:
        used_card = row.first_asset != ASSET_DIAMOND
        period = row.billing_period or 1
        # Keep the no-income notice for zero-price and pre-change in-flight calls.
        host_free_call_card = (period == 1 and row.first_asset == ASSET_CALL_CARD
                               and ((row.host_usd_managed and not row.card_income_enabled)
                                    or row.price == 0))
        return MeterUpdate(row.paid_until, used_card, row.first_seconds if row.is_match or used_card else 0,
                           row.opened, period, host_free_call_card=host_free_call_card,
                           card_income_enabled=bool(row.card_income_enabled),
                           applied_period=row.applied_period or 0,
                           host_income_enabled=row.host_usd_managed or row.credits_host_wallet)

    @staticmethod
    async def _notify(*wallets):
        if not wallets:
            return
        try:
            await asyncio.wait_for(asyncio.gather(*(send_userinfo_assets_notification(wallet) for wallet in wallets),
                                                  return_exceptions=True), timeout=1)
        except Exception:
            # A push failure must not change the outcome of a committed debit.
            pass
