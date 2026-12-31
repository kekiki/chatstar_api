"""Participant-scoped read model for the same committed records used by billing."""
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, or_, select, update

from app.call_fees import CallDebit, MATCH_FREE_SECONDS, period_wallet_income
from app.models import (Call, CallAudit, CallAuditTransaction, CallFeedback, CallGift,
                        GiftCharge, GiftRefund, HostAppointment, HostEarning,
                        RealtimeBilling, SimulatedBilling, Transaction, User)
from app.models.transaction import ASSET_CALL_CARD, ASSET_DIAMOND, ASSET_MATCH_CARD


async def participant_audit(db, ref: str, user_id: int):
    try:
        if ref.startswith('rtc:'):
            condition = CallAudit.rtc_session_id == UUID(ref[4:]).hex
        else:
            call_id = int(ref)
            if not call_id or abs(call_id) > 2147483647:
                raise ValueError
            condition = CallAudit.call_id == call_id if call_id > 0 else CallAudit.id == -call_id
    except ValueError:
        raise HTTPException(404, 'Call not found') from None
    row = await db.scalar(select(CallAudit).where(condition, or_(
        CallAudit.user_id == user_id, (CallAudit.anchor_id == user_id) & (CallAudit.call_type == 'real'),
    )))
    if row is None:
        raise HTTPException(404, 'Call not found')
    return row


async def active_gift_audit(db, ref, sender, receiver):
    audit = await participant_audit(db, ref, sender)
    if audit.user_id != sender or audit.anchor_id != receiver or audit.call_id is None:
        raise HTTPException(409, 'Call is no longer active')
    sqlite = db.get_bind().dialect.name == 'sqlite'
    if audit.rtc_session_id:
        if sqlite:
            await db.execute(update(RealtimeBilling).where(RealtimeBilling.session_id == audit.rtc_session_id)
                             .values(finished=RealtimeBilling.finished))
        meter = await db.get(RealtimeBilling, audit.rtc_session_id, with_for_update=True, populate_existing=True)
        active = meter and not meter.finished and meter.opened and (meter.applied_period or 0) > 0
    else:
        if sqlite:
            await db.execute(update(Call).where(Call.id == audit.call_id).values(updated_time=Call.updated_time))
        call = await db.get(Call, audit.call_id, with_for_update=True, populate_existing=True)
        billing = await db.get(SimulatedBilling, audit.call_id)
        active = call and not call.is_ended and (billing is None or billing.billing_period > 0)
    if not active:
        raise HTTPException(409, 'Call is no longer active')
    return audit


async def billing_state(db, audit):
    meter = await db.get(RealtimeBilling, audit.rtc_session_id) if audit.rtc_session_id else None
    call = await db.get(Call, audit.call_id) if audit.call_id else None
    simulated = await db.get(SimulatedBilling, call.id) if not meter and call else None
    booking = (await db.scalar(select(HostAppointment).where(HostAppointment.rtc_session_id == audit.rtc_session_id))
               if meter and not audit.tracks_assets else None)
    ended = bool(audit.ended_at or (meter and meter.finished) or (call and call.is_ended))
    connected = bool(call and (meter.opened and (meter.applied_period is None or meter.applied_period > 0)
                               if meter else simulated.billing_period > 0 if simulated else True))
    return meter, call, booking, ended, connected


async def earning_amount(db, filter_, kind):
    # Include reversals by their exact source earning IDs, not coincident amounts.
    source = filter_ & (HostEarning.kind == kind)
    originals = select(HostEarning.id).where(source)
    amount = await db.scalar(select(func.sum(HostEarning.diamonds)).where(
        HostEarning.recognized_at.is_not(None),
        or_(source, HostEarning.reversal_of.in_(originals)),
    ))
    return max(0, amount or 0)


