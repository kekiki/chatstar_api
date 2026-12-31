"""Party tab and per-recorded-video playback settings.

The settings live in the existing ``app_config`` table so operations can
change Party without an API deployment.  Pricing overrides are keyed by media
ID; a video without an override uses the configured default.
"""
from __future__ import annotations

from typing import Any
import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_config import AppConfig

PARTY_CONFIG_KEY = "party_v1"
DEFAULT_PARTY_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "show_real_online": True,
    "show_recorded": True,
    "recorded_default": {
        "mode": "paid",  # paid | free | vip_free
        "free_seconds": 30,
        "price_multiplier_bps": 12000,  # 1.2x
    },
    "recorded_videos": {},  # {"media_id": {"mode", "free_seconds", "price_multiplier_bps"}}
}
VALID_PRICING_MODES = {"paid", "free", "vip_free"}


def _normalize_video_settings(value: object, fallback: dict[str, Any]) -> dict[str, Any]:
    source = value if isinstance(value, dict) else {}
    settings = dict(fallback)
    mode = str(source.get("mode", settings["mode"])).strip().lower()
    settings["mode"] = mode if mode in VALID_PRICING_MODES else settings["mode"]
    try:
        settings["free_seconds"] = max(0, min(3600, int(source.get("free_seconds", settings["free_seconds"]))))
    except (TypeError, ValueError):
        settings["free_seconds"] = fallback["free_seconds"]
    try:
        settings["price_multiplier_bps"] = max(
            0, min(500000, int(source.get("price_multiplier_bps", settings["price_multiplier_bps"])))
        )
    except (TypeError, ValueError):
        settings["price_multiplier_bps"] = fallback["price_multiplier_bps"]
    return settings


def normalize_party_settings(value: object) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            value = None
    source = value if isinstance(value, dict) else {}
    settings = {
        "enabled": bool(source.get("enabled", DEFAULT_PARTY_SETTINGS["enabled"])),
        "show_real_online": bool(source.get("show_real_online", DEFAULT_PARTY_SETTINGS["show_real_online"])),
        "show_recorded": bool(source.get("show_recorded", DEFAULT_PARTY_SETTINGS["show_recorded"])),
    }
    default = _normalize_video_settings(source.get("recorded_default"), DEFAULT_PARTY_SETTINGS["recorded_default"])
    # Accept the earlier flat shape as a migration path.
    if "recorded_pricing_mode" in source or "free_seconds" in source or "price_multiplier_bps" in source:
        default = _normalize_video_settings({
            "mode": source.get("recorded_pricing_mode", default["mode"]),
            "free_seconds": source.get("free_seconds", default["free_seconds"]),
            "price_multiplier_bps": source.get("price_multiplier_bps", default["price_multiplier_bps"]),
        }, default)
    settings["recorded_default"] = default
    overrides = source.get("recorded_videos")
    settings["recorded_videos"] = {
        str(media_id): _normalize_video_settings(config, default)
        for media_id, config in overrides.items()
    } if isinstance(overrides, dict) else {}
    return settings


async def get_party_settings(db: AsyncSession, package_name: str | None) -> dict[str, Any]:
    if not package_name:
        return normalize_party_settings(None)
    raw = await db.scalar(
        select(AppConfig.value)
        .where(AppConfig.package_name == package_name, AppConfig.key == PARTY_CONFIG_KEY)
        .order_by(AppConfig.id.desc())
        .limit(1)
    )
    return normalize_party_settings(raw)


def recorded_settings_for_media(settings: dict[str, Any], media_id: int | None) -> dict[str, Any]:
    default = settings.get("recorded_default", DEFAULT_PARTY_SETTINGS["recorded_default"])
    if media_id is None:
        return dict(default)
    override = settings.get("recorded_videos", {}).get(str(media_id))
    return dict(override or default)


def recorded_call_price(base_price: int | None, pricing: dict[str, Any]) -> int:
    """Return the configured per-minute recorded-video price in diamonds."""
    try:
        base = max(0, int(base_price or 0))
    except (TypeError, ValueError):
        base = 0
    multiplier = max(0, int(pricing.get("price_multiplier_bps", 12000)))
    return (base * multiplier + 5000) // 10000


def recorded_is_free_for_viewer(viewer: Any, pricing: dict[str, Any]) -> bool:
    mode = pricing.get("mode", "paid")
    return mode == "free" or (mode == "vip_free" and bool(getattr(viewer, "is_vip", False)))
