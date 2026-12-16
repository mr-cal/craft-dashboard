"""Shared rate-limiting infrastructure.

Lives outside ``routes/`` so that services and other route modules can apply
limits without importing a sibling route module, which would invert the
``routes -> services -> repositories`` layering.
"""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING

from slowapi import Limiter
from slowapi.util import get_remote_address

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import Request


def get_client_address(request: Request) -> str:
    """Return the real client IP that rate-limit keys are based on.

    The app runs behind Caddy (``reverse_proxy``) on an internal network with
    no published port, so ``request.client.host`` is always Caddy's container
    IP. Keying on that would make every caller — including everyone on the
    public internet — look "local" to :func:`is_local_caller`, and the remote
    rate limits would never apply. Caddy sets ``X-Forwarded-For`` to the real
    client; prefer its leftmost entry. When the header is absent (e.g. the
    evaluate worker connecting directly on ``vps-net``), fall back to the
    direct peer, which genuinely is local.

    Only Caddy and same-network containers can reach the app (the port is not
    published), so external clients cannot spoof this header.
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        # "client, proxy1, proxy2" — the leftmost entry is the original client.
        candidate = forwarded.split(",")[0].strip()
        if candidate:
            return candidate
    return get_remote_address(request) or ""


#: Application-wide limiter. Registered on the app in ``app.py``; route
#: modules import this rather than constructing their own, so limits share a
#: single backing store.
limiter = Limiter(key_func=get_client_address)


def is_local_caller(key: str) -> bool:
    """Return whether *key* (the caller's IP) counts as "local" for rate limits.

    *key* is the real client IP resolved by :func:`get_client_address`: the
    ``X-Forwarded-For`` value Caddy sets for proxied traffic, or the direct
    peer otherwise. The continuous ``evaluate`` worker runs in its own container
    on the shared ``vps-net`` Podman network (see docker-compose.llm-evaluate.yml)
    and calls craft-dashboard by its container hostname, never over loopback —
    so it presents a private container address (e.g. ``10.89.0.x``) directly,
    with no ``X-Forwarded-For`` header. A literal-loopback check would
    misclassify it as external, throttling it under ``--concurrency > 1``, which
    can back the worker off long enough for a ``/next`` lock to expire and the
    same issue to be evaluated twice. Any private (RFC 1918/RFC 4193/loopback)
    address is treated as local: only a direct same-network caller can present
    one, while internet clients arrive through Caddy with a public forwarded IP.
    """
    try:
        return ipaddress.ip_address(key).is_private
    except ValueError:
        return False


def local_aware_limit(local: str, remote: str) -> Callable[[str], str]:
    """Build a ``slowapi`` limit callable that varies by caller locality.

    ``slowapi`` calls the returned function with the resolved rate-limit key
    (the result of ``key_func``, i.e. the caller's IP) when the decorated limit
    value is a callable declaring a ``key`` parameter, letting the limit vary
    per caller without inspecting the request directly.
    """

    def _limit(key: str) -> str:
        return local if is_local_caller(key) else remote

    return _limit
