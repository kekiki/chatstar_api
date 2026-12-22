"""
JWT and password authentication utilities.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import BackgroundTasks, Depends, Header, HTTPException
from jose import JWTError, jwt
from passlib.context import CryptContext
from passlib.exc import UnknownHashError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.activity import schedule_user_activity
from app.config import ALGORITHM, SECRET_KEY, TOKEN_EXPIRE_DAYS
from app.database import get_db, get_db_readonly
from app.models import User

pwd_context = CryptContext(schemes=["pbkdf2_sha256", "bcrypt", "sha256_crypt"], deprecated="auto")
LOGIN_REQUIRED_DETAIL = "Please sign in again"


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return pwd_context.verify(plain, hashed)
    except UnknownHashError:
        return False


def get_hash(password: str) -> str:
    return pwd_context.hash(password)


def create_token(data: dict) -> str:
    expire = datetime.now(timezone.utc) + timedelta(days=TOKEN_EXPIRE_DAYS)
    data.update({"exp": expire})
    return jwt.encode(data, SECRET_KEY, algorithm=ALGORITHM)


def _extract_token(authorization: Optional[str]) -> str:
    if not authorization:
        raise HTTPException(401, "Missing Authorization header")
    if authorization.startswith("Bearer "):
        return authorization[7:]
    return authorization


def decode_login_token(token: str) -> tuple[int, str]:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        session_id = payload.get("sid")
        if not isinstance(session_id, str) or not session_id:
            raise HTTPException(401, LOGIN_REQUIRED_DETAIL)
        return int(payload["sub"]), session_id
    except (JWTError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(401, "Invalid token") from exc


async def _resolve_user(authorization: Optional[str], db: AsyncSession) -> User:
    user_id, session_id = decode_login_token(_extract_token(authorization))
    user = await db.scalar(select(User).where(User.user_id == user_id))
    if user is None or user.login_session_id != session_id:
        raise HTTPException(401, "Login session is no longer active")
    return user


async def current_user(
    background_tasks: BackgroundTasks,
    authorization: str = Header(None, alias="Authorization"),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> User:
    user = await _resolve_user(authorization, db)
    schedule_user_activity(background_tasks, user.user_id, user.is_anchor, user.is_real)
    return user


async def current_user_readonly(
    background_tasks: BackgroundTasks,
    authorization: str = Header(None, alias="Authorization"),
    db: AsyncSession = Depends(get_db_readonly, scope="function"),
) -> User:
    user = await _resolve_user(authorization, db)
    schedule_user_activity(background_tasks, user.user_id, user.is_anchor, user.is_real)
    return user
