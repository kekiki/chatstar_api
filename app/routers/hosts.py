"""Recruitment, agreement acceptance and private settlement data for the signed-in host."""
import datetime as dt
from html import escape
from typing import Annotated, Literal
import re

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, StrictBool, StringConstraints
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.database import get_db, get_db_readonly
from app.host_agreement import PUBLIC_URL, VERSION_PATTERN, acceptance_data, current_agreement, matching_acceptance
from app.host_booking_schedule import enabled as schedule_enabled
from app.host_guild import active_membership
from app.host_identity import host_party, hosting_binding
from app.host_income_fx import host_income_amount, stored_host_income_quote
from app.host_settlement import HOST_INCOME_STATES, MIN_PAYOUT_CENTS, MICROS_PER_CENT, TZ, lock_host_close, share_micros, utcnow
from app.models import (GuildSettlementStatement, HostAgreementAcceptance, HostApplication, HostEarning,
                        HostEarningAllocation, HostGuild, HostGuildMembership, HostPayout, HostSettlementConfig, User)
from app.security import current_user, current_user_readonly
from app.wallet import locked_wallet

router = APIRouter(prefix='/api/host', tags=['hosts'])
public_router = APIRouter(include_in_schema=False)
Email = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=254)]
Version = Annotated[str, StringConstraints(pattern=VERSION_PATTERN)]


class AcceptAgreement(BaseModel):
    model_config = ConfigDict(extra='forbid')

    version: Version
    sha256: Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{64}$')]
    accepted: StrictBool


class Apply(BaseModel):
    model_config = ConfigDict(extra='forbid')

    country: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=80)]
    languages: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
    contact_email: Email
    paypal_email: Email
    adult: StrictBool
    agreement: AcceptAgreement


class PayPal(BaseModel):
    email: Email


def email_value(value: str) -> str:
    if not re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+', value):
        raise HTTPException(422, 'Enter a valid email address')
    return value


def ok(data):
    return {'code': 200, 'data': data}


async def owned_application(db, user):
    app = await db.get(HostApplication, user.id)
    if app is not None and app.user_id == user.user_id:
        return app
    return await hosting_binding(db, user) if user.is_anchor else None


async def lock_account(db, user):
    # Serialize duplicate submissions and account deletion via the user's row.
    wallet = await locked_wallet(db, user.user_id)
    if wallet is None or wallet.id != user.id:
        raise HTTPException(404, 'Account not found')
    return wallet


@router.get('')
async def overview(response: Response, user: User = Depends(current_user_readonly),
                   db: AsyncSession = Depends(get_db_readonly, scope='function')):
    response.headers['Cache-Control'] = 'no-store'
    config = await db.get(HostSettlementConfig, 1)
    app = await owned_application(db, user)
    agreement = await current_agreement(db)
    accepted = None
    linked = app is not None and app.host_account_id is not None
    on_host = linked and app.host_account_id == user.id
    if app and (not linked or on_host):
        signer = await db.get(User, app.account_id) if on_host else user
        if signer and signer.user_id == app.user_id:
            accepted = await matching_acceptance(db, signer, agreement)
    has_paypal = bool(app and app.paypal_email and (app.status != 'approved' or
                      (accepted and app.paypal_agreement_version == accepted.version)))
    rejection_reason = (app.rejection_reason if app and app.status == 'rejected' and
                        app.account_id == user.id and app.user_id == user.user_id else None)
    return ok({'recruiting': bool(config and config.recruiting and agreement), 'already_host': bool(user.is_anchor),
               'status': app.status if app else None,
               'booking_schedule_enabled': bool(schedule_enabled() and user.is_anchor and user.is_real
                                                and user.is_review is False and (not app or app.status == 'active')),
               'rejection_reason': rejection_reason,
               'has_host_income': bool(app and (not linked or on_host) and app.status in HOST_INCOME_STATES),
               'agreement': agreement_data(agreement) if agreement else None,
               'agreement_acceptance': acceptance_data(accepted),
               'paypal_on_file': has_paypal})


