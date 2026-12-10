"""
SSRF protection & outbound HTTP request guard (`security/input_guard.py`).
Validates URLs against private, loopback, link-local, metadata, and CGNAT IP ranges
using DNS resolution and manual redirect hop checking.
"""
from __future__ import annotations

import ipaddress
import socket
from typing import Iterable, Optional
from urllib.parse import urljoin, urlsplit

import httpx

_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
    "metadata.goog",
    "169.254.169.254",
    "100.100.100.200",
}

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_forbidden_ip(ip_obj.ipv4_mapped)
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return True
    return False


def validate_safe_public_url(
    url: str,
    *,
    allowed_schemes: Iterable[str] = ("http", "https"),
    resolve_dns: bool = True,
) -> str:
    """
    Validates that `url` targets a public HTTP(S) endpoint and not localhost,
    link-local/metadata (169.254.169.254), or private/internal network space.
    Raises ValueError on any unsafe URL.
    """
    cleaned = (url or "").strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError("Invalid or empty URL.")

    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in set(allowed_schemes):
        raise ValueError(f"Unsupported URL scheme: {scheme or 'none'}.")
    if parsed.username or parsed.password:
        raise ValueError("URL credentials are not permitted.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("URL is missing a hostname.")

    if (
        hostname in _BLOCKED_HOSTNAMES
        or hostname.endswith(".local")
        or hostname.endswith(".internal")
        or hostname.endswith(".localhost")
    ):
        raise ValueError(f"Blocked internal/metadata hostname: {hostname}")

    # Direct IP literal check before DNS
    try:
        ip_literal = ipaddress.ip_address(hostname)
        if _is_forbidden_ip(ip_literal):
            raise ValueError(f"Blocked non-public IP target: {hostname}")
        return cleaned
    except ValueError as exc:
        if "Blocked non-public IP target" in str(exc):
            raise

    if not resolve_dns:
        return cleaned

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Unable to resolve target host safely: {hostname}") from exc

    if not addr_infos:
        raise ValueError(f"No DNS addresses resolved for host: {hostname}")

    for _, _, _, _, sockaddr in addr_infos:
        raw_ip = sockaddr[0].split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise ValueError(f"Invalid resolved IP address for {hostname}") from exc
        if _is_forbidden_ip(ip_obj):
            raise ValueError(f"Blocked SSRF target IP ({raw_ip}) resolved for {hostname}")

    return cleaned


async def safe_fetch_url(
    url: str,
    *,
    method: str = "GET",
    max_redirects: int = 3,
    timeout: float = 10.0,
    headers: Optional[dict] = None,
    json_body: Optional[dict] = None,
    max_response_bytes: int = 512_000,
) -> httpx.Response:
    """
    Executes an outbound HTTP request with SSRF validation on the initial URL
    AND every redirect Location hop (follow_redirects=False), plus a response byte cap.
    """
    current_url = validate_safe_public_url(url)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        for _ in range(max_redirects + 1):
            upper_m = method.upper()
            if upper_m == "GET":
                resp = await client.get(current_url, headers=headers)
            elif upper_m == "POST":
                resp = await client.post(current_url, headers=headers, json=json_body)
            else:
                resp = await client.request(
                    upper_m,
                    current_url,
                    headers=headers,
                    json=json_body,
                )
            if resp.status_code in (301, 302, 303, 307, 308):
                resp_headers = getattr(resp, "headers", {}) or {}
                location = resp_headers.get("location")
                if not location:
                    return resp
                next_url = urljoin(current_url, location)
                current_url = validate_safe_public_url(next_url)
                if resp.status_code in (301, 302, 303):
                    method = "GET"
                continue
            raw_content = getattr(resp, "content", None)
            payload_len = len(raw_content) if raw_content is not None else len((getattr(resp, "text", "") or "").encode("utf-8"))
            if payload_len > max_response_bytes:
                raise ValueError(f"Remote payload exceeded maximum safe byte limit ({max_response_bytes}).")
            return resp
    raise ValueError("Exceeded maximum safe HTTP redirect hops.")
