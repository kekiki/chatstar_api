"""Quick-match preferences shared by real-time and playback selection."""
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, literal, or_

from app.models.user import User
from app.profile_regions import ProfileRegion, profile_region_matches


NO_FILTERED_MATCH = 2002

# Use explicit comma-separated profile tags. Unknown or untagged profiles are
# eligible with no style preference, but never guessed into a specific style.
_STYLE_TAGS = {
    'show': ('show', 'talent', 'talentshow', '才艺', '才艺展示'),
    'chat': ('chat', 'chatting', '聊天'),
    'free': ('casual', '休闲'),
}


class MatchFilters(BaseModel):
    model_config = ConfigDict(extra='forbid')

    age_min: int | None = Field(default=None, ge=18, le=60, strict=True)
    age_max: int | None = Field(default=None, ge=18, le=60, strict=True)
    region: ProfileRegion | None = None
    style: Literal['show', 'chat', 'free'] | None = None

    @model_validator(mode='after')
    def valid_age_range(self):
        if self.age_min is not None and self.age_max is not None and self.age_min > self.age_max:
            raise ValueError('Minimum age cannot exceed maximum age')
        return self

    @property
    def active(self) -> bool:
        return ((self.age_min is not None and self.age_min > 18)
                or (self.age_max is not None and self.age_max < 60)
                or self.region is not None or self.style is not None)


def authorized_match_filters(user: User, filters: MatchFilters | None) -> MatchFilters | None:
    if filters is None:
        return None
    if user.is_anchor and filters.style is not None:
        # Anchors can narrow by age and region, never by profile style tags.
        filters = filters.model_copy(update={'style': None})
    if not filters.active:
        return None
    if not user.is_anchor and not user.is_vip:
        raise HTTPException(403, 'VIP required for match filters')
    return filters


def apply_match_filters(query, filters: MatchFilters | None):
    if filters is None:
        return query
    if ((filters.age_min is not None and filters.age_min > 18)
            or (filters.age_max is not None and filters.age_max < 60)):
        query = query.where(User.age.between(filters.age_min or 18, filters.age_max or 60))
    if filters.region is not None:
        query = query.where(profile_region_matches(filters.region))
    if filters.style is not None:
        tags = func.lower(func.replace(func.replace(func.replace(
            func.coalesce(User.tags, ''), '，', ','), ' ', ''), '　', ''))
        tokens = literal(',') + tags + literal(',')
        query = query.where(or_(*(tokens.contains(f',{tag},', autoescape=True)
                                  for tag in _STYLE_TAGS[filters.style])))
    return query
