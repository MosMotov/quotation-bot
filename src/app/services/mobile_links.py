"""Resolve operator links at delivery time because a Quick Tunnel can rotate."""
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from app.services.public_web import public_url


def mobile_origin(configured):
    log = os.getenv("QUOTATION_TUNNEL_LOG")
    if log:
        try:
            if not Path(log).parents[1].joinpath("mobile-enabled").is_file():
                return ""
            with open(log, "rb") as stream:
                match = re.search(rb"\|\s*(https://[a-z0-9-]+\.trycloudflare\.com)\s*\|", stream.read(65536))
            return match[1].decode() if match else ""
        except OSError:
            return ""
    if not public_url(configured) or not configured.startswith("https://"):
        return ""
    parts = urlsplit(configured)
    return configured.rstrip("/") if not parts.query and not parts.fragment else ""


def management_link(configured, path):
    origin = mobile_origin(configured)
    return origin + path if origin else "/menu"
