"""Exclude peers a user manually left in a recent random match."""
from datetime import datetime, timedelta

from sqlalchemy import select

from app.models import CallAudit

MATCH_SKIP_WINDOW = timedelta(minutes=10)


def recent_skipped_match_peers(user_id: int, now: datetime):
    return select(CallAudit.anchor_id).where(
        CallAudit.user_id == user_id,
        CallAudit.is_match.is_(True),
        CallAudit.dialed_by == 'user',
        CallAudit.ended_by == 'user',
        CallAudit.end_reason == 'user_manual',
        CallAudit.ended_at > now - MATCH_SKIP_WINDOW,
    )
