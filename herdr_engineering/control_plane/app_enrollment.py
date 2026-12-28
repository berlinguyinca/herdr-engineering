"""Operator-only native setup. Encode configured addresses, never credentials or device grants."""

from __future__ import annotations

import ipaddress
import re
from functools import lru_cache
from urllib.parse import urlencode, urlsplit

import segno


def _address(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"https?://[a-zA-Z0-9.\-]+(?::[0-9]{1,5})?/?", value
    ):
        raise ValueError("invalid gateway origin")
    url = urlsplit(value)
    host = url.hostname or ""
    if len(host) > 253 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")
    ):
        raise ValueError("invalid gateway name")
    if url.scheme == "http" and not host.endswith(".ts.net"):
        if ipaddress.ip_address(host) not in ipaddress.ip_network("100.64.0.0/10"):
            raise ValueError("use a tailnet address or HTTPS")
    if url.port == 0:
        raise ValueError("invalid gateway port")
    # The native app defaults to 29990 even for a URL with no explicit port.
    port = url.port or (443 if url.scheme == "https" else 80)
    return f"{url.scheme}://{host}:{port}"


@lru_cache(maxsize=128)
def _qr(link: str) -> str:
    return segno.make_qr(link, error="m").png_data_uri(scale=6)


def codes(gateways: dict[str, str] | None) -> list[dict[str, str]]:
    if gateways is None:
        return []
    if not isinstance(gateways, dict):
        raise ValueError("invalid gateway mapping")
    hosts = {}
    for name, value in gateways.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("invalid host name")
        hosts.setdefault(_address(value), name)

    def item(label, addresses):
        link = "herdr://add?" + urlencode([("address", address) for address in addresses])
        return {"label": label, "link": link, "qr": _qr(link)}

    result = [item(name, [address]) for address, name in hosts.items()]
    # Bound combined codes for scanning. Individual codes always remain available.
    if 1 < len(hosts) <= 50 and sum(len(address) + 20 for address in hosts) <= 900:
        result.insert(0, item(f"All {len(hosts)} computers", hosts))
    return result
