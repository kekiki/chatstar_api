"""Lock the credential owner first, then its optional hosting identity."""
from fastapi import HTTPException
from sqlalchemy import select

from app.host_identity import hosting_binding, linked_host, login_binding
from app.models import User
from app.security.android_restore import begin_auth_write, locked_user
from app.security.jwt import _extract_token, decode_login_token


async def lock_login_pair(db, owner):
    owner = await db.get(User, owner.id, with_for_update=True, populate_existing=True)
    binding = await login_binding(db, owner) if owner else None
    host = await linked_host(db, binding, lock=True)
    if host and (host.user_id != binding.host_user_id or not host.is_anchor):
        host = None
    return owner, host, binding


async def lock_identity_session(db, authorization):
    uid, sid = decode_login_token(_extract_token(authorization))
    await begin_auth_write(db)
    actor = await db.scalar(select(User).where(User.user_id == uid))
    if actor is None:
        raise HTTPException(401, 'Login session is no longer active')
    binding = await hosting_binding(db, actor)
    if binding:
        owner = await db.get(User, binding.account_id, with_for_update=True, populate_existing=True)
        if not owner or owner.user_id != binding.user_id:
            raise HTTPException(401, 'Login session is no longer active')
        owner, host, binding = await lock_login_pair(db, owner)
    else:
        owner = await locked_user(db, uid)
        if owner is None:
            raise HTTPException(401, 'Login session is no longer active')
        owner, host, binding = await lock_login_pair(db, owner)
    actor = owner if owner.user_id == uid else host
    if actor is None or actor.user_id != uid or actor.login_session_id != sid:
        raise HTTPException(401, 'Login session is no longer active')
    return owner, host, binding, actor


def clear_identity_sessions(*identities):
    revoked = []
    for user in identities:
        if user is not None:
            if user.login_session_id:
                revoked.append((user.user_id, user.login_session_id))
            user.login_session_id = user.firebase_token = None
    return revoked
