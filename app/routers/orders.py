"""
Order routes: create order, query by orderNo, query by userId, verify Google purchase.
"""

import logging
import os
import time
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app import google_play
from app.google_play import GooglePlayError
from app.logging_config import log_event
from app.catalog_availability import request_app_version
from app.database import get_db, get_db_readonly
from app.first_recharge import first_recharge_available
from app.models import Order, User, Product
from app.models.order import ORDER_STATUS_PAID, ORDER_STATUS_FAILED, ORDER_STATUS_REFUNDED, PAYPAL_PROVIDER_ID
from app.models.payment import PayPalCheckout
from app.models.transaction import ASSET_DIAMOND, ASSET_VIP, ASSET_CALL_CARD, ASSET_MATCH_CARD, ASSET_CHAT_CARD, TRANSACTION_PURCHASE
from app.schemas.orders import CreateOrderRequest, VerifyGoogleRequest
from app.security import current_user, current_user_readonly
from app.tools import add_transaction
from app.wallet import locked_wallet
from app.models.task import TYPE_RECHARGE_TIMES, TYPE_UNLOCK_VIP, TYPE_FIRST_RECHARGE
from app.product_selection import get_product_for_order, get_product_for_purchase, select_catalog_products, snapshot_product
from app.payment_channels import GOOGLE_PLAY, package_channels

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["orders"])


def _is_legacy_google_purchase(order: Order, purchase: dict) -> bool:
    """Only allow unbound purchases from before an explicit migration cutoff."""
    try:
        cutoff = int(os.getenv("GOOGLE_PLAY_LEGACY_PROFILE_ID_CUTOFF", ""))
        purchase_time_ms = int(purchase.get("purchaseTimeMillis"))
    except (TypeError, ValueError):
        return False

    return (
        order.created_time is not None
        and 0 < order.created_time < cutoff
        and 0 < purchase_time_ms < cutoff * 1000
    )


@router.get("/order/products")
async def get_products(request: Request, db: AsyncSession = Depends(get_db_readonly, scope="function")):
    """Get product list filtered by package_name from request header."""
    package_name = request.headers.get("package-name")
    if not package_name:
        raise HTTPException(status_code=400, detail="Missing package-name header")
    
    products = await db.scalars(select(Product).where(Product.package_name == package_name))
    available = sorted(select_catalog_products(products, request_app_version(request.headers)),
                       key=lambda product: (product.diamonds or 0, product.vip_days or 0, product.id))
    items = [product.to_dict() for product in available]
    return {"code": 200, "data": items}


@router.post("/order/create")
async def create_order(request: Request, data: CreateOrderRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db, scope="function")):
    """Create a new order record."""
    package_name = request.headers.get("package-name")
    if not package_name:
        raise HTTPException(status_code=400, detail="Missing package_name header")
    if GOOGLE_PLAY not in await package_channels(db, package_name):
        log_event(logger, logging.WARNING, 'order.create.rejected', reason='channel_unavailable',
                  package_name=package_name, sku=data.sku, product_type=data.type)
        raise HTTPException(403, "Google Play is not enabled for this package")
    if data.type == 1:
        account = await locked_wallet(db, user.user_id)
        if not account or not await first_recharge_available(db, account):
            log_event(logger, logging.WARNING, 'order.create.rejected', reason='first_recharge_unavailable',
                      package_name=package_name, sku=data.sku, product_type=data.type)
            raise HTTPException(409, 'First recharge is no longer available')
    
    now = datetime.now()
    order_no = f"{now.strftime('%Y%m%d%H%M%S')}{now.microsecond}"
    agent = request.headers.get("user-agent")

    order = Order(
        package_name=package_name,
        user_id=user.user_id,
        transaction_no=order_no,
        order_no=order_no,
        sku=data.sku,
        type=data.type,
        pp_id=1,
        anchor_id=data.anchor_id,
        path=data.path,
        order_status=0,
        agent=agent,
        created_time=int(time.time()),
    )
    product = await get_product_for_purchase(db, package_name, data.sku, data.type, request_app_version(request.headers))
    if product is None:
        raise HTTPException(404, 'Product is not available')
    order.product_snapshot = snapshot_product(product)
    db.add(order)
    await db.flush()
    log_event(logger, logging.INFO, "order.created", order_no=order.order_no, user_id=user.user_id,
              package_name=order.package_name, sku=order.sku, product_type=order.type)
    return {"code": 200, "data": order.to_dict()}

