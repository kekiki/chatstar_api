from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payment import PackagePaymentChannels

GOOGLE_PLAY = 'google_play'
PAYPAL = 'paypal'
PAYPAL_TEST_PACKAGE = 'com.example.abtest'


async def package_channels(db: AsyncSession, package_name: str, *, paypal_ready: bool = False) -> tuple[str, ...]:
    row = await db.get(PackagePaymentChannels, package_name)
    if row is None:
        return (GOOGLE_PLAY,)
    if not isinstance(row.channels, list):
        return ()
    allowed = (GOOGLE_PLAY, PAYPAL) if package_name == PAYPAL_TEST_PACKAGE and paypal_ready else (GOOGLE_PLAY,)
    return tuple(dict.fromkeys(channel for channel in row.channels if channel in allowed))
