from __future__ import annotations

import time

import pytest

from app.config import Settings
from app.providers.proxy_pool import PoolState, ProxyPool, parse_proxy_line


def _settings(**over) -> Settings:
    base = {"proxy_enabled": True, "proxy_cooldown_seconds": 600}
    base.update(over)
    return Settings(**base)


# --- parsing --------------------------------------------------------------

@pytest.mark.parametrize(
    "line,expected",
    [
        ("1.2.3.4:8080", ("1.2.3.4", 8080, None, None)),
        ("1.2.3.4:8080:user:pass", ("1.2.3.4", 8080, "user", "pass")),
        ("user:pass@1.2.3.4:8080", ("1.2.3.4", 8080, "user", "pass")),
        ("http://user:pass@1.2.3.4:8080", ("1.2.3.4", 8080, "user", "pass")),
        ("1.2.3.4:8080:user:p:a:ss", ("1.2.3.4", 8080, "user", "p:a:ss")),
    ],
)
def test_parse_valid(line, expected):
    p = parse_proxy_line(line)
    assert p is not None
    assert (p.host, p.port, p.username, p.password) == expected


@pytest.mark.parametrize(
    "line",
    ["", "   ", "# comment", "garbage", "host-no-port", "1.2.3.4:notaport", ":::", "1.2.3.4:99999"],
)
def test_parse_invalid_returns_none(line):
    assert parse_proxy_line(line) is None


def test_proxy_url_masks_in_repr():
    p = parse_proxy_line("1.2.3.4:8080:user:secret")
    assert p.url == "http://user:secret@1.2.3.4:8080"
    assert p.masked() == "1.2.3.4:8080"
    assert "secret" not in p.masked()


# --- loading / fail-open --------------------------------------------------

def test_disabled_when_feature_off():
    pool = ProxyPool(settings=_settings(proxy_enabled=False))
    assert pool.state == PoolState.DISABLED
    assert pool.acquire() is None


def test_missing_file_is_empty_not_error(tmp_path):
    pool = ProxyPool(settings=_settings(proxy_list_file=str(tmp_path / "nope.txt")))
    assert pool.state == PoolState.EMPTY
    assert pool.acquire() is None  # fail-open: no crash


def test_all_malformed_is_empty(tmp_path):
    f = tmp_path / "proxies.txt"
    f.write_text("garbage\nhost-no-port\n# c\n\n")
    pool = ProxyPool(settings=_settings(proxy_list_file=str(f)))
    assert pool.state == PoolState.EMPTY
    assert pool.acquire() is None


def test_mixed_file_keeps_valid(tmp_path):
    f = tmp_path / "proxies.txt"
    f.write_text("garbage\n1.1.1.1:1111\nbad\n2.2.2.2:2222:u:p\n")
    pool = ProxyPool(settings=_settings(proxy_list_file=str(f)))
    assert pool.state == PoolState.READY
    assert pool.status()["total"] == 2


# --- selection / cooldown -------------------------------------------------

def _pool_with(tmp_path, lines, **over) -> ProxyPool:
    f = tmp_path / "proxies.txt"
    f.write_text("\n".join(lines) + "\n")
    return ProxyPool(settings=_settings(proxy_list_file=str(f), **over))


def test_round_robin(tmp_path):
    pool = _pool_with(tmp_path, ["1.1.1.1:1", "2.2.2.2:2", "3.3.3.3:3"])
    got = [pool.acquire().host for _ in range(6)]
    assert got == ["1.1.1.1", "2.2.2.2", "3.3.3.3", "1.1.1.1", "2.2.2.2", "3.3.3.3"]


def test_cooldown_skips_proxy(tmp_path):
    pool = _pool_with(tmp_path, ["1.1.1.1:1", "2.2.2.2:2"])
    first = pool.acquire()
    pool.mark_failed(first, reason="test")
    # Next acquisitions must skip the quarantined proxy entirely.
    for _ in range(5):
        assert pool.acquire().host != first.host
    assert pool.status()["in_cooldown"] == 1


def test_all_cooling_returns_none(tmp_path):
    pool = _pool_with(tmp_path, ["1.1.1.1:1", "2.2.2.2:2"])
    pool.mark_failed(pool.acquire())
    pool.mark_failed(pool.acquire())
    assert pool.acquire() is None  # fail-open: caller runs direct


def test_cooldown_expires(tmp_path):
    pool = _pool_with(tmp_path, ["1.1.1.1:1"], proxy_cooldown_seconds=600)
    p = pool.acquire()
    pool.mark_failed(p)
    assert pool.acquire() is None
    # Force expiry without sleeping.
    pool._cooldown_until[p.masked()] = time.time() - 1
    assert pool.acquire() is not None


def test_zero_cooldown_never_quarantines(tmp_path):
    pool = _pool_with(tmp_path, ["1.1.1.1:1"], proxy_cooldown_seconds=0)
    p = pool.acquire()
    pool.mark_failed(p)
    assert pool.acquire() is not None


def test_mark_failed_none_is_noop(tmp_path):
    pool = _pool_with(tmp_path, ["1.1.1.1:1"])
    pool.mark_failed(None)  # must not raise
    assert pool.status()["in_cooldown"] == 0


# --- rotating endpoint: cooldown auto-disabled ----------------------------

def test_rotating_detected_by_suffix():
    assert parse_proxy_line("p.webshare.io:80:user-rotate:pw").is_rotating is True
    assert parse_proxy_line("p.webshare.io:80:USER-ROTATE:pw").is_rotating is True
    assert parse_proxy_line("1.1.1.1:80:user:pw").is_rotating is False
    assert parse_proxy_line("1.1.1.1:80").is_rotating is False


def test_rotating_endpoint_never_cools_down(tmp_path):
    pool = _pool_with(tmp_path, ["p.webshare.io:80:user-rotate:pw"])
    p = pool.acquire()
    pool.mark_failed(p, reason="boom")
    # Still served immediately — no quarantine for a rotating endpoint.
    assert pool.acquire() is not None
    assert pool.status()["in_cooldown"] == 0
