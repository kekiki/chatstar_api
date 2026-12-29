"""VIP quick-match preferences shared by real-time and playback selection."""
from functools import lru_cache
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, literal, or_

from app.ip_location.country_names import country_filter_labels
from app.models.user import User


NO_FILTERED_MATCH = 2002

# These presets refer to profile countries, never inferred ethnicity or IP.
# India and Arab countries also have their own shortcuts and may overlap a region.
_REGION_COUNTRIES = {
    'asian': 'AF AM AZ BD BH BN BT CN CY GE HK ID IL IN IQ IR JO JP KG KH KP KR KW KZ LA LB LK MM MN MO MV MY NP OM PH PK PS QA SA SG SY TH TJ TL TM TR TW UZ VN YE AE',
    'latino': 'AR BO BR CL CO CR CU DO EC GT HN HT MX NI PA PE PR PY SV UY VE',
    'african': 'AO BF BI BJ BW CD CF CG CI CM CV DJ DZ EG EH ER ET GA GH GM GN GQ GW KE KM LR LS LY MA MG ML MR MU MW MZ NA NE NG RW SC SD SL SN SO SS ST SZ TD TG TN TZ UG ZA ZM ZW',
    'europe': 'AD AL AT AX BA BE BG BY CH CZ DE DK EE ES FI FO FR GB GG GI GR HR HU IE IM IS IT JE LI LT LU LV MC MD ME MK MT NL NO PL PT RO RS RU SE SI SJ SK SM UA VA XK',
    'arab': 'AE BH DJ DZ EG IQ JO KM KW LB LY MA MR OM PS QA SA SD SO SY TN YE',
    'indian': 'IN',
}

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
    region: Literal['asian', 'latino', 'african', 'europe', 'arab', 'indian'] | None = None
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
    if filters is None or not filters.active:
        return None
    if not user.is_vip:
        raise HTTPException(403, 'VIP required for match filters')
    return filters


@lru_cache(maxsize=len(_REGION_COUNTRIES))
def _region_labels(region: str) -> tuple[str, ...]:
    return tuple(sorted({label.lower() for code in _REGION_COUNTRIES[region].split()
                         for label in country_filter_labels(code)}))


def apply_match_filters(query, filters: MatchFilters | None):
    if filters is None:
        return query
    if ((filters.age_min is not None and filters.age_min > 18)
            or (filters.age_max is not None and filters.age_max < 60)):
        query = query.where(User.age.between(filters.age_min or 18, filters.age_max or 60))
    if filters.region is not None:
        query = query.where(func.lower(func.trim(User.country)).in_(_region_labels(filters.region)))
    if filters.style is not None:
        tags = func.lower(func.replace(func.replace(func.replace(
            func.coalesce(User.tags, ''), '，', ','), ' ', ''), '　', ''))
        tokens = literal(',') + tags + literal(',')
        query = query.where(or_(*(tokens.contains(f',{tag},', autoescape=True)
                                  for tag in _STYLE_TAGS[filters.style])))
    return query