@router.get("/user/orders")
async def get_user_orders(
    user: User = Depends(current_user_readonly),
    db: AsyncSession = Depends(get_db_readonly, scope="function"),
    page: int = Query(default=1, ge=1, description="Page number"),
    page_size: int = Query(default=20, ge=1, le=100, description="Items per page"),
):
    """Get paginated orders for the current user, sorted by created_time desc."""
    base_query = select(Order).where(Order.user_id == user.user_id)
    total_result = await db.execute(select(func.count()).select_from(base_query.subquery()))
    total = total_result.scalar() or 0
    result = await db.execute(
        base_query.add_columns(PayPalCheckout.amount_cents, PayPalCheckout.diamonds, PayPalCheckout.benefits)
        .outerjoin(PayPalCheckout, PayPalCheckout.order_id == Order.id)
        .order_by(Order.created_time.desc()).offset((page - 1) * page_size).limit(page_size)
    )
    items = [dict(order.to_dict(), currency_price=cents / 100, order_diamonds=diamonds,
                  order_vip_days=(benefits or {}).get('vip_days', 0))
             if cents is not None else order.to_dict() for order, cents, diamonds, benefits in result.all()]
    return {
        "code": 200,
        "data": {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": (total + page_size - 1) // page_size,
        },
    }


@router.post("/order/verify")
async def verify_google_order(
    request: Request,
    data: VerifyGoogleRequest,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Verify a Google Play in-app purchase and update order status.

    Requires `GOOGLE_SERVICE_ACCOUNT_FILE` (recommended) or `GOOGLE_ACCESS_TOKEN`
    env var to be configured. Purchase tokens are bound to orders with a unique
    constraint so the same Google purchase can never be replayed on another order.
    """
    if not data.order_no and not data.transaction_no:
        log_event(logger, logging.WARNING, "order.verify.rejected", user_id=user.user_id, reason="missing_order_reference")
        raise HTTPException(
            status_code=400,
            detail="Missing orderNo or transactionNo; the app must send the order reference",
        )

    # 订单必须存在且属于当前用户。transaction_no is passed to Google as
    # obfuscatedProfileId and survives delayed purchase callbacks.
    order_filters = [Order.user_id == user.user_id]
    if data.order_no:
        order_filters.append(Order.order_no == data.order_no)
    if data.transaction_no:
        order_filters.append(Order.transaction_no == data.transaction_no)
    result_order = await db.execute(select(Order).where(*order_filters).with_for_update())
    order = result_order.scalar_one_or_none()
    if not order:
        log_event(logger, logging.WARNING, "order.verify.rejected", user_id=user.user_id, reason="order_not_found")
        raise HTTPException(status_code=404, detail="Order not found")
    if order.pp_id == PAYPAL_PROVIDER_ID:
        raise HTTPException(400, "This is not a Google Play order")

    context = {"order_no": order.order_no, "user_id": user.user_id, "sku": order.sku,
               "package_name": order.package_name}

    def rejected(reason: str) -> None:
        log_event(logger, logging.WARNING, "order.verify.rejected", reason=reason,
                  google_order_id=order.google_order_id, **context)

    header_package_name = request.headers.get("package-name")
    if header_package_name and data.package_name and header_package_name != data.package_name:
        rejected("conflicting_package_names")
        raise HTTPException(status_code=400, detail="Package header does not match the request")

    product_id = data.product_id or order.sku
    package_name = data.package_name or header_package_name or order.package_name

    if data.product_id and order.sku != data.product_id:
        rejected("sku_mismatch")
        raise HTTPException(status_code=400, detail="Product does not match the order")

    if package_name != order.package_name:
        rejected("package_mismatch")
        raise HTTPException(status_code=400, detail="Package does not match the order")

    if order.order_status == ORDER_STATUS_REFUNDED:
        rejected("order_already_refunded")
        raise HTTPException(status_code=409, detail="Order has already been refunded")

    # 仅同一个已验证的 token 可走幂等返回，避免客户端误消耗其他购买。
    if order.order_status == ORDER_STATUS_PAID:
        if order.purchase_token != data.purchase_token:
            rejected("purchase_token_mismatch")
            raise HTTPException(status_code=409, detail="Purchase token does not match the order")
        log_event(logger, logging.INFO, "order.verify.already_verified", google_order_id=order.google_order_id, **context)
        return {"code": 200, "data": {"verified": True, "msg": "Order already verified"}}

    # 防重放：同一 Google 购买凭据只能绑定一个订单
    result_replay = await db.execute(
        select(Order.id).where(Order.purchase_token == data.purchase_token, Order.id != order.id)
    )
    if result_replay.scalar_one_or_none() is not None:
        rejected("purchase_token_reused")
        raise HTTPException(status_code=409, detail="Purchase token already used")

    # 商品按订单类型区分；同一 SKU 在数据库中可能有多种充值类型。
    product = await get_product_for_order(db, order)
    if not product:
        rejected("product_not_found")
        raise HTTPException(status_code=404, detail="Product not found")

    # 调 Google Play Developer API 验证购买
    try:
        result = await google_play.verify_purchase(package_name, product_id, data.purchase_token)
    except GooglePlayError as e:
        log_event(logger, logging.ERROR, "order.verify.google_failed", google_status=e.status_code, **context)
        raise HTTPException(status_code=502, detail="Google purchase verification failed")

    purchase_state = result.get("purchaseState")

    # 订单归属以 Google 的服务端响应为准，不信任客户端的购买数据。
    if "obfuscatedExternalProfileId" in result:
        profile_id = result["obfuscatedExternalProfileId"]
        if not order.transaction_no or profile_id != order.transaction_no:
            rejected("profile_id_mismatch")
            raise HTTPException(status_code=400, detail="Google purchase does not match the order")
    elif purchase_state == google_play.PURCHASE_STATE_PURCHASED:
        if not _is_legacy_google_purchase(order, result):
            rejected("profile_id_missing")
            raise HTTPException(status_code=400, detail="Google purchase is missing the order reference")
        log_event(logger, logging.WARNING, "order.verify.legacy_purchase", **context)

    now_ts = int(time.time())

    if purchase_state == google_play.PURCHASE_STATE_PURCHASED:
        user = await locked_wallet(db, user.user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
        purchased_diamonds = max(0, product.diamonds or 0)
        granted_diamonds = purchased_diamonds + max(0, product.reward_diamonds or 0)
        order.order_status = ORDER_STATUS_PAID
        order.purchase_token = data.purchase_token
        order.google_order_id = google_play.get_purchase_order_id(result) or order.google_order_id
        order.google_granted_diamonds = granted_diamonds
        order.updated_time = now_ts
        db.add(order)
        
        from app.routers.tasks import add_task_progress
        task_type = TYPE_UNLOCK_VIP if order.isVip() else TYPE_RECHARGE_TIMES
        await add_task_progress(db, user.user_id, task_type, 1)
        if user.total == 0:
            await add_task_progress(db, user.user_id, TYPE_FIRST_RECHARGE, 1)

        noti_msg = 'Congratulations! Your recharge was successful.'
        if granted_diamonds > 0:
            user.balance = (user.balance or 0) + granted_diamonds
            user.total = (user.total or 0) + granted_diamonds
            await add_transaction(user, granted_diamonds, asset_type=ASSET_DIAMOND, transaction_type=TRANSACTION_PURCHASE, db=db)
        if purchased_diamonds > 0:
            noti_msg = f'Congratulations! The {purchased_diamonds} diamonds you purchased have also been credited to your account.'

        if product.vip_days and product.vip_days > 0:
            current_expire = user.vip_expire_time or now_ts
            base = max(current_expire, now_ts)
            user.vip_expire_time = base + product.vip_days * 86400
            await add_transaction(user, product.vip_days, asset_type=ASSET_VIP, transaction_type=TRANSACTION_PURCHASE, db=db)
            noti_msg = f'Congratulations! The {product.vip_days}-day VIP subscription you purchased has been credited to your account.'

        if product.call_card_num and product.call_card_num > 0:
            user.call_card_num = (user.call_card_num or 0) + product.call_card_num
            await add_transaction(user, product.call_card_num, asset_type=ASSET_CALL_CARD, transaction_type=TRANSACTION_PURCHASE, db=db)

        if product.match_card_num and product.match_card_num > 0:
            user.match_card_num = (user.match_card_num or 0) + product.match_card_num
            await add_transaction(user, product.match_card_num, asset_type=ASSET_MATCH_CARD, transaction_type=TRANSACTION_PURCHASE, db=db)

        if product.chat_card_num and product.chat_card_num > 0:
            user.chat_card_num = (user.chat_card_num or 0) + product.chat_card_num
            await add_transaction(user, product.chat_card_num, asset_type=ASSET_CHAT_CARD, transaction_type=TRANSACTION_PURCHASE, db=db)
        
        from app.tools import send_system_chat_message
        await send_system_chat_message(db,user.user_id,noti_msg)

        verified = True
    elif purchase_state == google_play.PURCHASE_STATE_CANCELED:
        order.order_status = ORDER_STATUS_FAILED
        order.updated_time = now_ts
        db.add(order)
        verified = False
    else:
        # PURCHASE_STATE_PENDING 或未知状态：保持待支付，不发货
        order.updated_time = now_ts
        db.add(order)
        verified = False

    log_event(logger, logging.INFO, "order.verify.result", outcome="credited" if verified else "not_credited",
              google_order_id=order.google_order_id or google_play.get_purchase_order_id(result),
              purchase_state=purchase_state, order_status=order.order_status,
              diamonds_granted=order.google_granted_diamonds if verified else None, **context)
    return {"code": 200, "data": {"verified": verified, "google": result}}


@router.post("/order/processRefunds")
async def process_google_refunds(request: Request):
    """Manually trigger one Google refund processing pass.

    Requires the `x-cron-secret` header to match the `CRON_SECRET` env var
    (used by external cron / ops tooling). Disabled when CRON_SECRET is unset.
    """
    cron_secret = os.environ.get("CRON_SECRET")
    if not cron_secret:
        raise HTTPException(status_code=503, detail="Refund processing endpoint is disabled")
    if request.headers.get("x-cron-secret") != cron_secret:
        raise HTTPException(status_code=403, detail="Forbidden")

    from app.google_refund import process_refunds_once

    try:
        summary = await process_refunds_once()
    except Exception:
        log_event(logger, logging.ERROR, "refund.reconcile.failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Refund processing failed")
    return {"code": 200, "data": summary}
