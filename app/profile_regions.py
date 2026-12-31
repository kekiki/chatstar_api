"""Region presets based on the country listed in a user's profile."""
from functools import lru_cache
from typing import Literal

from sqlalchemy import func

from app.ip_location.country_names import country_filter_labels
from app.models.user import User


ProfileRegion = Literal['asian', 'latino', 'african', 'europe', 'arab', 'indian']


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


@lru_cache(maxsize=len(_REGION_COUNTRIES))
def _region_labels(region: ProfileRegion) -> tuple[str, ...]:
    return tuple(sorted({label.lower() for code in _REGION_COUNTRIES[region].split()
                         for label in country_filter_labels(code)}))


def profile_region_matches(region: ProfileRegion):
    return func.lower(func.trim(User.country)).in_(_region_labels(region))
