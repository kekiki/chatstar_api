from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payment import PackagePaymentChannels, PaymentChannelLogo

GOOGLE_PLAY = 'google_play'
PAYPAL = 'paypal'
PAYPAL_TEST_PACKAGE = 'com.example.abtest'
CHANNEL_LABELS = {
    GOOGLE_PLAY: 'Google Play',
    PAYPAL: 'PayPal',
}


async def package_channels(db: AsyncSession, package_name: str, *, paypal_ready: bool = False) -> tuple[str, ...]:
    return enabled_channels(await db.get(PackagePaymentChannels, package_name), paypal_ready=paypal_ready)


def enabled_channels(row: PackagePaymentChannels | None, *, paypal_ready: bool) -> tuple[str, ...]:
    if row is None:
        return (GOOGLE_PLAY,)
    if not isinstance(row.channels, list):
        return ()
    allowed = (GOOGLE_PLAY, PAYPAL) if paypal_ready else (GOOGLE_PLAY,)
    return tuple(dict.fromkeys(channel for channel in row.channels if channel in allowed))


def external_channel_reward(row: PackagePaymentChannels | None, channel: str) -> int:
    if channel == GOOGLE_PLAY or row is None or not isinstance(row.channel_rewards, dict):
        return 0
    reward = row.channel_rewards.get(channel)
    return reward if type(reward) is int and 0 <= reward <= 1_000_000 else 0


async def channel_descriptors(db: AsyncSession, row: PackagePaymentChannels | None, *, paypal_ready: bool):
    channels = enabled_channels(row, paypal_ready=paypal_ready)
    if not channels:
        return []
    result = await db.execute(select(PaymentChannelLogo.channel, PaymentChannelLogo.icon_url)
                              .where(PaymentChannelLogo.channel.in_(channels)))
    logos = dict(result.tuples().all())
    return [dict(id=channel, title=CHANNEL_LABELS[channel],
                 **({'icon_url': logos[channel]} if channel in logos else {}),
                 **({'reward_diamonds': external_channel_reward(row, channel)} if channel != GOOGLE_PLAY else {}))
            for channel in channels]
