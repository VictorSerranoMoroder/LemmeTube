"""HTTP hardening for a service meant for a single trusted user on a private network.

``SecurityMiddleware`` (pure ASGI, so streaming responses are untouched):

* rejects clients with public IP addresses unless ``ALLOW_PUBLIC_CLIENTS`` is
  set, so an accidental port forward does not publish the service;
* optionally restricts the ``Host`` header (``TRUSTED_HOSTS``), which defeats
  DNS-rebinding attacks from malicious web pages;
* blocks cross-site state-changing requests (CSRF) using ``Origin`` and
  ``Sec-Fetch-Site``; no CORS headers are ever sent, so other sites cannot
  read API responses either;
* adds defensive response headers (CSP, nosniff, frame denial, ...).
"""

from __future__ import annotations

import ipaddress
import json
import logging
from collections.abc import Iterable
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Carrier-grade NAT range, used by VPN overlays such as Tailscale.
_SHARED_NET = ipaddress.ip_network("100.64.0.0/10")

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' https: data:; "
    "media-src 'self' blob:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

_BASE_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"cross-origin-resource-policy", b"same-origin"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), payment=(), usb=()"),
)

# The interactive API docs load assets from a CDN and use inline scripts.
_CSP_EXEMPT_PREFIXES = ("/docs", "/redoc")


def is_private_client(host: str | None) -> bool:
    """True for loopback/private/link-local/CGNAT addresses and non-IP peers
    (Unix sockets, test clients)."""
    if not host:
        return True
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or (isinstance(ip, ipaddress.IPv4Address) and ip in _SHARED_NET)
    )


def _host_without_port(value: str) -> str:
    value = value.strip().lower()
    if value.startswith("["):  # [ipv6]:port
        return value[1: value.find("]")] if "]" in value else value
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def host_allowed(host_header: str, trusted: Iterable[str]) -> bool:
    host = _host_without_port(host_header)
    for pattern in trusted:
        if pattern == "*" or pattern == host:
            return True
        if pattern.startswith("*.") and host.endswith(pattern[1:]):
            return True
    return False


class SecurityMiddleware:
    def __init__(self, app, *, allow_public_clients: bool = False, trusted_hosts: Iterable[str] = ()):
        self.app = app
        self.allow_public_clients = allow_public_clients
        self.trusted_hosts = tuple(trusted_hosts)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        client = scope.get("client")
        client_host = client[0] if client else None

        if not self.allow_public_clients and not is_private_client(client_host):
            logger.warning("Rejected request from a public address", extra={"event": "client_rejected"})
            await self._reject(send, 403, "Access is restricted to the local network.")
            return

        host_header = headers.get("host", "")
        if self.trusted_hosts and not host_allowed(host_header, self.trusted_hosts):
            await self._reject(send, 400, "Invalid host header.")
            return

        if scope.get("method", "GET").upper() in UNSAFE_METHODS and self._is_cross_site(headers, host_header):
            logger.warning("Rejected cross-site request", extra={"event": "csrf_rejected"})
            await self._reject(send, 403, "Cross-site requests are not allowed.")
            return

        path = scope.get("path", "")
        add_csp = not path.startswith(_CSP_EXEMPT_PREFIXES)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                existing = {k.lower() for k, _ in message.get("headers", [])}
                extra = [h for h in _BASE_HEADERS if h[0] not in existing]
                if add_csp and b"content-security-policy" not in existing:
                    extra.append((b"content-security-policy", CONTENT_SECURITY_POLICY.encode()))
                message = {**message, "headers": [*message.get("headers", []), *extra]}
            await send(message)

        await self.app(scope, receive, send_wrapper)

    @staticmethod
    def _is_cross_site(headers: dict[str, str], host_header: str) -> bool:
        if headers.get("sec-fetch-site", "").lower() == "cross-site":
            return True
        origin = headers.get("origin")
        if not origin:
            return False  # non-browser clients (curl, scripts) send no Origin
        if origin == "null":
            return True
        try:
            origin_host = urlsplit(origin).netloc.lower()
        except ValueError:
            return True
        return origin_host != host_header.strip().lower()

    @staticmethod
    async def _reject(send, status: int, detail: str) -> None:
        body = json.dumps({"detail": detail}).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                *_BASE_HEADERS,
            ],
        })
        await send({"type": "http.response.body", "body": body})
