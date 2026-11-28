"""Google results from Serper; credentials never enter result data or browser requests."""
from pathlib import Path
from urllib.parse import urlencode

import httpx

from app.services.google_product_search import THAI_BUY_SUFFIX, result_url
from app.services.thai_market import thai_market_rank

ENDPOINT = "https://google.serper.dev/search"


class SerperSearch:
    def __init__(self, api_key=None, *, key_file=None, timeout_seconds=20, transport=None):
        self.api_key, self.key_file = api_key, key_file
        self.timeout_seconds, self.transport = timeout_seconds, transport

    def _key(self):
        value = self.api_key.get_secret_value() if hasattr(self.api_key, "get_secret_value") else self.api_key
        if not value and self.key_file:
            try:
                value = Path(self.key_file).read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError):
                return None
        value = (value or "").strip()
        return value if value and not any(c.isspace() for c in value) else None

    def search(self, query, *, limit=8):
        result = {"query": query, "search_provider": "serper", "results": [], "errors": [],
            "search_url": "https://www.google.com/search?" + urlencode({"q": query, "hl": "th", "gl": "th"})}

        def failed(code, message):
            return {**result, "error_code": code, "errors": [message]}

        key = self._key()
        if not key:
            return failed("SERPER_NOT_CONFIGURED", "Serper API key is not configured; set SERPER_API_KEY or SERPER_API_KEY_FILE")
        retail = THAI_BUY_SUFFIX in query
        candidate_limit = min(max(limit * (2 if retail else 1), 1), 30)
        try:
            with httpx.Client(timeout=self.timeout_seconds, follow_redirects=False, transport=self.transport) as client:
                response = client.post(ENDPOINT, headers={"X-API-KEY": key},
                    json={"q": query, "gl": "th", "hl": "th", "num": candidate_limit, "page": 1})
        except httpx.TimeoutException:
            return failed("SERPER_TIMEOUT", "Serper search timed out; retry the search later")
        except httpx.HTTPError:
            return failed("SERPER_UNAVAILABLE", "Serper search is unavailable; check the network and retry later")
        if len(response.content) > 2_000_000:
            return failed("SERPER_INVALID_RESPONSE", "Serper returned an oversized response")
        try:
            payload = response.json()
        except ValueError:
            payload = None
        message = str(payload.get("message") or payload.get("error") or "").casefold() if isinstance(payload, dict) else ""
        if response.status_code == 402 or (message and any(word in message for word in ("credit", "quota", "balance"))):
            return failed("SERPER_QUOTA_EXHAUSTED", "Serper search credits or quota are exhausted; review the Serper account")
        if response.status_code in {401, 403}:
            return failed("SERPER_AUTH_FAILED", "Serper rejected the API key; update SERPER_API_KEY or its key file")
        if response.status_code == 429:
            return failed("SERPER_RATE_LIMITED", "Serper rate limited this request; retry later")
        if response.status_code != 200:
            return failed("SERPER_UNAVAILABLE", "Serper search failed; retry later")
        if not isinstance(payload, dict) or message or not isinstance(payload.get("organic"), list):
            return failed("SERPER_INVALID_RESPONSE", "Serper returned an invalid search response")
        seen, skipped = set(), 0
        for item in payload["organic"]:
            if not isinstance(item, dict) or not isinstance(item.get("link"), str) or not isinstance(item.get("title"), str):
                skipped += 1
                continue
            url = result_url(item["link"])
            title = item["title"].strip()
            if not url or len(url) > 700 or not title:
                skipped += 1
                continue
            if url in seen:
                continue
            seen.add(url)
            result["results"].append({"id": str(len(seen)), "url": url, "title": title[:250],
                "snippet": item.get("snippet", "")[:1000] if isinstance(item.get("snippet", ""), str) else ""})
            if len(result["results"]) >= candidate_limit:
                break
        if skipped:
            result["warnings"] = [f"Skipped {skipped} invalid or non-public search results"]
        if payload["organic"] and not result["results"]:
            return failed("SERPER_INVALID_RESPONSE", "Serper returned no usable public search links")
        if retail:
            ranked = sorted((thai_market_rank(hit["url"], hit["title"] + " " + hit["snippet"]), index, hit)
                            for index, hit in enumerate(result["results"]))
            result["results"] = [hit for rank, _, hit in ranked if rank < 2]
        result["results"] = result["results"][:limit]
        return result
