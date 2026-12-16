"""Tests for the shared rate-limiting helpers."""

from __future__ import annotations

from types import SimpleNamespace

from craft_dashboard.rate_limit import is_local_caller, limiter, local_aware_limit


def _request(
    x_forwarded_for: str | None = None,
    client_host: str | None = "10.89.0.1",
) -> SimpleNamespace:
    """Minimal request stand-in: a headers mapping plus an optional peer."""
    headers = {} if x_forwarded_for is None else {"x-forwarded-for": x_forwarded_for}
    client = None if client_host is None else SimpleNamespace(host=client_host)
    return SimpleNamespace(headers=headers, client=client)


class TestLimiterClientAddress:
    """The rate-limit key must be the real client IP, not the proxy's peer.

    Regression: the limiter keyed on ``request.client.host``, which behind
    Caddy is the proxy's private container IP for *every* caller — so external
    clients were classified local and the remote limits never applied. The
    tests drive ``limiter._key_func`` (the wired key function) so they fail
    against the old ``get_remote_address`` keying too.
    """

    def test_keys_on_leftmost_forwarded_ip(self) -> None:
        # Caddy puts the real client first: "client, proxy1, proxy2".
        request = _request(x_forwarded_for="203.0.113.5, 10.0.0.1")
        assert limiter._key_func(request) == "203.0.113.5"

    def test_keys_on_single_forwarded_ip(self) -> None:
        request = _request(x_forwarded_for="203.0.113.5")
        assert limiter._key_func(request) == "203.0.113.5"

    def test_external_client_behind_proxy_is_not_local(self) -> None:
        # The bug: behind Caddy the peer is the proxy's private IP, so an
        # external client looked local. The forwarded IP must win. Use a
        # genuinely public IP — Python's ipaddress treats documentation ranges
        # (e.g. TEST-NET 203.0.113.0/24) as private.
        request = _request(x_forwarded_for="8.8.8.8", client_host="10.43.0.1")
        assert is_local_caller(limiter._key_func(request)) is False

    def test_falls_back_to_direct_peer_without_header(self) -> None:
        # The eval worker connects directly (no XFF); its private IP is local.
        request = _request(x_forwarded_for=None, client_host="10.89.0.7")
        key = limiter._key_func(request)
        assert key == "10.89.0.7"
        assert is_local_caller(key) is True

    def test_falls_back_when_forwarded_header_is_blank(self) -> None:
        request = _request(x_forwarded_for="   ", client_host="10.89.0.7")
        assert limiter._key_func(request) == "10.89.0.7"


class TestIsLocalCaller:
    def test_loopback_is_local(self) -> None:
        assert is_local_caller("127.0.0.1") is True

    def test_container_network_address_is_local(self) -> None:
        """The eval worker calls in over the shared Podman network, not loopback."""
        assert is_local_caller("10.89.0.7") is True

    def test_public_address_is_not_local(self) -> None:
        assert is_local_caller("8.8.8.8") is False

    def test_ipv6_loopback_is_local(self) -> None:
        assert is_local_caller("::1") is True

    def test_non_address_is_not_local(self) -> None:
        assert is_local_caller("not-an-ip") is False


class TestLocalAwareLimit:
    def test_local_caller_gets_local_limit(self) -> None:
        limit = local_aware_limit("1000/minute", "30/minute")
        assert limit("10.89.0.7") == "1000/minute"

    def test_remote_caller_gets_remote_limit(self) -> None:
        limit = local_aware_limit("1000/minute", "30/minute")
        assert limit("8.8.8.8") == "30/minute"

    def test_unparseable_key_gets_remote_limit(self) -> None:
        """An unrecognized key must not be given the privileged limit."""
        limit = local_aware_limit("1000/minute", "30/minute")
        assert limit("") == "30/minute"
