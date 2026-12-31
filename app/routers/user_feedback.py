"""Authenticated, text-only feedback intake for the app."""
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import User, UserFeedback
from app.security import current_user
from app.wallet import locked_wallet

router = APIRouter(prefix='/api/user', tags=['user-feedback'])
FeedbackCategory = Literal['technical', 'payment', 'account', 'suggestion', 'other']
FEEDBACK_LIMIT = 5
FEEDBACK_WINDOW = timedelta(hours=1)
VERSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}')


class FeedbackInput(BaseModel):
    model_config = ConfigDict(extra='forbid')

    submission_id: str = Field(pattern=r'^[0-9a-f]{32}$', min_length=32, max_length=32)
    category: FeedbackCategory
    content: str = Field(max_length=2000)

    @field_validator('content')
    @classmethod
    def validate_content(cls, value: str) -> str:
        content = value.strip()
        if not 5 <= len(content) <= 1000 or '\x00' in content:
            raise ValueError('Feedback must contain 5–1000 characters')
        try:
            content.encode('utf-8')
        except UnicodeEncodeError:
            raise ValueError('Feedback must be valid Unicode text') from None
        return content


@router.post('/feedback')
async def submit_user_feedback(
    data: FeedbackInput,
    user: Annotated[User, Depends(current_user)],
    db: Annotated[AsyncSession, Depends(get_db, scope='function')],
    app_version: Annotated[str | None, Header(alias='X-App-Version')] = None,
):
    # Serialize retries/rate limits with other submissions for this account,
    # and respect the same account lock used by deletion and session changes.
    session_id = user.login_session_id
    try:
        account = await locked_wallet(db, user.user_id)
        if account is None or account.login_session_id != session_id:
            raise HTTPException(401, 'Login session is no longer active')

        submission_id = data.submission_id
        existing = await db.scalar(select(UserFeedback).where(
            UserFeedback.account_id == account.id, UserFeedback.submission_id == submission_id,
        ))
        if existing is not None:
            if existing.category != data.category or existing.content != data.content:
                raise HTTPException(409, 'Submission identifier is already in use')
            return {'code': 200, 'data': {'id': existing.id}}

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        count = await db.scalar(select(func.count()).select_from(UserFeedback).where(
            UserFeedback.account_id == account.id, UserFeedback.created_at > now - FEEDBACK_WINDOW,
        ))
        if count >= FEEDBACK_LIMIT:
            raise HTTPException(429, 'Too many feedback submissions. Try again later.')

        version = app_version.strip() if app_version else ''
        record = UserFeedback(
            account_id=account.id, user_id=account.user_id, submission_id=submission_id,
            category=data.category, content=data.content, package_name=account.package_name,
            app_version=version if VERSION.fullmatch(version) else None,
            is_anchor=bool(account.is_anchor), created_at=now,
        )
        db.add(record)
        await db.flush()
        record_id = record.id
        await db.commit()
    except SQLAlchemyError:
        # The driver exception may contain bound parameters (user feedback).
        raise HTTPException(503, 'Feedback is temporarily unavailable') from None

    return {'code': 200, 'data': {'id': record_id}}
