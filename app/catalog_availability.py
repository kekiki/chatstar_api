"""App version range checks for catalog selection, not for order fulfillment."""

import re

from starlette.datastructures import Headers

VERSION_PATTERN = re.compile(r'[0-9]+(?:\.[0-9]+){0,3}')


def _parse_version(raw: str) -> tuple[int, ...] | None:
    value = raw.strip()
    if len(value) > 32 or not VERSION_PATTERN.fullmatch(value):
        return None
    parts = tuple(int(part) for part in value.split('.'))
    return parts + (0,) * (4 - len(parts))


def request_app_version(headers: Headers) -> tuple[int, ...] | None:
    version = headers.get('x-app-version')
    if version is None:
        # Older Flutter builds send AppName,Version,BuildNumber,... only.
        agent = headers.get('user-agent', '').split(',', 3)
        if len(agent) >= 3 and agent[0].strip() and agent[2].strip().isascii() and agent[2].strip().isdigit():
            version = agent[1]
    return _parse_version(version) if version is not None else None


def product_matches_version(product, app_version: tuple[int, ...] | None) -> bool:
    minimum = _parse_version(product.start_version or '0')
    maximum = _parse_version(product.end_version or '0')
    if minimum is None or maximum is None:
        return False
    if app_version is None:
        # Unknown versions get the legacy catalog, never products that need a newer UI.
        return not any(minimum)
    return app_version >= minimum and (not any(maximum) or app_version < maximum)
