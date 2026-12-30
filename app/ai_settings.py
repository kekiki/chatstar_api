from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai_settings import AISettings, default_ai_settings


async def get_ai_settings(db: AsyncSession) -> AISettings:
    # No process cache: admin and API run separately and settings can change
    # while a background task is sleeping or waiting for AI generation.
    return await db.get(AISettings, 1, populate_existing=True) or default_ai_settings()
