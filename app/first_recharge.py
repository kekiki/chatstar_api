from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Order, User
from app.models.order import ORDER_STATUS_PAID, ORDER_STATUS_PENDING, ORDER_STATUS_REFUNDED
from app.models.payment import PayPalCheckout


async def first_recharge_available(db: AsyncSession, user: User, *, order_id: int | None = None) -> bool:
    if (user.total or 0) > 0:
        return False
    prior = await db.scalar(select(Order.id).where(
        Order.user_id == user.user_id, Order.type == 1,
        Order.order_status.in_((ORDER_STATUS_PAID, ORDER_STATUS_REFUNDED)),
    ).limit(1))
    if prior is not None:
        return False
    pending = select(Order.id).join(PayPalCheckout, PayPalCheckout.order_id == Order.id).where(
        Order.user_id == user.user_id, Order.type == 1, Order.order_status == ORDER_STATUS_PENDING,
        PayPalCheckout.first_capture_started.is_(True),
    )
    if order_id is not None:
        pending = pending.where(Order.id != order_id)
    return await db.scalar(pending.limit(1)) is None
