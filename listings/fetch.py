"""Bounded public HTTPS transport for listing and project consent documents."""

from __future__ import annotations

import ipaddress
import socket
import ssl
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from threading import BoundedSemaphore, Timer
from time import monotonic
from urllib.parse import SplitResult, urlsplit

from .schema import ListingError

MAX_BYTES = 64 * 1024
FETCH_TIMEOUT_S = 8
_BLOCKED_HOSTS = frozenset({"localhost", "localhost.localdomain"})
_DNS_WORKERS = 4
_DNS_POOL = ThreadPoolExecutor(max_workers=_DNS_WORKERS, thread_name_prefix="listing-dns")
_DNS_SLOTS = BoundedSemaphore(_DNS_WORKERS)


@dataclass(frozen=True, slots=True)
class PublicHTTPSResponse:
    status: int
    body: bytes = b""


def assert_public_https_url(url: str) -> None:
    """Reject non-HTTPS, credentials, and names that resolve privately."""
    _, host = _https_target(url)
    try:
        _public_addresses(host, monotonic() + FETCH_TIMEOUT_S)
    except TimeoutError as exc:
        raise ListingError("fetch_timeout", "HTTPS resolution timed out") from exc


def public_https_origin(url: str) -> str:
    """Return the validated HTTPS origin spelling without resolving it."""
    target, _ = _https_target(url)
    return f"https://{target.netloc}"


def fetch_public_https(url: str, *, timeout: float = FETCH_TIMEOUT_S) -> PublicHTTPSResponse:
    """Make one direct HTTPS GET to a validated address, preserving the TLS hostname."""
    target, host = _https_target(url)
    deadline = monotonic() + min(timeout, FETCH_TIMEOUT_S)
    path = (target.path or "/") + (f"?{target.query}" if target.query else "")
    try:
        addresses = _public_addresses(host, deadline)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        with _connect(addresses, deadline) as tcp:
            tcp.settimeout(_remaining(deadline))
            with context.wrap_socket(tcp, server_hostname=host) as tls:
                conn = HTTPSConnection(host, port=443, context=context)
                conn.sock = tls
                conn.auto_open = False
                # Enforce a total deadline even while a peer trickles response headers.
                timer = Timer(_remaining(deadline), _interrupt_socket, args=(tls,))
                timer.daemon = True
                timer.start()
                try:
                    conn.request("GET", path, headers={"Accept": "application/json, */*"})
                    with conn.getresponse() as response:
                        _remaining(deadline)
                        if 300 <= response.status < 400:
                            raise ListingError("https_only", "redirects are not allowed")
                        if not 200 <= response.status < 300:
                            return PublicHTTPSResponse(response.status)
                        body = _read_body(response, deadline)
                        return PublicHTTPSResponse(response.status, body)
                finally:
                    timer.cancel()
                    timer.join()
                    conn.close()
    except TimeoutError as exc:
        raise ListingError("fetch_timeout", "HTTPS fetch timed out") from exc
    except (HTTPException, OSError, UnicodeError) as exc:
        code = "fetch_timeout" if monotonic() >= deadline else "fetch_failed"
        raise ListingError(code, "could not fetch HTTPS document") from exc


def fetch_listing_bytes(url: str) -> bytes:
    """GET a listing with no redirects, 64 KiB cap, and public HTTPS only."""
    response = fetch_public_https(url)
    if not 200 <= response.status < 300:
        raise ListingError("fetch_failed", "could not fetch listing URL")
    return response.body


def fetch_and_cap(url: str, *, fetch: Callable[[str], bytes] | None = None) -> bytes:
    """Fetch and enforce the 64 KiB cap, including with an injected fetch."""
    _https_target(url)
    raw = (fetch or fetch_listing_bytes)(url)
    if len(raw) > MAX_BYTES:
        raise ListingError("too_large", "listing exceeds 64 KiB")
    return raw