def agreement_data(agreement):
    return {'version': agreement.version, 'sha256': agreement.sha256, 'public_url': PUBLIC_URL}


@public_router.get('/host-agreement/', response_class=HTMLResponse)
async def public_agreement(db: AsyncSession = Depends(get_db_readonly, scope='function')):
    agreement = await current_agreement(db)
    content = (f'<p>Current version: {escape(agreement.version)}</p>'
               f'<div class="agreement">{escape(agreement.body)}</div>' if agreement else
               '<p>No host agreement has been published yet.</p>')
    return HTMLResponse(f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>ChatStar Host Cooperation Agreement</title>
<style>
body {{ font: 1rem/1.6 system-ui, sans-serif; color: #212529; background: #fff; margin: 0; }}
main {{ max-width: 48rem; margin: 0 auto; padding: 2rem 1rem; }}
.agreement {{ white-space: pre-wrap; overflow-wrap: anywhere; }}
</style></head><body><main><h1>ChatStar Host Cooperation Agreement</h1>
{content}<p><a href="https://chatstarapp.xyz/privacy_policy.html">Privacy Policy</a></p></main></body></html>''',
                        status_code=200 if agreement else 404, headers={'Cache-Control': 'no-store'})


@router.get('/agreement/{version}')
async def read_agreement(version: Version, response: Response, user: User = Depends(current_user_readonly),
                         db: AsyncSession = Depends(get_db_readonly, scope='function')):
    response.headers['Cache-Control'] = 'no-store'
    agreement = await current_agreement(db)
    if not agreement or agreement.version != version:
        raise HTTPException(404, 'Agreement not found')
    return ok({**agreement_data(agreement), 'body': agreement.body})


async def record_acceptance(db, user, agreement):
    record = await matching_acceptance(db, user, agreement)
    if record is None:
        record = HostAgreementAcceptance(account_id=user.id, user_id=user.user_id,
                                         version=agreement.version, sha256=agreement.sha256, accepted_at=utcnow())
        db.add(record)
    return record


@router.post('/agreement/accept')
async def accept_agreement(data: AcceptAgreement, user: User = Depends(current_user),
                           db: AsyncSession = Depends(get_db, scope='function')):
    user = await lock_account(db, user)
    app = await owned_application(db, user)
    if not app or app.status != 'approved' or user.is_anchor or user.is_review:
        raise HTTPException(409, 'Only initially approved applicants may accept the agreement')
    if not data.accepted:
        raise HTTPException(422, 'Active acceptance is required')
    await lock_host_close(db)
    agreement = await current_agreement(db)
    if agreement is None or (data.version, data.sha256) != (agreement.version, agreement.sha256):
        raise HTTPException(409, 'The agreement has changed. Read the current version and try again')
    record = await record_acceptance(db, user, agreement)
    return ok({'agreement_acceptance': acceptance_data(record)})


@router.post('/apply')
async def apply(data: Apply, user: User = Depends(current_user),
                db: AsyncSession = Depends(get_db, scope='function')):
    user = await lock_account(db, user)
    if not data.adult:
        raise HTTPException(422, 'You must be 18 or older to apply')
    if not data.agreement.accepted:
        raise HTTPException(422, 'Active acceptance is required')
    app = await owned_application(db, user)
    if user.is_anchor or user.is_review or (app and app.host_account_id is not None):
        raise HTTPException(409, 'This account cannot apply for hosting')
    if app and app.status == 'pending':
        return ok({'status': 'pending'})
    if app and app.status not in ('withdrawn', 'rejected'):
        raise HTTPException(409, 'This account already has a host application')
    config = await lock_host_close(db)
    agreement = await current_agreement(db)
    if not config or not config.recruiting or agreement is None:
        raise HTTPException(409, 'Recruitment is currently closed')
    if (data.agreement.version, data.agreement.sha256) != (agreement.version, agreement.sha256):
        raise HTTPException(409, 'The agreement has changed. Read the current version and try again')
    contact_email, paypal_email = email_value(data.contact_email), email_value(data.paypal_email)
    await record_acceptance(db, user, agreement)
    if app is None:
        app = HostApplication(account_id=user.id, user_id=user.user_id)
        db.add(app)
    app.country, app.languages, app.contact_email = data.country, data.languages, contact_email
    app.paypal_email, app.paypal_agreement_version = paypal_email, agreement.version
    app.status, app.updated_at, app.reviewed_by = 'pending', utcnow(), None
    app.rejection_reason = None
    return ok({'status': app.status})


@router.post('/withdraw')
async def withdraw(user: User = Depends(current_user), db: AsyncSession = Depends(get_db, scope='function')):
    await lock_account(db, user)
    app = await owned_application(db, user)
    if not app or app.status != 'pending':
        raise HTTPException(409, 'Only pending applications may be withdrawn')
    app.status, app.updated_at, app.contact_email = 'withdrawn', utcnow(), None
    app.paypal_email = app.paypal_agreement_version = None
    return ok({'status': app.status})


@router.post('/paypal')
async def save_paypal(data: PayPal, user: User = Depends(current_user),
                      db: AsyncSession = Depends(get_db, scope='function')):
    await lock_account(db, user)
    app = await owned_application(db, user)
    if not app or app.status != 'approved':
        raise HTTPException(409, 'PayPal details may only be entered after approval and before activation')
    await lock_host_close(db)
    agreement = await current_agreement(db)
    if not await matching_acceptance(db, user, agreement):
        raise HTTPException(409, 'Accept the current agreement before saving PayPal details')
    app.paypal_agreement_version = agreement.version
    app.paypal_email, app.updated_at = email_value(data.email), utcnow()
    return ok({'paypal_on_file': True})


@router.post('/exit')
async def request_exit(user: User = Depends(current_user),
                       db: AsyncSession = Depends(get_db, scope='function')):
    user = await lock_account(db, user)
    app = await owned_application(db, user)
    if not app or app.status not in HOST_INCOME_STATES or (app.host_account_id and app.host_account_id != user.id):
        raise HTTPException(409, 'No hosting cooperation to end')
    if app.status in ('active', 'paused'):
        await lock_host_close(db)
        if await active_membership(db, user):
            raise HTTPException(409, 'End the guild contract before ending hosting')
        app.status = 'exiting'
        app.exit_requested_at = app.updated_at = utcnow()
    return ok({'status': app.status})


def _payout_response(row):
    return {'month': row.month, 'gross_cents': row.gross_cents, 'fee_cents': row.fee_cents,
            'due_on': row.due_on, 'status': row.status, 'is_final': row.is_final,
            'net_cents': row.gross_cents - row.fee_cents if row.fee_cents is not None else None}


_INCOME_KINDS = ('task', 'call', 'gift', 'refund')
_ACTIVITY_PAGE_SIZE = 25


def _income_month(month):
    if month is None:
        return None
    start = dt.datetime.strptime(month, '%Y-%m').replace(tzinfo=TZ)
    end = (start + dt.timedelta(days=32)).replace(day=1)
    return tuple(value.astimezone(dt.timezone.utc).replace(tzinfo=None) for value in (start, end))


def _activity_month_filter(latest_at, month_range):
    # Assign a complete call to the month of its latest recognized segment.
    return (latest_at >= month_range[0], latest_at < month_range[1]) if month_range else ()


def _recognized_date(value):
    return value.replace(tzinfo=dt.timezone.utc).astimezone(TZ)


async def _direct_income_summary(db, user, recognized, quote):
    billed, awaiting, last_month, final_count = (await db.execute(select(
        func.coalesce(func.sum(HostPayout.gross_cents), 0),
        func.coalesce(func.sum(case((HostPayout.status != 'paid', HostPayout.gross_cents), else_=0)), 0),
        func.max(case((HostPayout.is_final.is_(False), HostPayout.month))),
        func.count(case((HostPayout.is_final.is_(True), 1))),
    ).where(HostPayout.account_id == user.id))).one()
    # Only an issued statement closes out diamonds. Skipped months carry over;
    # sub-cent remainders from issued statements carry forward in USD only.
    unbilled_diamonds = HostEarning.diamonds
    if last_month is not None:
        cutoff = _income_month(last_month)[1]
        unbilled_diamonds = case((HostEarning.recognized_at >= cutoff, HostEarning.diamonds), else_=0)
    rows = (await db.execute(select(
        HostEarning.kind, func.sum(HostEarning.usd_micros), func.sum(HostEarning.diamonds),
        func.sum(unbilled_diamonds),
    ).where(*recognized).group_by(HostEarning.kind))).all()
    def amount(diamonds, micros):
        return {'diamonds': diamonds, 'usd_micros': micros,
                **({'local_minor': quote.minor_units(micros)} if quote else {})}

    values = {key: [0, 0] for key in _INCOME_KINDS}
    for kind, micros, diamonds, _ in rows:
        totals = values.setdefault(kind if kind in _INCOME_KINDS else 'other', [0, 0])
        totals[0] += int(diamonds)
        totals[1] += int(micros)
    total = sum(value[1] for value in values.values())
    unbilled = total // MICROS_PER_CENT - int(billed)
    return {
        'minimum_cents': MIN_PAYOUT_CENTS,
        'unbilled_cents': unbilled,
        'unbilled_diamonds': 0 if final_count else sum(int(row[3]) for row in rows),
        'awaiting_payment_cents': int(awaiting),
        'summary': {
            'total': amount(sum(value[0] for value in values.values()), total),
            'by_kind': {key: amount(*value) for key, value in values.items()},
            **({'fx': quote.metadata(),
                'unbilled_local_minor': quote.minor_units(unbilled * MICROS_PER_CENT),
                'awaiting_payment_local_minor': quote.minor_units(int(awaiting) * MICROS_PER_CENT)} if quote else {}),
        },
    }


def _personal_income_summary(direct_by_kind, allocated_by_kind, quote):
    # Use only the host's actual USD allocations, not the gross earning or
    # guild's commission. Recompute local estimates after summing USD micros.
    totals = {kind: row['usd_micros'] for kind, row in direct_by_kind.items()}
    for kind, micros in allocated_by_kind:
        key = kind if kind in _INCOME_KINDS else 'other'
        totals[key] = totals.get(key, 0) + int(micros)

    def amount(micros):
        return {'usd_micros': micros,
                **({'local_minor': quote.minor_units(micros)} if quote else {})}

    return {'total': amount(sum(totals.values())),
            'by_kind': {kind: amount(micros) for kind, micros in totals.items()}}


@router.get('/call-income-preview')
async def call_income_preview(response: Response, diamonds: Annotated[int, Query(ge=1000, le=100000)],
                              user: User = Depends(current_user_readonly),
                              db: AsyncSession = Depends(get_db_readonly, scope='function')):
    response.headers['Cache-Control'] = 'no-store'
    app = await db.scalar(select(HostApplication).where(host_party(user), HostApplication.status == 'active'))
    if not app or not user.is_real or not user.is_anchor or user.is_review:
        return ok(None)
    config = await db.get(HostSettlementConfig, 1)
    if not config or not config.diamonds_per_usd or config.diamonds_per_usd <= 0:
        return ok(None)
    membership = await active_membership(db, user)
    if membership is not None and membership.guild_commission_bps is None:
        return ok(None)  # Historical guild pool is not the host's direct payout.
    recruiting = app.recruiting_until is not None and app.recruiting_until > utcnow()
    share = config.recruiting_call_share_bps if recruiting else config.call_share_bps
    micros = share_micros(diamonds, config.diamonds_per_usd, share, config.net_revenue_bps)
    return ok(host_income_amount(micros, await stored_host_income_quote(db, app.country)))


@router.get('/income')
async def income(response: Response, page: int = Query(1, ge=1, le=10000),
                 user: User = Depends(current_user_readonly),
                 db: AsyncSession = Depends(get_db_readonly, scope='function'),
                 view: Literal['all', 'summary', 'earnings', 'payouts'] = 'all',
                 kind: Literal['task', 'call', 'gift', 'refund'] | None = None,
                 month: Annotated[str | None, Query(pattern=r'^[12][0-9]{3}-(0[1-9]|1[0-2])$')] = None):
    response.headers['Cache-Control'] = 'no-store'
    app = await owned_application(db, user)
    if not app or app.status not in HOST_INCOME_STATES or (app.host_account_id and app.host_account_id != user.id):
        raise HTTPException(403, 'Host earnings are not available for this account')
    recognized = (HostEarning.account_id == user.id, HostEarning.recognized_at.is_not(None),
                  HostEarning.guild_membership_id.is_(None))
    offset = (page - 1) * _ACTIVITY_PAGE_SIZE
    limit = _ACTIVITY_PAGE_SIZE + 1
    month_range = _income_month(month)
    # Group call segments before paging the ledger (but not when summing cumulative earnings).
    session_id_length = 32
    activity_key = case(
        ((HostEarning.kind == 'call') & HostEarning.source_key.like('call:' + '_' * session_id_length + ':%'),
         func.substr(HostEarning.source_key, 1, len('call:') + session_id_length)),
        else_=HostEarning.source_key,
    ).label('activity_key')
    data = {'currency': 'USD', 'view': view}
    quote = await stored_host_income_quote(db, app.country) if view != 'payouts' else None
    if quote:
        data['fx'] = quote.metadata()
    if view in ('all', 'summary'):
        data.update(await _direct_income_summary(db, user, recognized, quote))
    earnings, payouts = [], []
    if view in ('all', 'earnings'):
        latest_at = func.max(HostEarning.recognized_at).label('recognized_at')
        kind_filter = (HostEarning.kind == kind,) if kind else ()
        earnings = (await db.execute(select(
            HostEarning.kind, func.sum(HostEarning.usd_micros).label('usd_micros'),
            func.sum(HostEarning.diamonds).label('diamonds'), latest_at, activity_key,
        ).where(*recognized, *kind_filter)
         .group_by(HostEarning.kind, 'activity_key')
         .having(*_activity_month_filter(latest_at, month_range)).order_by(
            latest_at.desc(), func.max(HostEarning.id).desc()).offset(offset).limit(limit))).all()
    if view in ('all', 'payouts'):
        bill_filters = [HostPayout.account_id == user.id]
        if month:
            bill_filters.append(HostPayout.month == month)
        payouts = list(await db.scalars(select(HostPayout).where(*bill_filters).order_by(
            HostPayout.is_final.desc(), HostPayout.month.desc(), HostPayout.id.desc()).offset(offset).limit(limit)))
    guild = await guild_income(db, user, activity_key, offset, view=view, kind=kind, month=month, month_range=month_range, quote=quote)
    guild_more = guild.pop('more') if guild else False
    allocated_by_kind = guild.pop('_host_allocated_by_kind', ()) if guild else ()
    if allocated_by_kind:
        data['personal_summary'] = _personal_income_summary(data['summary']['by_kind'], allocated_by_kind, quote)
    return ok({**data,
               'more': len(earnings) == limit or len(payouts) == limit or guild_more,
               **({'guild': guild} if guild else {}),
               'earnings': [{'kind': row.kind, 'usd_micros': int(row.usd_micros), 'diamonds': int(row.diamonds),
                             **({'local_minor': quote.minor_units(row.usd_micros)} if quote else {}),
                             'date': _recognized_date(row.recognized_at).strftime('%Y-%m-%d %H:%M:%S')}
                            for row in earnings[:_ACTIVITY_PAGE_SIZE]],
               'payouts': [_payout_response(row) for row in payouts[:_ACTIVITY_PAGE_SIZE]]})


async def guild_income(db, user, activity_key, offset, *, view='all', kind=None, month=None, month_range=None, quote=None):
    current = await active_membership(db, user)
    if not current and not await db.scalar(select(HostGuildMembership.id).where(
        HostGuildMembership.host_account_id == user.id, HostGuildMembership.host_user_id == user.user_id,
    ).limit(1)):
        return None
    host_allocation = HostEarningAllocation
    statement = GuildSettlementStatement
    bill_filter = (statement.recipient_kind == 'host', statement.recipient_id == user.id)
    data = {'current': {'name': (await db.get(HostGuild, current.guild_id)).name, 'mode': current.mode,
                        'commission_bps': current.guild_commission_bps} if current else None}
    if view in ('all', 'summary'):
        allocated_by_kind = (await db.execute(select(HostEarning.kind, func.sum(host_allocation.usd_micros))
            .select_from(host_allocation).join(HostEarning, HostEarning.id == host_allocation.earning_id, isouter=True)
            .where(host_allocation.recipient_kind == 'host', host_allocation.recipient_id == user.id)
            .group_by(HostEarning.kind))).all()
        total = sum(int(micros) for _, micros in allocated_by_kind)
        billed, pending = (await db.execute(select(
            func.coalesce(func.sum(statement.gross_cents), 0),
            func.coalesce(func.sum(case((statement.status != 'paid', statement.gross_cents), else_=0)), 0),
        ).where(*bill_filter))).one()
        data.update({'_host_allocated_by_kind': allocated_by_kind,
                     'unbilled_cents': total // MICROS_PER_CENT - int(billed),
                     'awaiting_payment_cents': int(pending),
                     **({'unbilled_local_minor': quote.minor_units(total - int(billed) * MICROS_PER_CENT)} if quote else {})})
    bills, ledger = [], []
    limit = _ACTIVITY_PAGE_SIZE + 1
    if view in ('all', 'payouts'):
        filters = list(bill_filter) + ([statement.month == month] if month else [])
        bills = list(await db.scalars(select(statement).where(*filters)
                                      .order_by(statement.month.desc(), statement.id.desc()).offset(offset).limit(limit)))
    if view in ('all', 'earnings'):
        guild_allocation = aliased(HostEarningAllocation)
        eligible = func.coalesce(guild_allocation.eligible_at, host_allocation.eligible_at)
        finalized = func.max(eligible)
        kind_filter = (HostEarning.kind == kind,) if kind else ()
        ledger = (await db.execute(select(
            HostEarning.kind, HostGuild.name, HostGuildMembership.mode, activity_key, finalized.label('date'),
            func.sum(host_allocation.usd_micros).label('host_usd_micros'),
        ).join(HostGuildMembership, HostEarning.guild_membership_id == HostGuildMembership.id)
            .join(HostGuild, HostGuildMembership.guild_id == HostGuild.id)
            .outerjoin(guild_allocation, and_(guild_allocation.earning_id == HostEarning.id, guild_allocation.recipient_kind == 'guild'))
            .outerjoin(host_allocation, and_(host_allocation.earning_id == HostEarning.id,
                                            host_allocation.recipient_kind == 'host', host_allocation.recipient_id == user.id))
            .where(HostEarning.account_id == user.id, HostGuildMembership.host_user_id == user.user_id,
                   or_(guild_allocation.id.is_not(None), host_allocation.id.is_not(None)),
                   *kind_filter)
            .group_by(HostEarning.kind, HostGuild.name, HostGuildMembership.mode, 'activity_key')
            .having(*_activity_month_filter(finalized, month_range))
            .order_by(finalized.desc(), func.max(HostEarning.id).desc()).offset(offset).limit(limit))).all()
    return {**data,
            'payouts': [{'month': b.month, 'gross_cents': b.gross_cents, 'fee_cents': b.fee_cents, 'due_on': b.due_on,
                         'status': b.status, 'net_cents': b.gross_cents - b.fee_cents if b.fee_cents is not None else None}
                        for b in bills[:_ACTIVITY_PAGE_SIZE]],
            'earnings': [{'kind': e.kind, 'guild_name': e.name, 'mode': e.mode, 'host_usd_micros': e.host_usd_micros,
                          **({'local_minor': quote.minor_units(e.host_usd_micros)}
                             if quote and e.host_usd_micros is not None else {}),
                          'date': _recognized_date(e.date).date().isoformat()}
                         for e in ledger[:_ACTIVITY_PAGE_SIZE]],
            'more': len(ledger) == limit or len(bills) == limit}
