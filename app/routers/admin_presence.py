from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.call_fees import initial_debit
from app.database import get_db_readonly
from app.models import User
from app.online_status import ONLINE
from app.presence import get_user_online_statuses
from app.ws_manager import ws_manager

router = APIRouter()
UserId = Annotated[int, Field(strict=True, gt=0, le=2_147_483_647)]
# Compare wallets at the app's standard first-minute price, not at a specific peer's price.
DASHBOARD_CALL_PRICE = 3600


class PresenceRequest(BaseModel):
    user_ids: list[UserId] = Field(min_length=1, max_length=100)


@router.post('/api/presence', summary='Query online status by user ID (read-only)')
async def admin_presence(
    payload: PresenceRequest,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_readonly, scope='function')],
) -> dict[str, dict[int, int]]:
    users = list(await db.scalars(select(User).where(User.user_id.in_(set(payload.user_ids)))))
    response.headers['Cache-Control'] = 'no-store'
    return {'statuses': await get_user_online_statuses(db, users)}


@router.get('/api/presence/summary', summary='Query aggregate online and call eligibility counts')
async def presence_summary(
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_readonly, scope='function')],
    package: str = Query('', max_length=100),
    country: str = Query('', max_length=64),
) -> dict[str, int]:
    from app.routers.realtime_calls import sessions

    response.headers['Cache-Control'] = 'no-store'
    counts = dict(online_users=0, online_anchors=0, matchable=0, callable=0, paid_callable=0)
    query = select(User).where(User.is_anchor.is_not(True) | User.is_real.is_(True))
    if package:
        query = query.where(User.package_name == package)
    if country:
        query = query.where(User.country == country)

    online_ids = list(ws_manager.online_user_ids())
    for offset in range(0, len(online_ids), 500):
        members = list(await db.scalars(query.where(User.user_id.in_(online_ids[offset:offset + 500]))))
        users = [user for user in members if not user.is_anchor]
        counts['online_users'] += len(users)
        counts['online_anchors'] += len(members) - len(users)
        available = [user for user in users if user.user_id not in sessions.active]
        if not available:
            continue
        statuses = await get_user_online_statuses(db, available)
        for user in available:
            if statuses[user.user_id] != ONLINE:
                continue
            counts['matchable'] += initial_debit(user, 0, True) is not None
            counts['callable'] += initial_debit(user, DASHBOARD_CALL_PRICE, False) is not None
            counts['paid_callable'] += (user.balance or 0) >= DASHBOARD_CALL_PRICE
    return counts