async def build_summary(db, audit, viewer_id):
    host = viewer_id == audit.anchor_id
    meter, call, booking, ended, connected = await billing_state(db, audit)
    duration = audit.duration_seconds if ended else None
    if ended and duration is None and call and call.updated_time and meter:
        duration = max(0, int((call.updated_time - call.created_time).total_seconds()))
    feedback = await db.get(CallFeedback, audit.id) if not host else None
    peer_id = audit.user_id if host else audit.anchor_id
    peer = await db.scalar(select(User).where(User.user_id == peer_id))
    result = dict(peer_id=peer_id, host=host, duration_seconds=duration, connected=connected,
                  status='settling', can_rate=ended and connected and not host,
                  stars=feedback.stars if feedback else None, peer=None)
    if peer:
        result['peer'] = dict(user_id=peer_id, nickname=peer.nickname, avatar=peer.resolved_avatar,
                              is_anchor=bool(peer.is_anchor), is_real=bool(peer.is_real), gender=peer.gender)
    if not ended or (booking and booking.settled_at is None):
        return result
    gifts = (await db.execute(select(CallGift, GiftCharge, Transaction)
        .join(GiftCharge, GiftCharge.gift_record_id == CallGift.gift_record_id)
        .join(Transaction, Transaction.id == GiftCharge.debit_transaction_id)
        .where(CallGift.audit_id == audit.id))).all()
    gift_ids = [link.gift_record_id for link, _, _ in gifts]
    if host:
        gift_keys = [f'gift:{gift_id}' for gift_id in gift_ids]
        managed_gifts = await earning_amount(db, HostEarning.source_key.in_(gift_keys), 'gift') if gift_keys else 0
        result['gift_diamonds'] = sum(link.wallet_income for link, _, _ in gifts) + managed_gifts
        if booking:
            income = await earning_amount(db, HostEarning.source_key == f'booking:{booking.id}', 'call')
        elif meter and meter.host_usd_managed:
            income = await earning_amount(db, HostEarning.source_key.startswith(f'call:{meter.session_id}:'), 'call')
        elif not connected or (meter and not meter.credits_host_wallet):
            income = 0
        elif meter and meter.billing_period is not None:
            _, income = period_wallet_income(
                CallDebit(meter.first_asset, meter.first_amount, meter.first_seconds), meter.price,
                is_match=meter.is_match, periods=meter.applied_period or 0,
                first_seconds=meter.first_seconds or (MATCH_FREE_SECONDS if meter.is_match else 60),
                duration=duration or 0,
            )
        else:
            return {**result, 'status': 'unavailable'}
        return {**result, 'status': 'settled', 'call_diamonds': income,
                'earnings_recorded': bool(booking or managed_gifts or (meter and meter.host_usd_managed))}
    refunded = (await db.scalar(select(func.sum(Transaction.amount))
        .join(GiftRefund, GiftRefund.transaction_id == Transaction.id)
        .where(GiftRefund.gift_record_id.in_(gift_ids)))) if gift_ids else 0
    result['gift_diamonds'] = max(0, sum(-(txn.amount or 0) for _, _, txn in gifts) - (refunded or 0))
    if booking:
        return {**result, 'status': 'settled', 'call_diamonds': booking.charged_diamonds or 0,
                'call_cards': 0, 'match_cards': 0}
    if not audit.tracks_assets:
        return {**result, 'status': 'unavailable'}
    txns = (await db.execute(select(Transaction.asset_type, func.sum(Transaction.amount))
        .join(CallAuditTransaction, CallAuditTransaction.transaction_id == Transaction.id)
        .where(CallAuditTransaction.call_audit_id == audit.id, Transaction.user_id == viewer_id)
        .group_by(Transaction.asset_type))).all()
    net = {asset: max(0, -(amount or 0)) for asset, amount in txns}
    # Some older captures were never linked to the wallet entries. Do not claim they were free.
    if not txns and call and call.is_paid:
        return {**result, 'status': 'unavailable'}
    return {**result, 'status': 'settled', 'call_diamonds': net.get(ASSET_DIAMOND, 0),
            'call_cards': net.get(ASSET_CALL_CARD, 0), 'match_cards': net.get(ASSET_MATCH_CARD, 0)}
