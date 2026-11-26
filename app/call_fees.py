"""Shared ChatStar call prices and wallet debits for simulated and RTC calls."""
from dataclasses import dataclass

from app.models import User
from app.models.transaction import (
    ASSET_CALL_CARD, ASSET_DIAMOND, ASSET_MATCH_CARD, TRANSACTION_CALL, TRANSACTION_MATCH,
)
from app.tools import add_transaction

CREATE_MATCH_PRICE = 400
MATCH_FREE_SECONDS = 20
CALL_CARD_SECONDS = 60
CALL_TYPE_RTC = 4
CALL_TYPE_RTC_MATCH = 5
RTC_CALL_TYPES = (CALL_TYPE_RTC, CALL_TYPE_RTC_MATCH)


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


async def apply_call_debit(db, user: User, debit: CallDebit, is_match: bool, *, notify: bool = True):
    if not debit.amount:
        return
    field = {ASSET_CALL_CARD: 'call_card_num', ASSET_MATCH_CARD: 'match_card_num',
             ASSET_DIAMOND: 'balance'}[debit.asset]
    setattr(user, field, (getattr(user, field) or 0) - debit.amount)
    await add_transaction(user, -debit.amount, asset_type=debit.asset,
                          transaction_type=TRANSACTION_MATCH if is_match else TRANSACTION_CALL,
                          db=db, notify=notify)
