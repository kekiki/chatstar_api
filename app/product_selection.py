"""Select catalog revisions for checkout and preserve the selected order terms."""

import logging

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.catalog_availability import product_matches_version
from app.logging_config import log_event
from app.models.product import Product

logger = logging.getLogger(__name__)
ORDER_TERMS = (
    'diamonds', 'reward_diamonds', 'vip_days', 'call_card_num', 'match_card_num', 'chat_card_num',
    'currency_code', 'currency_price',
)


def snapshot_product(product: Product) -> dict:
    return {'product_id': product.id, **{field: getattr(product, field) for field in ORDER_TERMS}}


def _product_key(package_name, sku, type_):
    return select(Product).where(Product.package_name == package_name, Product.sku == sku, Product.type == type_)


def select_catalog_products(products, app_version) -> list[Product]:
    """Resolve version ranges before deduplication; honor a disabled winning row."""
    selected = {}
    for product in sorted(products, key=lambda item: item.id, reverse=True):
        if product_matches_version(product, app_version):
            selected.setdefault((product.sku, product.type), product)
    return [product for product in selected.values() if product.enabled]


async def get_product_for_purchase(db: AsyncSession, package_name, sku, type_, app_version) -> Product | None:
    products = await db.scalars(_product_key(package_name, sku, type_))
    return next(iter(select_catalog_products(products, app_version)), None)


async def get_product_for_order(db: AsyncSession, order) -> Product | None:
    """Use purchased terms even if a product revision has been edited or removed."""
    if order.product_snapshot is not None:
        return Product(id=order.product_snapshot['product_id'], sku=order.sku,
                       package_name=order.package_name, type=order.type,
                       **{field: order.product_snapshot[field] for field in ORDER_TERMS})

    # Legacy orders had no snapshot. Preserve their historical lookup, but
    # never fulfill one using a new catalog revision created after that order.
    query = _product_key(order.package_name, order.sku, order.type).where(or_(
        Product.catalog_created_at.is_(None), Product.catalog_created_at < (order.created_time or 0),
    ))
    products = list(await db.scalars(query.order_by(Product.id.desc()).limit(2)))
    if len(products) > 1:
        log_event(logger, logging.WARNING, 'product.duplicate_match', order_no=order.order_no,
                  sku=order.sku, package_name=order.package_name, product_id=products[0].id)
    return products[0] if products else None
