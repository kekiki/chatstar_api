"""Compatibility helpers for historical links; new hosts use their original account."""
from sqlalchemy import and_, or_, select

from app.models import HostApplication, User


def host_party(user):
    # No automatic migration of in-place legacy hosts or their financial history.
    return or_(and_(HostApplication.host_account_id == user.id, HostApplication.host_user_id == user.user_id),
               and_(HostApplication.host_account_id.is_(None), HostApplication.account_id == user.id,
                    HostApplication.user_id == user.user_id))


def paired_user_filter(source_id, target_id):
    return select(HostApplication.account_id).where(or_(
        and_(HostApplication.user_id == source_id, HostApplication.host_user_id == target_id),
        and_(HostApplication.host_user_id == source_id, HostApplication.user_id == target_id),
    )).correlate_except(HostApplication).exists()


async def are_paired(db, source_id, target_id):
    return bool(await db.scalar(select(paired_user_filter(source_id, target_id))))


async def hosting_binding(db, user):
    return await db.scalar(select(HostApplication).where(
        HostApplication.host_account_id == user.id, HostApplication.host_user_id == user.user_id))


async def login_binding(db, user):
    # Login may have already read this row while resolving a historical host number.
    return await db.scalar(select(HostApplication).where(
        HostApplication.account_id == user.id, HostApplication.user_id == user.user_id,
        HostApplication.host_account_id.is_not(None)).execution_options(populate_existing=True))


async def identity_flags(db, user):
    """Only include this metadata in private, current-user payloads."""
    from app.host_settlement import HOST_INCOME_STATES

    binding = await hosting_binding(db, user) if user.is_anchor else None
    if binding:
        owner = await db.get(User, binding.account_id)
        return {'has_legacy_linked_profile': True, 'has_host_income': binding.status in HOST_INCOME_STATES,
                'has_password': bool(owner and owner.user_id == binding.user_id and owner.password)}
    app = await db.get(HostApplication, user.id)
    valid_app = app is not None and app.user_id == user.user_id
    legacy = bool(valid_app and app.host_account_id is not None)
    return {'has_legacy_linked_profile': legacy,
            'has_host_income': bool(valid_app and not legacy and app.status in HOST_INCOME_STATES)}


async def linked_host(db, binding, *, lock=False):
    if binding is None or binding.host_account_id is None:
        return None
    return await db.get(User, binding.host_account_id, with_for_update=lock, populate_existing=lock)
