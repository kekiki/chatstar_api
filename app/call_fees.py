"""Shared ChatStar call prices and wallet debits for simulated and RTC calls."""
from dataclasses import dataclass

from app.models import CallAuditTransaction, User
from app.models.transaction import (
    ASSET_CALL_CARD, ASSET_DIAMOND, ASSET_MATCH_CARD, TRANSACTION_CALL, TRANSACTION_MATCH, TRANSACTION_REFUND,
)
from app.tools import add_transaction
from app.wallet import locked_wallet

CREATE_MATCH_PRICE = 400
MATCH_FREE_SECONDS = 20
CALL_CARD_SECONDS = 60
INCOME_BILLING_INTERVAL_SECONDS = 10


def billable_seconds(seconds) -> int:
    """Round host-income time down to complete ten-second intervals."""
    return max(0, int(seconds or 0)) // INCOME_BILLING_INTERVAL_SECONDS * INCOME_BILLING_INTERVAL_SECONDS


def prorated_income(price: int, seconds) -> int:
    """Calculate host income without changing the user's segment debit."""
    return int(price or 0) * billable_seconds(seconds) // 60

CALL_TYPE_CALL = 0
CALL_TYPE_AIB = 1
CALL_TYPE_MATCH = 2
CALL_TYPE_LIVE = 3
CALL_TYPE_RTC = 4
CALL_TYPE_RTC_MATCH = 5
SIMULATED_CALL_TYPES = (CALL_TYPE_CALL, CALL_TYPE_AIB, CALL_TYPE_MATCH)
RTC_CALL_TYPES = (CALL_TYPE_RTC, CALL_TYPE_RTC_MATCH)
ASSET_FIELDS = {ASSET_CALL_CARD: 'call_card_num', ASSET_MATCH_CARD: 'match_card_num', ASSET_DIAMOND: 'balance'}


def call_price(value) -> int:
    """Use whole diamonds, truncating (not rounding) fractional prices."""
    if value is None or value < 0:
        raise ValueError('Invalid call price')
    return int(value)


def period_wallet_income(debit, price, *, is_match, periods, first_seconds, duration):
    """Return (wallet credit before proration, final credit) for acknowledged RTC periods."""
    credited = final = 0
    for period in range(1, periods + 1):
        first = period == 1
        base = anchor_income(debit, price, is_match=is_match, first=True) if first else price
        segment_start = 0 if first else first_seconds + (period - 2) * 60
        segment_seconds = min(first_seconds if first else 60, max(0, duration - segment_start))
        credited += base
        final += prorated_income(base, segment_seconds)
    return credited, final


def live_call_price(base_price: int) -> int:
    """Live replay quote and charge: 1.2 times the base price, in whole diamonds."""
    return call_price(base_price) * 6 // 5


async def call_wallets(db, payer_id, anchor_id):
    # Different calls can share wallets. Always acquire locks in the same order.
    if payer_id == anchor_id:
        return None, None
    wallets = {uid: await locked_wallet(db, uid) for uid in sorted((payer_id, anchor_id))}
    payer, anchor = wallets[payer_id], wallets[anchor_id]
    if payer is None or anchor is None or payer.is_anchor or not anchor.is_anchor:
        return None, None
    return payer, anchor


@dataclass(frozen=True)
class CallDebit:
    asset: int
    amount: int
    seconds: int

    @property
    def used_card(self) -> bool:
        return self.asset != ASSET_DIAMOND

    @property
    def initial_free_seconds(self) -> int:
        return self.seconds if self.used_card or self.seconds == MATCH_FREE_SECONDS else 0


def initial_debit(user: User, price: int, is_match: bool) -> CallDebit | None:
    if is_match:
        if (user.match_card_num or 0) > 0:
            return CallDebit(ASSET_MATCH_CARD, 1, MATCH_FREE_SECONDS)
        return (CallDebit(ASSET_DIAMOND, CREATE_MATCH_PRICE, MATCH_FREE_SECONDS)
                if (user.balance or 0) >= CREATE_MATCH_PRICE else None)
    if (user.call_card_num or 0) > 0:
        return CallDebit(ASSET_CALL_CARD, 1, CALL_CARD_SECONDS)
    return CallDebit(ASSET_DIAMOND, price, 60) if (user.balance or 0) >= price else None


def _link_audit(db, audit, transaction):
    if audit is not None and audit.tracks_assets:
        db.add(CallAuditTransaction(audit=audit, transaction=transaction))


async def apply_call_debit(db, user: User, debit: CallDebit, is_match: bool, *, notify: bool = True, audit=None):
    if not debit.amount:
        return
    field = ASSET_FIELDS[debit.asset]
    setattr(user, field, (getattr(user, field) or 0) - debit.amount)
    transaction = await add_transaction(user, -debit.amount, asset_type=debit.asset,
                                        transaction_type=TRANSACTION_MATCH if is_match else TRANSACTION_CALL,
                                        db=db, notify=notify)
    _link_audit(db, audit, transaction)


def anchor_income(debit: CallDebit, price: int, *, is_match: bool, first: bool) -> int:
    if first and is_match:
        return 0
    return price if debit.asset == ASSET_CALL_CARD else debit.amount


async def change_anchor_income(db, anchor: User, amount: int, is_match: bool):
    if amount:
        anchor.balance = (anchor.balance or 0) + amount
        kind = TRANSACTION_REFUND if amount < 0 else (TRANSACTION_MATCH if is_match else TRANSACTION_CALL)
        await add_transaction(anchor, amount, ASSET_DIAMOND, kind, db, notify=False)


async def refund_call_debit(db, payer: User, debit: CallDebit, *, audit=None):
    if debit.amount:
        field = ASSET_FIELDS[debit.asset]
        setattr(payer, field, (getattr(payer, field) or 0) + debit.amount)
        transaction = await add_transaction(payer, debit.amount, debit.asset, TRANSACTION_REFUND, db, notify=False)
        _link_audit(db, audit, transaction)
