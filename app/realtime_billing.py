"""RTC metering. A reservation persists before room credentials can be issued."""
import asyncio
import datetime as dt
import math
from dataclasses import dataclass

from sqlalchemy import select, update

from app import database
from app.call_fees import (
    CALL_TYPE_RTC, CALL_TYPE_RTC_MATCH, CallDebit, anchor_income, apply_call_debit, call_wallets,
    change_anchor_income, initial_debit, refund_call_debit,
)
from app.models import Call, RealtimeBilling
from app.host_settlement import discard_segment, host_status, is_paused, recognize_segment, record_earning
from app.models.task import TYPE_ACTIVE_CALL, TYPE_MATCH_TIMES
from app.models.transaction import ASSET_DIAMOND
from app.routers.tasks import add_task_progress
from app.tools import send_userinfo_assets_notification
from app.wallet import locked_wallet


def now():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class MeterUpdate:
    paid_until: dt.datetime
    used_card: bool
    free_seconds: int
    opened: bool
    period: int = 1

    def to_wire(self, price, is_match):
        return {'remaining_ms': max(0, math.ceil((self.paid_until - now()).total_seconds() * 1000)),
                'used_card': self.used_card, 'free_seconds': self.free_seconds,
                'call_price': price, 'is_match': is_match, 'billing_period': self.period}


