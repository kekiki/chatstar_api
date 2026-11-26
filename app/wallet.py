"""Lock and refresh the wallet before computing changes to user assets."""
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User


async def locked_wallet(db: AsyncSession, user_id: int) -> User | None:
    if db.get_bind().dialect.name == 'sqlite':
        # SQLite ignores FOR UPDATE. Acquire its writer lock before reading the wallet.
        await db.execute(update(User).where(User.user_id == user_id).values(balance=User.balance)
                         .execution_options(synchronize_session=False))
    result = await db.execute(select(User).where(User.user_id == user_id)
                              .with_for_update().execution_options(populate_existing=True))
    return result.scalar_one_or_none()
