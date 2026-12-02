from dataclasses import replace
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from app.config import Settings
from app.security import client_ip, is_admin_network

BASE = Settings(openrouter_api_key=SecretStr("x"), admin_token=SecretStr("a" * 40), master_secret=SecretStr("m" * 40))
FLY = replace(BASE, trusted_proxy_header="fly-client-ip", trusted_proxy_cidrs=("0.0.0.0/0", "::/0"),
              admin_networks=("fdaa::/16",))


def scope(peer: str, **headers: str) -> dict:
    return {"type": "http", "client": (peer, 1234),
            "headers": [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]}


def request(peer: str, **headers: str):
    return SimpleNamespace(client=SimpleNamespace(host=peer), headers={k.replace("_", "-"): v for k, v in headers.items()})


def test_default_ignores_forwarded_header_from_remote_peer():
    s = replace(BASE, trusted_proxy_header="cf-connecting-ip")
    assert client_ip(scope("198.51.100.7", cf_connecting_ip="1.2.3.4"), s) == "198.51.100.7"  # spoof attempt
    assert client_ip(scope("127.0.0.1", cf_connecting_ip="1.2.3.4"), s) == "1.2.3.4"  # local tunnel


def test_fly_uses_fly_client_ip():
    assert client_ip(scope("172.16.3.10", fly_client_ip="203.0.113.5"), FLY) == "203.0.113.5"
    assert client_ip(scope("172.16.3.10", fly_client_ip="2001:db8:1:2:3:4:5:6"), FLY) == "2001:db8:1:2::/64"


@pytest.mark.parametrize(("settings", "peer", "headers", "allowed"), [
    (BASE, "127.0.0.1", {}, True),                                   # local / SSH tunnel
    (BASE, "::ffff:127.0.0.1", {}, True),                            # dual-stack socket
    (BASE, "127.0.0.1", {"cf_connecting_ip": "1.2.3.4"}, False),     # came through Cloudflare Tunnel
    (BASE, "203.0.113.9", {}, False),
    (FLY, "fdaa:0:1:a7b:1::2", {}, True),                            # `fly proxy` over WireGuard
    (FLY, "fdaa:0:1:a7b:1::2", {"fly_client_ip": "1.2.3.4"}, False),  # public request via Fly's proxy
    (FLY, "172.16.3.10", {"fly_client_ip": "1.2.3.4"}, False),
])
def test_admin_network(settings, peer, headers, allowed):
    assert is_admin_network(request(peer, **headers), settings) is allowed
