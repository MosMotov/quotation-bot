"""Google discovery, captured-page analysis, and evidence-backed sourcing results."""
import json
import logging
import re
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from app.domain.configuration_constraints import CONFIGURATION_KEYS, configuration_branches
from app.domain.web_stock import UNAVAILABLE_STOCK, has_confirmed_stock
from app.services.public_web import public_url

logger = logging.getLogger(__name__)


def configuration_checks(requirements):
    checks = {}
    for key, expression in requirements.extra_constraints.items():
        if key not in CONFIGURATION_KEYS:
            continue
        for index, fields in enumerate(configuration_branches(expression) or []):
            for field, requested in fields.items():
                checks[f"extra_constraints.{key}.alternative_{index}.{field}"] = {
                    "group": f"extra_constraints.{key}", "alternative": index,
                    "field": field, "requested": requested}
    return checks


def required_checks(requirements):
    query = requirements.model_dump(exclude_none=True, exclude={"raw_extraction", "request_type", "extra_constraints", "preferences"})
    return set(query) | {"quantity", "stock_status", "product_identity"} | {
        f"extra_constraints.{key}" for key in requirements.extra_constraints} | set(configuration_checks(requirements))


def source_text(page):
    return "\n".join((page.get("text", "")[:36000],
        json.dumps(page.get("structured_data", []), ensure_ascii=False)[:16000]))


def supported(quote, source):
    return bool(quote and " ".join(quote.split()) in " ".join(source.split()))


def numeric_price(amount, currency, quote, source):
    if currency != "THB" or not supported(quote, source):
        return None
    try:
        price = Decimal(str(amount))
        numbers = {Decimal(n.replace(",", "")) for n in re.findall(r"(?<![\w.])\d[\d,]*(?:\.\d+)?(?![\w.])", quote)}
        if price.is_finite() and 0 < price <= Decimal("9999999999999999.99") and price in numbers:
            if re.search(r"THB|บาท|฿", quote, re.I):
                return str(price)
    except (InvalidOperation, ValueError, TypeError):
        pass
    return None


