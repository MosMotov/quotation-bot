"""Public navigation checks shared by discovery and evidence storage."""
import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit


def public_url(value):
    try:
        url = urlsplit(value)
        host = (url.hostname or "").lower().rstrip(".")
        if (url.scheme not in {"http", "https"} or not host or "." not in host
                or url.username or url.password or url.port not in {None, 80, 443}
                or any(c.isspace() or ord(c) < 32 for c in value)
                or host.endswith((".localhost", ".local", ".internal"))):
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return True
    except (ValueError, TypeError):
        return False


async def public_destination(value):
    if not public_url(value):
        return False
    url = urlsplit(value)
    try:
        addresses = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
            url.hostname, url.port or (443 if url.scheme == "https" else 80),
            type=socket.SOCK_STREAM), timeout=5)
        return bool(addresses) and all(ipaddress.ip_address(row[4][0]).is_global for row in addresses)
    except (OSError, ValueError, TimeoutError):
        return False
