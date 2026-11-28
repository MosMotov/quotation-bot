"""Prioritize Thai storefronts without losing local stores on generic domains."""
import re
from urllib.parse import unquote, urlsplit


THAI_CURRENCY = re.compile(r"฿|บาท|\bTHB\b", re.I)
FOREIGN_CURRENCY = re.compile(r"£|€|₹|\$\s*\d|\b(?:USD|GBP|EUR|AUD|CAD|SGD|MYR|ZAR|INR)\b", re.I)
THAI_STOREFRONT = re.compile(r"^/(?:th(?:-th)?|en-th)(?:/|$)", re.I)
FOREIGN_STOREFRONTS = {
    "au", "br", "ca", "cn", "de", "fr", "hk", "id", "in", "jp", "kr", "my", "ng",
    "nz", "ph", "ru", "sg", "tw", "uk", "us", "vn", "za",
}
FOREIGN_LOCALE = re.compile(r"^/[a-z]{2}-(?:au|ca|gb|hk|id|in|my|ph|sg|tw|us|vn|za)(?:/|$)", re.I)


def thai_market_rank(url, text=""):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = unquote(parsed.path)
    if host.endswith(".th") or host.startswith("th.") or THAI_STOREFRONT.match(path):
        return 0
    if host.rsplit(".", 1)[-1] in FOREIGN_STOREFRONTS or FOREIGN_LOCALE.match(path):
        return 2
    if THAI_CURRENCY.search(text):
        return 0
    if FOREIGN_CURRENCY.search(text):
        return 2
    return 1


def thai_web_offers(offers):
    ranked = []
    for offer in offers:
        data = offer.evidence_json
        market = thai_market_rank(offer.url, data.get("price_text") or "")
        if market != 2:
            stock = {"in_stock": 0, "unknown": 1, "out_of_stock": 2}.get(data.get("stock_status"), 1)
            ranked.append((market, stock, offer.id, offer))
    return [offer for _, _, _, offer in sorted(ranked)]