def build_offer(hit, page, analysis, requirements):
    source = source_text(page) if page and page.get("status") == "captured" else ""
    analysis = analysis or {}
    checks = {}
    required = required_checks(requirements)
    for check in analysis.get("checks", []):
        key = check["requirement"]
        if key not in required:
            continue
        valid = supported(check["evidence"], source)
        checks[key] = {**check, "status": check["status"] if valid else "unverified",
                       "evidence": check["evidence"] if valid else "No supporting product-page evidence"}
    for key in required:
        checks.setdefault(key, {"requirement": key, "status": "unverified",
                                "evidence": "No supporting product-page evidence"})

    def check(key, status, evidence):
        checks[key] = {"requirement": key, "status": status, "evidence": evidence}

    atomic = configuration_checks(requirements)
    for key in requirements.extra_constraints.keys() & CONFIGURATION_KEYS:
        group = f"extra_constraints.{key}"
        alternatives = {}
        for name, condition in atomic.items():
            if condition["group"] == group:
                alternatives.setdefault(condition["alternative"], []).append(checks[name])
        states = []
        for rows in alternatives.values():
            statuses = {row["status"] for row in rows}
            states.append("mismatch" if "mismatch" in statuses else
                          "unverified" if "unverified" in statuses else "matched")
        status = "matched" if "matched" in states else "unverified" if not states or "unverified" in states else "mismatch"
        check(group, status, "Evaluated each configuration as AND; alternatives as OR")
        checks[group]["alternatives"] = list(alternatives.values())
    # An unused OR branch may fail without disqualifying the offered configuration.
    for name in atomic:
        del checks[name]

    identity = checks["product_identity"]
    sku = requirements.exact_sku
    if sku and checks["exact_sku"]["status"] == "matched":
        primary = f"{analysis.get('product', '')} {identity['evidence']}"
        boundary = r"(?<![A-Z0-9_-])" + re.escape(sku)
        variant = re.search(boundary + r"[A-Z0-9_-]+", primary, re.I)
        if variant and not re.search(boundary + r"(?![A-Z0-9_-])", primary, re.I):
            check("exact_sku", "unverified",
                  f"Primary product names {variant.group()}; requested {sku}. "
                  f"Conflicting model evidence: {checks['exact_sku']['evidence']}")
    product_page = bool(analysis.get("is_product") and identity["status"] == "matched")
    check("product_identity", "matched" if product_page else "unverified",
          identity["evidence"] if product_page else "Product page could not be verified")
    quote = analysis.get("price_evidence", "")
    cost = numeric_price(analysis.get("price_amount"), analysis.get("currency"), quote, source) if product_page else None
    stock_quote = analysis.get("stock_evidence", "")
    stock = analysis.get("stock_status", "unknown") if product_page and supported(stock_quote, source) else "unknown"
    count = analysis.get("stock_count") if stock != "unknown" else None
    if count is not None and (isinstance(count, bool) or not isinstance(count, int)
            or not re.search(rf"(?<!\d){count}(?!\d)", stock_quote.replace(",", ""))):
        count = None
    if UNAVAILABLE_STOCK.search(stock_quote) or count == 0:
        stock = "out_of_stock" if supported(stock_quote, source) else "unknown"
    if stock == "in_stock" and not has_confirmed_stock({"stock_status": stock, "stock_count": count, "stock_text": stock_quote}):
        # JSON-LD explicitly publishes availability, even when no visible stock label exists.
        if "InStock" in stock_quote:
            stock_quote = "In stock (structured data): " + stock_quote
        else:
            stock, count = "unknown", None
    check("stock_status", "matched" if stock == "in_stock" else "mismatch" if stock == "out_of_stock" else "unverified",
          stock_quote if stock != "unknown" else "No verified current stock evidence")
    quantity = requirements.quantity or 1
    check("quantity", "mismatch" if stock == "out_of_stock" or count is not None and count < quantity
          else "matched" if stock == "in_stock" and count is not None else "unverified",
          f"Requested {quantity}; published stock {count if count is not None else 'not stated'}")
    if requirements.budget is not None:
        check("budget", "unverified" if cost is None else
              "matched" if Decimal(cost) * quantity <= requirements.budget else "mismatch",
              f"Total budget {requirements.budget} THB; unit cost {cost or 'not verified'}; quantity {quantity}")
    url = page.get("url") if page and public_url(page.get("url", "")) else hit["url"]
    return {"supplier": urlsplit(url).hostname, "product": analysis.get("product") or hit["title"],
        "url": url, "discovery_source": "google", "discovery_url": hit["url"],
        "summary": analysis.get("summary", ""), "price_text": quote if cost else "ยังยืนยันราคาต่อหน่วยไม่ได้",
        "unit_cost_thb": cost, "stock_status": stock, "stock_count": count,
        "stock_text": stock_quote if stock != "unknown" else "ยังยืนยันสต็อกจากหน้าสินค้าไม่ได้",
        "checks": list(checks.values()), "unverified": sorted(key for key, val in checks.items() if val["status"] == "unverified"),
        "mismatched": sorted(key for key, val in checks.items() if val["status"] == "mismatch"),
        "checked_at": page.get("checked_at") if page else None,
        "source_excerpt": source[:12000], "source_schema": page.get("structured_data", []) if page else [],
        "search_snippet": hit.get("snippet", ""), "capture_status": page.get("status", "failed") if page else "failed",
        "analysis_status": "analysed" if analysis else "unavailable"}


