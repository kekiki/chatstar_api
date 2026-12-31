"""Current host agreement and consent checks."""
import datetime as dt

from sqlalchemy import select

from app.models import HostAgreement, HostAgreementAcceptance, HostSettlementConfig

# New releases use the explicit host prefix. The legacy ``vN`` form remains
# readable so existing acceptance records and old clients are not invalidated.
VERSION_PATTERN = r'^(?:host-v[1-9][0-9]{0,7}|v[1-9][0-9]{0,7})$'
PUBLIC_URL = 'https://chatstarapp.xyz/host-agreement/'


def acceptance_data(acceptance):
    if acceptance is None:
        return None
    return {'version': acceptance.version, 'public_url': PUBLIC_URL,
            'accepted_at': acceptance.accepted_at.replace(tzinfo=dt.timezone.utc).isoformat()}


async def current_agreement(db):
    return await db.scalar(select(HostAgreement).join(
        HostSettlementConfig, HostSettlementConfig.agreement_version == HostAgreement.version,
    ).where(HostSettlementConfig.id == 1))


async def matching_acceptance(db, user, agreement):
    if agreement is None:
        return None
    record = await db.get(HostAgreementAcceptance, (user.id, user.user_id, agreement.version))
    return record if record and record.sha256 == agreement.sha256 else None
