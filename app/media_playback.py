"""Resolve managed R2 media without making its delivery host persistent.

Keep equivalent rules in the API and admin, which deploy independently.
"""
from urllib.parse import quote, unquote, urlsplit

from app import config


def _http_url(value):
    try:
        parsed = urlsplit(value)
        if (parsed.scheme in ('http', 'https') and parsed.hostname
                and parsed.username is None and parsed.password is None
                and not parsed.query and not parsed.fragment
                and '?' not in value and '#' not in value
                and '\\' not in parsed.netloc):
            port = parsed.port
            if port is None:
                port = 443 if parsed.scheme == 'https' else 80
            origin = (parsed.scheme, parsed.hostname, port)
            return origin, parsed.path
    except (ValueError, TypeError):
        pass
    return None


def is_valid_object_key(key: str | None) -> bool:
    return (key is not None and bool(key) and all(part not in ('', '.', '..') for part in key.split('/'))
            and not any(ord(char) < 32 or ord(char) == 127 or char == '\\' for char in key))


def managed_object_key(url):
    """Extract a raw object key only from a configured, queryless bucket URL."""
    if not url:
        return None
    # urllib strips certain ASCII controls before splitting; don't silently change keys.
    if url != url.strip() or any(ord(char) < 32 or ord(char) == 127 for char in url):
        return None
    parsed = _http_url(url)
    if parsed is None:
        return None
    origin, path = parsed
    bases = (config.MEDIA_PLAYBACK_BASE_URL, config.R2_PUBLIC_DOMAIN, *config.MEDIA_LEGACY_BASE_URLS)
    prefixes = []
    for base in bases:
        parsed_base = _http_url(base)
        if parsed_base and parsed_base[0] == origin:
            prefix = parsed_base[1].rstrip('/') + '/'
            if path.startswith(prefix):
                prefixes.append(prefix)
    if not prefixes:
        return None
    try:
        key = unquote(path[len(max(prefixes, key=len)):], errors='strict')
    except UnicodeError:
        return None
    return key if is_valid_object_key(key) else None


def playback_url(object_key, legacy_url, *, allow_legacy_rewrite):
    key = object_key or (managed_object_key(legacy_url) if allow_legacy_rewrite else None)
    if not is_valid_object_key(key):
        return legacy_url or ''
    return f"{config.MEDIA_PLAYBACK_BASE_URL.rstrip('/')}/{quote(key, safe='/')}"


def public_asset_url(url):
    """Rebase known, unsigned R2 assets while preserving non-R2 and empty values."""
    key = managed_object_key(url)
    return r2_public_url(key) if key else url


def r2_public_url(key):
    return f"{config.R2_PUBLIC_DOMAIN.rstrip('/')}/{quote(key, safe='/')}"


def protected_video_key(object_key, legacy_url, *, private_storage=False):
    if private_storage:
        return object_key if is_valid_object_key(object_key) else None
    key = object_key or managed_object_key(legacy_url)
    return key if key in config.PRIVATE_PLAYBACK_OBJECT_KEYS else None