class GoogleSupplierSearch:
    def __init__(self, *, capture=None, analyser=None, browser_runner=None, max_results=8,
                 timeout_seconds=None, artifact_dir=None, metrics=None, config=None, discovery=None):
        from app.config import get_settings
        from app.parsers.codex_web_products import CodexWebProductAnalyser
        from app.services.retailer_browser import shared_browser_runner
        from app.services.serper_search import SerperSearch
        config = config or get_settings()
        self.timeout_seconds = timeout_seconds or config.web_search_timeout_seconds
        self.max_results = max_results
        self.capture = capture
        self.browser_runner = browser_runner or shared_browser_runner()
        self.artifact_dir = artifact_dir or config.web_search_artifact_dir
        self.discovery = discovery or SerperSearch(config.serper_api_key,
            key_file=config.serper_api_key_file,
            timeout_seconds=min(config.serper_timeout_seconds, self.timeout_seconds))
        self.analyser = analyser or CodexWebProductAnalyser(config.codex_cli_path,
            model=config.codex_web_product_model, reasoning_effort=config.codex_web_product_reasoning_effort,
            timeout_seconds=config.codex_timeout_seconds)
        self.metrics = metrics

    def _discover_and_capture(self, requirements):
        from app.services.google_product_search import capture_pages, search_query
        started = time.monotonic()
        discovery = self.discovery.search(search_query(requirements), limit=self.max_results)
        remaining = self.timeout_seconds - (time.monotonic() - started)
        if not discovery.get("errors") and discovery.get("results") and remaining > 0:
            try:
                return self.browser_runner.run(lambda browser: capture_pages(browser, requirements,
                    max_results=self.max_results, timeout_seconds=remaining, artifact_dir=self.artifact_dir,
                    discovery=discovery), timeout=remaining + 5)
            except Exception as exc:
                logger.warning("Discovered page capture failed: %s", type(exc).__name__)
                discovery = {**discovery, "errors": ["Product pages could not be captured"]}
        elif discovery.get("results") and remaining <= 0:
            discovery = {**discovery, "errors": ["Search deadline expired before product pages could be captured"]}
        run_dir = Path(self.artifact_dir).resolve() / uuid4().hex
        run_dir.mkdir(parents=True, exist_ok=True)
        capture = {**discovery, "pages": [], "artifact_dir": str(run_dir), "google_session": "not_used"}
        (run_dir / "discovery.json").write_text(json.dumps(discovery, ensure_ascii=False, indent=2), encoding="utf-8")
        (run_dir / "capture.json").write_text(json.dumps(capture, ensure_ascii=False, indent=2), encoding="utf-8")
        return capture

    def search(self, requirements):
        started = time.monotonic()
        try:
            capture = self.capture(requirements) if self.capture else self._discover_and_capture(requirements)
        except Exception as exc:
            logger.warning("Google script search failed: %s", type(exc).__name__)
            return {"status": "FAILED", "offers": [], "error": "Google script search failed or timed out", "discovery_source": "google"}
        warnings = list(capture.get("errors", [])) + list(capture.get("warnings", []))
        pages = {page["id"]: page for page in capture.get("pages", [])}
        analyses = {}
        captured = [page for page in pages.values() if page.get("status") == "captured"]
        for offset in range(0, len(captured), 4):
            try:
                analyses.update(self.analyser.analyse(requirements, captured[offset:offset + 4]))
            except (ValueError, OSError) as exc:
                warnings.append(str(exc))
        offers = []
        accepted_hits = []
        for hit in capture.get("results", []):
            if not public_url(hit.get("url", "")):
                continue
            analysis = analyses.get(hit["id"])
            page = pages.get(hit["id"])
            if not analysis or not page or page.get("status") != "captured" or not analysis["is_product"]:
                continue
            offer = build_offer(hit, page, analysis, requirements)
            identity_keys = {"product_identity"} | {key for key in ("category", "brand", "exact_sku") if getattr(requirements, key)}
            if any(check["status"] != "matched" for check in offer["checks"] if check["requirement"] in identity_keys):
                continue
            offers.append(offer)
            accepted_hits.append(hit)
        incomplete = len(captured) != len(capture.get("results", [])) or len(analyses) != len(captured)
        if incomplete:
            warnings.append("Some pages could not be captured or analysed and were excluded")
        status = "FOUND" if offers else "FAILED" if capture.get("errors") or incomplete else "NOT_FOUND"
        result = {"status": status, "offers": offers,
            "discovery_source": "google", "query": capture.get("query", ""),
            "search_provider": capture.get("search_provider", "serper"),
            "search_url": capture.get("search_url", ""), "search_results": accepted_hits,
            "warnings": warnings, "artifact_dir": capture.get("artifact_dir"),
            "google_session": capture.get("google_session", "not_used"),
            "analysis": {"model": self.analyser.model, "reasoning_effort": self.analyser.reasoning_effort},
            "timing": {"seconds": round(time.monotonic() - started, 3)}}
        if status == "FAILED":
            result["error"] = "; ".join(warnings)[:1000]
            if capture.get("error_code", "").startswith("SERPER_"):
                result["error_code"] = capture["error_code"]
                result["next_action"] = {
                    "SERPER_NOT_CONFIGURED": "Set SERPER_API_KEY in .env.local and restart the Windows services, or set SERPER_API_KEY_FILE to a private key file",
                    "SERPER_AUTH_FAILED": "Update the Serper API key and retry",
                    "SERPER_QUOTA_EXHAUSTED": "Review available credits in the Serper account; no additional plan is purchased automatically",
                }.get(capture["error_code"], "Check the Serper service and retry the search later")
            if capture.get("error_code") in {"GOOGLE_CHALLENGE", "GOOGLE_SESSION_INVALID"}:
                result["error_code"] = capture["error_code"]
                result["next_action"] = "Run .venv\\Scripts\\python.exe -m app.services.google_session and complete the Google verification yourself, then retry the search"
        if self.metrics:
            self.metrics.increment("retailer_searches_total")
            self.metrics.increment("retailer_search_seconds_total", time.monotonic() - started)
            if status == "FAILED":
                self.metrics.increment("retailer_search_errors_total")
        if capture.get("artifact_dir"):
            try:
                (Path(capture["artifact_dir"]) / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                result["warnings"].append("Could not save the analysis artifact; discoveries remain available")
        return result