class RealtimeMeter:
    def __init__(self, session_factory=None):
        self._factory = session_factory

    @property
    def factory(self):
        return self._factory or database.AsyncSessionLocal

    async def reserve(self, call):
        async with self.factory.begin() as db:
            if await db.get(RealtimeBilling, call.id) is None:
                db.add(RealtimeBilling(session_id=call.id, caller_id=call.caller, callee_id=call.callee,
                                       payer_id=call.payer_id, is_match=call.is_match, price=call.price,
                                       billing_period=0, applied_period=0))

    @staticmethod
    def _parties(row):
        payer = row.payer_id if row.payer_id is not None else row.caller_id
        return payer, row.callee_id if payer == row.caller_id else row.caller_id

    async def open(self, session_id: str) -> MeterUpdate | None:
        """Charge and credit the first segment together after both clients confirm reception."""
        wallets = []
        async with self.factory(expire_on_commit=False) as db, db.begin():
            row = await self._locked_meter(db, session_id)
            if row is None or row.finished:
                return None
            if row.opened:
                return self._snapshot(row)
            payer_id, anchor_id = self._parties(row)
            payer, anchor = await call_wallets(db, payer_id, anchor_id)
            if payer is None or anchor is None or await is_paused(db, anchor):
                return None
            debit = initial_debit(payer, row.price, row.is_match)
            if debit is None:
                return None
            started = now()
            call = Call(user_id=payer_id, anchor_id=anchor_id, url='',
                        call_type=CALL_TYPE_RTC_MATCH if row.is_match else CALL_TYPE_RTC,
                        created_time=started, updated_time=started, is_paid=not row.is_match and not debit.used_card)
            db.add(call)
            await db.flush()
            row.call_id = call.id
            row.first_asset, row.first_amount, row.first_seconds = debit.asset, debit.amount, debit.seconds
            row.paid_until = started + dt.timedelta(seconds=debit.seconds)
            row.opened = True
            row.billing_period = 1
            row.applied_period = 0
            await apply_call_debit(db, payer, debit, row.is_match, notify=False)
            row.host_usd_managed = await host_status(db, anchor) == 'active'
            income = 0 if row.host_usd_managed else anchor_income(debit, row.price, is_match=row.is_match, first=True)
            await change_anchor_income(db, anchor, income, row.is_match)
            if row.host_usd_managed and not row.is_match and debit.asset == ASSET_DIAMOND:
                await record_earning(db, anchor, kind='call', source_key=f'call:{session_id}:1',
                                     diamonds=debit.amount, recognized=False)
            wallets = [payer] if debit.amount else []
            if income:
                wallets.append(anchor)
            result = self._snapshot(row)
        await self._notify(*wallets)
        return result

    async def debit(self, session_id: str) -> MeterUpdate | None:
        """Renew an opened call. Repeated work in the same interval is a no-op."""
        wallets = []
        async with self.factory(expire_on_commit=False) as db, db.begin():
            row = await self._locked_meter(db, session_id)
            if row is None or row.finished or not row.opened or row.billing_period is None:
                return None
            if row.applied_period != row.billing_period or now() < row.paid_until:
                return self._snapshot(row)
            payer_id, anchor_id = self._parties(row)
            payer, anchor = await call_wallets(db, payer_id, anchor_id)
            if (payer is None or anchor is None or (payer.balance or 0) < row.price
                    or await is_paused(db, anchor)):
                return None
            debit = CallDebit(ASSET_DIAMOND, row.price, 60)
            call = await db.get(Call, row.call_id)
            row.previous_paid_until = row.paid_until
            row.billing_period += 1
            row.last_renewed_at = now()
            row.paid_until = row.last_renewed_at + dt.timedelta(seconds=60)
            call.is_paid = True
            await apply_call_debit(db, payer, debit, row.is_match, notify=False)
            if row.host_usd_managed:
                await record_earning(db, anchor, kind='call', source_key=f'call:{session_id}:{row.billing_period}',
                                     diamonds=debit.amount, recognized=False)
            else:
                await change_anchor_income(db, anchor, debit.amount, row.is_match)
            if debit.amount:
                wallets = [payer] if row.host_usd_managed else [payer, anchor]
            result = self._snapshot(row)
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

    async def finish(self, session_id: str, ended_at: dt.datetime):
        wallets = []
        async with self.factory(expire_on_commit=False) as db, db.begin():
            row = await self._locked_meter(db, session_id)
            if row is None or row.finished:
                return
            row.finished = True
            if row.call_id is None:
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
                                                  0 if row.host_usd_managed else row.price)
                    row.paid_until = row.previous_paid_until
                    row.billing_period = row.applied_period
                    call.is_paid = row.applied_period > 1 or (not row.is_match and row.first_asset == ASSET_DIAMOND)
                call.is_ended = True
                call.updated_time = max(call.created_time, min(ended_at, row.paid_until))
                if row.is_match:
                    if row.payer_id is not None:  # Older calls recorded this at open.
                        await add_task_progress(db, payer_id, TYPE_MATCH_TIMES)
                elif row.caller_id == payer_id:
                    await add_task_progress(db, payer_id, TYPE_ACTIVE_CALL,
                                            int((call.updated_time - call.created_time).total_seconds()))
            else:
                # A never-acknowledged first segment (or a pre-v2 pending debit)
                # does not count as a call and must credit back both wallets.
                debit = self._first_debit(row)
                income = (anchor_income(debit, row.price, is_match=row.is_match, first=True)
                          if row.opened and not row.host_usd_managed else 0)
                wallets = await self._reverse(db, row, payer_id, anchor_id, debit, income)
                await db.delete(call)
                row.call_id = None
                row.opened = False
        await self._notify(*wallets)

    @staticmethod
    def _first_debit(row):
        return CallDebit(row.first_asset, row.first_amount, row.first_seconds)

    @staticmethod
    async def _reverse(db, row, payer_id, anchor_id, debit, income):
        # Refund the wallets originally charged/credited even if roles changed meanwhile.
        wallets = {}
        for user_id in sorted({uid for uid, amount in ((payer_id, debit.amount), (anchor_id, income)) if amount}):
            wallets[user_id] = await locked_wallet(db, user_id)
        if (payer := wallets.get(payer_id)) is not None:
            await refund_call_debit(db, payer, debit)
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

    @staticmethod
    def _snapshot(row) -> MeterUpdate:
        used_card = row.first_asset != ASSET_DIAMOND
        return MeterUpdate(row.paid_until, used_card, row.first_seconds if row.is_match or used_card else 0,
                           row.opened, row.billing_period or 1)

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
