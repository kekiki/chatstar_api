"""Shared online status mapping for user-facing API responses."""

ONLINE = 0
OFFLINE = 1
LIVE = 2
BUSY = 3
PUSH_REACHABLE = 4


def get_online_status(has_live_media: bool, fans_count: int | None) -> int:
    """Keep the legacy synthetic presence rules for AI anchors."""
    if not has_live_media:
        return OFFLINE
    return LIVE if (fans_count or 0) % 2 == 0 else ONLINE
