"""Download schedule files from links people enter.

A link is untrusted: it may point at this server or at something else on the
network. Every address is checked at the moment of connecting, so redirects and
names that change their answer are covered too.
"""

from __future__ import annotations

import ipaddress
import socket
import time
from typing import Any, List, Union
from urllib.parse import urlsplit

import httpcore
import httpx

from config import MAX_UPLOAD_SIZE
from database import get_setting
from services.errors import UserError

_TIMEOUT = 60.0
_MAX_REDIRECTS = 10


class FetchError(UserError):
    pass


def _private_allowed() -> bool:
    return get_setting("allow_private_links") == "1"


_Address = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

# Where cloud servers hand out their own credentials. The usual one, 169.254.169.254, is
# link-local, and those are refused as a group. These are not.
_METADATA = {ipaddress.ip_address(text) for text in (
    "100.100.100.200", "168.63.129.16", "192.0.0.192", "fd00:ec2::254", "fd20:ce::254")}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# Another way to write an IPv4 address, ::ffff:0:a.b.c.d, which no schedule link needs
_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")


def _meanings(address: _Address) -> List[_Address]:
    """The address, and every IPv4 address that a network may translate it to."""
    if isinstance(address, ipaddress.IPv4Address):
        return [address]
    if address.ipv4_mapped:
        return [address.ipv4_mapped]
    found: List[_Address] = [address]
    if address in _NAT64 or (address in _IPV4_COMPATIBLE and int(address) > 0xFFFF):
        found.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    if address.sixtofour:
        found.append(address.sixtofour)
    if address.teredo:
        found.extend(address.teredo)
    return found


def _check_address(text: str, allow_private: bool) -> None:
    addresses = _meanings(ipaddress.ip_address(text.split("%")[0]))
    if any(address in _METADATA or address.is_link_local or address.is_multicast or address.is_unspecified
           or address in _TRANSLATED
           for address in addresses):
        raise FetchError("That link points to an address this app never opens.")
    if not allow_private and any(not address.is_global or getattr(address, "is_site_local", False)
                                 for address in addresses):
        raise FetchError(
            "That link points to a private network address. "
            "An admin can allow this in Settings, under Calendars."
        )


class _CheckedBackend(httpcore.SyncBackend):
    """Resolves the name once, checks the answer and connects to that same address."""

    def __init__(self, allow_private: bool) -> None:
        self._allow_private = allow_private

    def connect_tcp(self, host: str, port: int, timeout: Any = None,
                    local_address: Any = None, socket_options: Any = None) -> httpcore.NetworkStream:
        try:
            found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise httpcore.ConnectError("The address was not found") from exc
        addresses: List[str] = list(dict.fromkeys(str(item[4][0]) for item in found))
        for address in addresses:
            _check_address(address, self._allow_private)
        error: Exception = httpcore.ConnectError("The address was not found")
        for address in addresses:
            try:
                return super().connect_tcp(address, port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error


class CheckedTransport(httpx.HTTPTransport):
    def __init__(self, allow_private: bool) -> None:
        super().__init__()
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            network_backend=_CheckedBackend(allow_private),
        )


def check_link(url: str) -> str:
    """Return the link without spaces around it, or say why it cannot be used."""
    url = url.strip()
    try:
        parts = urlsplit(url)
        valid = parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        valid = False
    if not valid:
        raise FetchError("Enter a full link that starts with http:// or https://.", "source_url")
    return url


def fetch(url: str) -> bytes:
    """Download a file, within a time and size limit."""
    url = check_link(url)
    deadline = time.monotonic() + _TIMEOUT
    data = bytearray()
    try:
        with httpx.Client(
            transport=CheckedTransport(_private_allowed()),
            follow_redirects=True,
            max_redirects=_MAX_REDIRECTS,
            timeout=20.0,
        ) as client, client.stream("GET", url) as response:
            if response.is_error:
                raise FetchError(f"The link answered with error {response.status_code}. Check that it still works.")
            for chunk in response.iter_bytes():
                data += chunk
                if len(data) > MAX_UPLOAD_SIZE:
                    raise FetchError(f"That file is larger than {MAX_UPLOAD_SIZE // 1024 // 1024} MB.")
                if time.monotonic() > deadline:
                    raise FetchError("The download took too long.")
    except httpx.TimeoutException:
        raise FetchError("The link took too long to answer.") from None
    except httpx.TooManyRedirects:
        raise FetchError("The link redirects too many times.") from None
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise FetchError(f"The link could not be opened: {exc}") from None
    return bytes(data)
