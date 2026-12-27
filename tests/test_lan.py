import sys

import pytest

from combain import lan


def test_only_private_addresses_of_real_interfaces(monkeypatch):
    monkeypatch.setattr(lan, "SUPPORTED", True)
    monkeypatch.setattr(lan, "_interfaces", lambda: [
        ("lo", "127.0.0.1", "255.0.0.0"), ("eth0", "192.168.1.10", "255.255.255.0"),
        ("eth1", "85.10.20.30", "255.255.255.0"), ("eth2", "100.64.0.5", "255.192.0.0"),
        ("eth3", "10.0.0.5", "128.0.0.0"), ("docker0", "172.17.0.1", "255.255.0.0"),
        ("wg0", "10.8.0.1", "255.255.255.0")])
    assert list(lan.lan_networks()) == ["192.168.1.10"]


def test_peer_must_be_in_the_same_subnet(monkeypatch, tmp_path):
    access = lan.LanAccess(None, tmp_path, 8787)
    monkeypatch.setattr(lan, "SUPPORTED", True)
    monkeypatch.setattr(lan, "_interfaces", lambda: [("eth0", "192.168.1.10", "255.255.255.0")])
    access.networks = lan.lan_networks()
    access._sites = {"192.168.1.10": None}
    assert access.allows("192.168.1.10", "192.168.1.77")
    for peer in ("8.8.8.8", "192.168.2.5", "10.0.0.1", "", "::1"):
        assert not access.allows("192.168.1.10", peer)
    assert not access.allows("85.10.20.30", "192.168.1.77")


def test_certificate_is_kept_between_restarts(tmp_path):
    first = lan._certificate(tmp_path)[1]
    assert lan._certificate(tmp_path)[1] == first
    if sys.platform != "win32":
        assert (tmp_path / "panel.pem").stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(sys.platform != "linux", reason="только Linux")
def test_interfaces_are_readable():
    assert any(a == "127.0.0.1" for _, a, _ in lan._interfaces())