def _https_target(url: str) -> tuple[SplitResult, str]:
    if "\\" in url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise ListingError("https_only", "invalid HTTPS URL")
    try:
        target = urlsplit(url)
        host = target.hostname
        port = target.port
    except ValueError as exc:
        raise ListingError("https_only", "invalid HTTPS origin") from exc
    if target.scheme != "https" or target.username is not None or target.password is not None:
        raise ListingError("https_only", "URL must use HTTPS without credentials")
    if port not in (None, 443):
        raise ListingError("https_only", "URL must use port 443")
    if target.netloc.startswith("["):
        _, _, suffix = target.netloc.partition("]")
        if ":" not in (host or "") or (suffix and not suffix.startswith(":")):
            raise ListingError("https_only", "invalid HTTPS origin")
    if not host or "%" in target.netloc:
        raise ListingError("private_address", "host is not a public name")
    try:
        return target, host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ListingError("https_only", "invalid HTTPS origin") from exc


def _public_addresses(host: str, deadline: float) -> list[tuple[int, tuple]]:
    if host.rstrip(".") in _BLOCKED_HOSTS:
        raise ListingError("private_address", "host is not a public name")
    # Limit outstanding DNS calls even when libc cannot cancel a timed-out lookup.
    if not _DNS_SLOTS.acquire(timeout=_remaining(deadline)):
        raise TimeoutError
    try:
        lookup = _DNS_POOL.submit(socket.getaddrinfo, host, 443, type=socket.SOCK_STREAM)
    except Exception:
        _DNS_SLOTS.release()
        raise
    lookup.add_done_callback(lambda _: _DNS_SLOTS.release())
    try:
        infos = lookup.result(timeout=_remaining(deadline))
    except TimeoutError:
        raise
    except OSError as exc:
        raise ListingError("fetch_failed", "could not resolve HTTPS host") from exc
    if not infos:
        raise ListingError("fetch_failed", "could not resolve HTTPS host")

    addresses = []
    for family, _, _, _, sockaddr in infos:
        ip = _public_ip(sockaddr[0])
        if (family, ip.version) == (socket.AF_INET, 4):
            addresses.append((family, (str(ip), 443)))
        elif (family, ip.version) == (socket.AF_INET6, 6):
            addresses.append((family, (str(ip), 443, 0, 0)))
        else:
            raise ListingError("private_address", "invalid resolved address family")
    return addresses


def _public_ip(ip_text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError as exc:
        raise ListingError("private_address", "invalid resolved address") from exc
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise ListingError("private_address", "host resolved to a non-public address")
    if isinstance(ip, ipaddress.IPv6Address) and (
        ip.scope_id or ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip.is_site_local
    ):
        raise ListingError("private_address", "host resolved to an unsupported address")
    return ip


def _connect(addresses: list[tuple[int, tuple]], deadline: float) -> socket.socket:
    for family, sockaddr in addresses:
        timeout = _remaining(deadline)
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
        except OSError:
            sock.close()
        else:
            return sock
    _remaining(deadline)
    raise ListingError("fetch_failed", "could not connect to HTTPS host")


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _interrupt_socket(sock: socket.socket) -> None:
    with suppress(OSError):
        socket.socket.shutdown(sock, socket.SHUT_RDWR)


def _read_body(response: HTTPResponse, deadline: float) -> bytes:
    if response.length is not None and response.length > MAX_BYTES:
        raise ListingError("too_large", "HTTPS response exceeds 64 KiB")
    body = bytearray()
    while len(body) <= MAX_BYTES:
        chunk = response.read1(min(16_384, MAX_BYTES + 1 - len(body)))
        _remaining(deadline)
        if not chunk:
            if response.length:
                raise ListingError("fetch_failed", "incomplete HTTPS response")
            return bytes(body)
        body.extend(chunk)
    raise ListingError("too_large", "HTTPS response exceeds 64 KiB")
