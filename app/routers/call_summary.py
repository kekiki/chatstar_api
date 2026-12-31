from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.call_summary import billing_state, build_summary, participant_audit
from app.database import get_db, get_db_readonly
from app.models import CallFeedback, CallReviewInvitation, User
from app.security import current_user, current_user_readonly
from app.wallet import locked_wallet

router = APIRouter(prefix='/api/call', tags=['call-summary'])
ReadUser = Annotated[User, Depends(current_user_readonly)]
ReadDb = Annotated[AsyncSession, Depends(get_db_readonly, scope='function')]
WriteUser = Annotated[User, Depends(current_user)]
WriteDb = Annotated[AsyncSession, Depends(get_db, scope='function')]
Package = Annotated[str | None, Header(alias='package-name')]
PRODUCTION_PACKAGE = 'com.chatstar.kekiki'


class FeedbackInput(BaseModel):
    stars: int = Field(ge=1, le=5, strict=True)
    arm_review: bool = False


@router.get('/summary/{ref}')
async def summary(ref: str, response: Response, user: ReadUser, db: ReadDb):
    response.headers['Cache-Control'] = 'private, no-store'
    audit = await participant_audit(db, ref, user.user_id)
    return {'code': 200, 'data': await build_summary(db, audit, user.user_id)}


@router.post('/summary/{ref}/feedback')
async def submit_feedback(ref: str, data: FeedbackInput, user: WriteUser, db: WriteDb,
                          package: Package = None):
    audit = await participant_audit(db, ref, user.user_id)
    if audit.user_id != user.user_id:
        raise HTTPException(404, 'Call not found')
    _, _, _, ended, connected = await billing_state(db, audit)
    if not (ended and connected):
        raise HTTPException(409, 'Call has not completed')
    await lock_account(db, user)
    feedback = await db.get(CallFeedback, audit.id)
    if feedback is None:
        feedback = CallFeedback(audit_id=audit.id, stars=data.stars)
        db.add(feedback)
    if feedback.stars == 5 and data.stars == 5 and data.arm_review and package == PRODUCTION_PACKAGE:
        invite = await db.get(CallReviewInvitation, user.user_id)
        if invite is None:
            db.add(CallReviewInvitation(user_id=user.user_id))
    return {'code': 200, 'data': {'stars': feedback.stars}}


async def lock_account(db, user):
    session = user.login_session_id
    account = await locked_wallet(db, user.user_id)
    if not account or account.login_session_id != session:
        raise HTTPException(401, 'Login session is no longer active')


@router.get('/app-review-invitation')
async def pending_invitation(response: Response, user: ReadUser, db: ReadDb, package: Package = None):
    response.headers['Cache-Control'] = 'private, no-store'
    if package != PRODUCTION_PACKAGE:
        return {'code': 200, 'data': {'pending': False}}
    invite = await db.get(CallReviewInvitation, user.user_id)
    return {'code': 200, 'data': {'pending': bool(invite and invite.claimed_at is None)}}


@router.post('/app-review-invitation/claim')
async def claim_invitation(user: WriteUser, db: WriteDb, package: Package = None):
    if package != PRODUCTION_PACKAGE:
        return {'code': 200, 'data': {'granted': False}}
    await lock_account(db, user)
    invite = await db.get(CallReviewInvitation, user.user_id)
    granted = bool(invite and invite.claimed_at is None)
    if granted:
        invite.claimed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    return {'code': 200, 'data': {'granted': granted}}
