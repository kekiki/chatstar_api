from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payment import PackagePaymentChannels

GOOGLE_PLAY = 'google_play'
PAYPAL = 'paypal'
PAYPAL_TEST_PACKAGE = 'com.example.abtest'
CHANNEL_LABELS = {
    GOOGLE_PLAY: 'Google Play',
    PAYPAL: 'PayPal',
}


async def package_channels(db: AsyncSession, package_name: str, *, paypal_ready: bool = False) -> tuple[str, ...]:
    row = await db.get(PackagePaymentChannels, package_name)
    if row is None:
        return (GOOGLE_PLAY,)
    if not isinstance(row.channels, list):
        return ()
    allowed = (GOOGLE_PLAY, PAYPAL) if paypal_ready else (GOOGLE_PLAY,)
    return tuple(dict.fromkeys(channel for channel in row.channels if channel in allowed))


def channel_descriptors(channels: tuple[str, ...]) -> list[dict[str, str]]:
    return [{'id': channel, 'title': CHANNEL_LABELS.get(channel, channel)} for channel in channels]
