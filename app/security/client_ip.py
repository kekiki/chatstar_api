"""Resolve the login IP from the configured ingress, not arbitrary headers."""

import os
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network

from fastapi import HTTPException, Request


TRUST_FLY_PROXY = os.getenv("LOGIN_TRUST_FLY_PROXY") == "1"
CLOUDFLARE_NETWORKS = tuple(
    ip_network(network) for network in os.getenv("LOGIN_CLOUDFLARE_NETWORKS", "").split()
)


def _single_header(request: Request, name: str) -> str:
    values = request.headers.getlist(name)
    return values[0].strip() if len(values) == 1 else ""


def _parse_ip(value: str) -> IPv4Address | IPv6Address:
    try:
        return ip_address(value)
    except ValueError as exc:
        raise HTTPException(400, "Unable to determine client IP") from exc


def _unmap_ipv4(address: IPv4Address | IPv6Address) -> IPv4Address | IPv6Address:
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def login_client_ip(request: Request) -> str:
    if TRUST_FLY_PROXY:
        # Enable only behind Fly's HTTP ingress, which sets Fly-Client-IP.
        client_ip = _single_header(request, "fly-client-ip")
        peer = _unmap_ipv4(_parse_ip(client_ip))
        if any(peer in network for network in CLOUDFLARE_NETWORKS):
            client_ip = _single_header(request, "cf-connecting-ip")
    else:
        # An ASGI server may already have resolved this through trusted proxies.
        client_ip = request.client.host if request.client else ""
    _parse_ip(client_ip)
    return client_ip.partition("%")[0]


def ip_list_keys(client_ip: str) -> set[str]:
    """Compare common spellings without changing existing blacklist records."""
    address = _unmap_ipv4(ip_address(client_ip))
    keys = {client_ip, str(address), address.exploded}
    if address.version == 4:
        mapped = IPv6Address(f"::ffff:{address}")
        keys.update((str(mapped), mapped.exploded, f"::ffff:{address}"))
    return keys
