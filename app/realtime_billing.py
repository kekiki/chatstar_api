"""RTC metering. A reservation persists before room credentials can be issued."""
import asyncio
import datetime as dt
import math
from dataclasses import dataclass

from sqlalchemy import select, update

from app import database
from app.call_fees import (
    CALL_TYPE_RTC, CALL_TYPE_RTC_MATCH, CallDebit, apply_call_debit, initial_debit,
)
from app.models import Call, RealtimeBilling
from app.models.task import TYPE_ACTIVE_CALL, TYPE_MATCH_TIMES
from app.models.transaction import ASSET_CALL_CARD, ASSET_DIAMOND, ASSET_MATCH_CARD, TRANSACTION_REFUND
from app.routers.tasks import add_task_progress
from app.tools import add_transaction, send_userinfo_assets_notification
from app.wallet import locked_wallet


def now():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class MeterUpdate:
    paid_until: dt.datetime
    used_card: bool
    free_seconds: int
    opened: bool

    def to_wire(self, price, is_match):
        return {'remaining_ms': max(0, math.ceil((self.paid_until - now()).total_seconds() * 1000)),
                'used_card': self.used_card, 'free_seconds': self.free_seconds,
                'call_price': price, 'is_match': is_match}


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
                                       is_match=call.is_match, price=call.price))

    async def debit(self, session_id: str) -> MeterUpdate | None:
        """Lock the meter and wallet. Repeated work in the same interval is a no-op."""
        wallet = None
        async with self.factory(expire_on_commit=False) as db, db.begin():
            row = await self._locked_meter(db, session_id)
            if row is None or row.finished:
                return None
            if row.paid_until is not None and (not row.opened or now() < row.paid_until):
                return self._snapshot(row)

            payer = await locked_wallet(db, row.caller_id)
            if payer is None:
                return None
            first = row.call_id is None
            if first:
                debit = initial_debit(payer, row.price, row.is_match)
                if debit is None:
                    return None
                started = now()
                call = Call(user_id=row.caller_id, anchor_id=row.callee_id, url='',
                            call_type=CALL_TYPE_RTC_MATCH if row.is_match else CALL_TYPE_RTC,
                            created_time=started, updated_time=started, is_paid=not debit.used_card)
                db.add(call)
                await db.flush()
                row.call_id = call.id
                row.first_asset, row.first_amount, row.first_seconds = debit.asset, debit.amount, debit.seconds
                row.paid_until = started + dt.timedelta(seconds=debit.seconds)
            else:
                if (payer.balance or 0) < row.price:
                    return None
                debit = CallDebit(ASSET_DIAMOND, row.price, 60)
                row.paid_until = now() + dt.timedelta(seconds=60)
                call = await db.get(Call, row.call_id)
                call.is_paid = True
            await apply_call_debit(db, payer, debit, row.is_match, notify=False)
            result = self._snapshot(row)
            if debit.amount:
                wallet = payer
        if wallet is not None:
            await self._notify(wallet)
        return result

    async def open(self, session_id: str) -> MeterUpdate:
        async with self.factory.begin() as db:
            row = await self._locked_meter(db, session_id)
            if not row.opened:
                started = now()
                call = await db.get(Call, row.call_id)
                call.created_time = call.updated_time = started
                row.paid_until = started + dt.timedelta(seconds=row.first_seconds)
                row.opened = True
                if row.is_match:
                    await add_task_progress(db, row.caller_id, TYPE_MATCH_TIMES)
            return self._snapshot(row)

    async def finish(self, session_id: str, ended_at: dt.datetime):
        wallet = None
        async with self.factory(expire_on_commit=False) as db, db.begin():
            row = await self._locked_meter(db, session_id)
            if row is None or row.finished:
                return
            row.finished = True
            if row.call_id is None:
                return
            call = await db.get(Call, row.call_id)
            if row.opened:
                call.is_ended = True
                call.updated_time = max(call.created_time, min(ended_at, row.paid_until))
                if not row.is_match:
                    await add_task_progress(db, row.caller_id, TYPE_ACTIVE_CALL,
                                            int((call.updated_time - call.created_time).total_seconds()))
            else:
                # A debit may commit just before LiveKit fails to open media.
                # Refund the exact asset once, and do not leave a bogus history item.
                if row.first_amount:
                    wallet = await locked_wallet(db, row.caller_id)
                    if wallet is not None:
                        field = {ASSET_DIAMOND: 'balance', ASSET_CALL_CARD: 'call_card_num',
                                 ASSET_MATCH_CARD: 'match_card_num'}[row.first_asset]
                        setattr(wallet, field, (getattr(wallet, field) or 0) + row.first_amount)
                        await add_transaction(wallet, row.first_amount, row.first_asset, TRANSACTION_REFUND,
                                              db, notify=False)
                await db.delete(call)
                row.call_id = None
        if wallet is not None:
            await self._notify(wallet)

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
        return MeterUpdate(row.paid_until, used_card, row.first_seconds if row.is_match or used_card else 0, row.opened)

    @staticmethod
    async def _notify(wallet):
        try:
            await asyncio.wait_for(send_userinfo_assets_notification(wallet), timeout=1)
        except Exception:
            # A push failure must not change the outcome of a committed debit.
            pass
