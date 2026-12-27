"""
Доступ к панели из локальной сети (Linux).

Панель слушает только частные адреса (10/8, 172.16/12, 192.168/16) сетевых
карт и принимает клиентов только из подсети этой же карты. Публичный адрес не
занимается никогда; запрос из интернета, даже проброшенный роутером или
облаком на частный адрес, отклоняется по адресу отправителя.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
import ssl
import struct
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from . import APP_NAME

log = logging.getLogger(__name__)

SUPPORTED = sys.platform == "linux"
_PRIVATE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
# Мосты контейнеров и VPN — не локальная сеть пользователя.
_SKIP = ("lo", "docker", "br-", "veth", "virbr", "lxc", "lxdbr", "cni", "flannel", "cali", "podman",
         "tun", "tap", "wg", "tailscale", "zt")
_RESCAN = 15
_CERT_DAYS = 800

Networks = dict[str, ipaddress.IPv4Interface]


def _ioctl(sock: socket.socket, request: int, name: str) -> str | None:
    import fcntl

    try:
        raw = fcntl.ioctl(sock.fileno(), request, struct.pack("256s", name.encode()[:15]))
    except OSError:  # у карты нет адреса
        return None
    return socket.inet_ntoa(raw[20:24])


def _interfaces() -> list[tuple[str, str, str]]:
    """(карта, адрес, маска) для всех карт с IPv4."""
    out = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            address, mask = _ioctl(sock, 0x8915, name), _ioctl(sock, 0x891B, name)
            if address and mask:
                out.append((name, address, mask))
    return out


def lan_networks() -> Networks:
    """Адреса этого компьютера в локальных сетях."""
    found: Networks = {}
    if SUPPORTED:
        for name, address, mask in _interfaces():
            iface = ipaddress.IPv4Interface(f"{address}/{mask}")
            if not name.startswith(_SKIP) and any(iface.network.subnet_of(n) for n in _PRIVATE):
                found[address] = iface
    return found


def _certificate(directory: Path) -> tuple[ssl.SSLContext, str]:
    """Самоподписанный сертификат; создаётся один раз, чтобы браузер его запомнил."""
    path = directory / "panel.pem"
    now = datetime.now(timezone.utc)
    cert = None
    if path.exists():
        try:
            cert = x509.load_pem_x509_certificate(path.read_bytes())
        except ValueError:
            log.warning("Сертификат панели повреждён, создаю новый")
    if cert is None or cert.not_valid_after_utc < now + timedelta(days=30):
        key = ec.generate_private_key(ec.SECP256R1())
        host = socket.gethostname()
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, APP_NAME)])
        sans: list[x509.GeneralName] = [x509.DNSName(h) for h in lan_hostnames(host)]
        sans += [x509.IPAddress(i.ip) for i in lan_networks().values()]
        cert = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=_CERT_DAYS))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )
        path.unlink(missing_ok=True)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
            f.write(cert.public_bytes(serialization.Encoding.PEM))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(path)
    return context, cert.fingerprint(hashes.SHA256()).hex(":").upper()


def lan_hostnames(host: str | None = None) -> list[str]:
    host = (host or socket.gethostname()).lower()
    ok = host.replace("-", "").replace(".", "").isalnum() and host.isascii()
    return [host, *([] if "." in host else [f"{host}.local"])] if ok else []


class LanAccess:
    """Открывает и закрывает панель на адресах локальной сети, следя за их сменой."""

    def __init__(self, runner: web.AppRunner, directory: Path, port: int) -> None:
        self._runner = runner
        self._dir = directory
        self._port = port
        self._sites: dict[str, web.TCPSite] = {}
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._tls: ssl.SSLContext | None = None
        self.networks: Networks = {}
        self.fingerprint = ""

    @property
    def urls(self) -> list[str]:
        return [f"https://{a}:{self._port}" for a in self._sites]

    def allows(self, local: str, peer: str) -> bool:
        """Соединение пришло на адрес локальной сети из этой же сети."""
        iface = self.networks.get(local)
        try:
            return bool(iface and local in self._sites and ipaddress.ip_address(peer) in iface.network)
        except ValueError:
            return False

    async def set_enabled(self, enabled: bool) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if enabled and SUPPORTED:
            if self._tls is None:
                self._tls, self.fingerprint = _certificate(self._dir)
            await self._sync(lan_networks())
            self._task = asyncio.create_task(self._watch())
        else:
            await self._sync({})

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(_RESCAN)
            try:
                await self._sync(lan_networks())
            except Exception as exc:
                log.warning("Доступ из локальной сети: %s", exc)

    async def _sync(self, networks: Networks) -> None:
        async with self._lock:
            self.networks = networks
            for address in [a for a in self._sites if a not in networks]:
                await self._sites.pop(address).stop()
                log.info("Панель закрыта на %s", address)
            for address in networks:
                if address in self._sites:
                    continue
                site = web.TCPSite(self._runner, address, self._port, ssl_context=self._tls)
                try:
                    await site.start()
                except OSError as exc:
                    log.warning("Не удалось открыть панель на %s: %s", address, exc.strerror or exc)
                    continue
                self._sites[address] = site
                log.info("Панель в локальной сети: https://%s:%d", address, self._port)
