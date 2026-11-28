"""Google discovery, captured-page analysis, and evidence-backed sourcing results."""
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from app.domain.configuration_constraints import CONFIGURATION_KEYS, configuration_branches
from app.domain.monitor_shape import monitor_shape_requirements, screen_shape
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

    for key, requested_shape in monitor_shape_requirements(requirements).items():
        row = checks[key]
        shape = screen_shape(row["evidence"])
        if shape and shape != requested_shape:
            check(key, "mismatch", row["evidence"])
        elif row["status"] == "matched" and shape is None:
            check(key, "unverified", row["evidence"])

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
                 timeout_seconds=None, artifact_dir=None, metrics=None, config=None, discovery=None, analysis_workers=2,
                 use_cache=True):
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
        self.analysis_workers = min(2, max(1, analysis_workers))
        self.use_cache = use_cache

    def _discover_and_capture(self, requirements, query=None):
        from app.services.google_product_search import capture_pages, search_query
        from app.services.web_search_cache import PUBLIC_PAGE_CACHE
        started = time.monotonic()
        discovery = self.discovery.search(query or search_query(requirements), limit=self.max_results)
        discovery_seconds = time.monotonic() - started
        remaining = self.timeout_seconds - (time.monotonic() - started)
        if not discovery.get("errors") and discovery.get("results") and remaining > 0:
            try:
                captured = self.browser_runner.run(lambda browser: capture_pages(browser, requirements,
                    max_results=self.max_results, timeout_seconds=remaining, artifact_dir=self.artifact_dir,
                    discovery=discovery, page_cache=PUBLIC_PAGE_CACHE if self.use_cache else None), timeout=remaining + 5)
                captured["phase_timing"] = {"discovery_seconds": round(discovery_seconds, 3),
                    "capture_seconds": round(time.monotonic() - started - discovery_seconds, 3)}
                return captured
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

    def search(self, requirements, *, knowledge_pages=(), supplier_lookup=None):
        started = time.monotonic()
        from app.services.google_product_search import THAI_BUY_SUFFIX, specification_query
        from app.services.model_sourcing import listing_model_identifier, merge_model_evidence, model_key
        model = requirements.extra_constraints.get("model")
        shape_required = bool(monitor_shape_requirements(requirements))
        if requirements.exact_sku or model:
            context = (requirements.extra_constraints.get('product_type') or requirements.category
                if model and len(str(model).split()) == 1 and len(str(model)) <= 5 else None)
            query = " ".join(str(v) for v in (requirements.brand, requirements.exact_sku or model,
                context, THAI_BUY_SUFFIX) if v)
            result = self._search_once(requirements, query=query)
            if (result.get('status') == 'NOT_FOUND' and requirements.exact_sku and model
                    and str(model).casefold() != requirements.exact_sku.casefold()):
                model_query = ' '.join(str(v) for v in (requirements.brand, model, THAI_BUY_SUFFIX) if v)
                fallback = self._search_once(requirements, query=model_query)
                fallback.setdefault('timing', {})['seconds'] = round(time.monotonic() - started, 3)
                fallback.setdefault('warnings', []).append(
                    'Expanded discovery using the supplied model while retaining exact part-number verification')
                return fallback
            if (model and not requirements.exact_sku and result.get('status') == 'NOT_FOUND'
                    and result.get('coverage', {}).get('readable', 0)):
                detail = requirements.extra_constraints.get('design_features') or context
                fallback_query = ' '.join(str(v) for v in (requirements.brand, model,
                    detail if isinstance(detail, str) and len(detail) <= 80 else context,
                    THAI_BUY_SUFFIX, '-site:youtube.com -site:facebook.com -site:shopee.co.th '
                    '-site:lazada.co.th -site:shop.tiktok.com') if v)
                fallback = self._search_once(requirements, query=fallback_query)
                fallback.setdefault('timing', {})['seconds'] = round(time.monotonic() - started, 3)
                fallback.setdefault('coverage', {})['partial'] = bool(
                    fallback.get('coverage', {}).get('partial') or result.get('coverage', {}).get('partial'))
                fallback['warnings'] = list(dict.fromkeys([*result.get('warnings', []), *fallback.get('warnings', [])]))
                fallback.setdefault('warnings', []).append(
                    'Initial pages yielded no verified offer; continued with independent retailer pages')
                return fallback
            return result
        started = time.monotonic()
        candidates, phases, warnings = [], [], []
        if knowledge_pages:
            knowledge_started = time.monotonic()
            if any(page.get("retrieval_has_more") or page.get("text_truncated") for page in knowledge_pages):
                warnings.append("Supplier knowledge retrieval is partial; additional source sections remain available")
            candidates.extend(self._find_models(requirements, list(knowledge_pages), warnings))
            phases.append({"phase": "cached_model_discovery", "seconds": round(time.monotonic() - knowledge_started, 3)})
        # Existing supplier documents get first use; web research fills missing model/spec evidence.
        if not any(row["status"] == "VERIFIED" for row in candidates):
            query = specification_query(requirements) + " specifications datasheet"
            try:
                capture = self.capture(requirements) if self.capture else self._discover_and_capture(requirements, query)
                phases.append({"phase": "model_discovery", "query": query, "artifact_dir": capture.get("artifact_dir")})
                warnings.extend(capture.get("errors", []))
                pages = [p for p in capture.get("pages", []) if p.get("status") == "captured"]
                model_started = time.monotonic()
                candidates.extend(self._find_models(requirements, pages, warnings, capture.get("artifact_dir")))
                phases[-1].update(**capture.get("phase_timing", {}),
                    analysis_seconds=round(time.monotonic() - model_started, 3))
                if len(pages) != len(capture.get("results", [])):
                    warnings.append("Model research could not read every source; coverage is incomplete")
            except Exception as exc:
                logger.warning("Model discovery failed: %s", type(exc).__name__)
                warnings.append("Model discovery failed; retaining the original specification search")
        broad_result = None
        if not candidates:
            listings = []
            broad_result = self._search_once(requirements, listing_pages=listings)
            if broad_result["status"] == "NOT_FOUND" and listings:
                model_started = time.monotonic()
                found = self._find_models(requirements, listings, warnings, broad_result.get("artifact_dir"))
                candidates.extend({**row, "model": listing_model_identifier(row["model"])}
                                  for row in found if row["status"] == "VERIFIED")
                warnings.extend(broad_result.get("warnings", []))
                phases.append({"phase": "retailer_listing_model_discovery", "query": broad_result.get("query"),
                    "artifact_dir": broad_result.get("artifact_dir"), "pages": len(listings),
                    "seconds": round(time.monotonic() - model_started, 3)})
        candidates.sort(key=lambda row: row["status"] != "VERIFIED")
        unique = {}
        for candidate in candidates:
            unique.setdefault(model_key(candidate["brand"] + candidate["model"]), candidate)
        candidates = list(unique.values())
        if broad_result is not None:
            candidates = candidates[:3]
        supplier_matches = []
        if supplier_lookup and candidates:
            try:
                supplier_matches = supplier_lookup(candidates)
            except Exception as exc:
                logger.warning("Discovered model supplier recheck failed: %s", type(exc).__name__)
                warnings.append("Supplier model recheck failed; supplier coverage remains incomplete")
        if not candidates:
            result = broad_result
            warnings.append("No evidence-backed model identified; searched the original specifications")
        else:
            results, offers = [], {}
            for candidate in candidates[:3]:
                query = f"{candidate['brand']} {candidate['model']} {THAI_BUY_SUFFIX}"
                narrowed = requirements.model_copy(update={"brand": candidate["brand"],
                    "extra_constraints": {**requirements.extra_constraints, "model": candidate["model"]}})
                found = self._search_once(narrowed, query=query)
                results.append(found)
                phases.append({"phase": "retailer_price", "query": query, "status": found["status"],
                    "artifact_dir": found.get("artifact_dir"), "timing": found.get("timing", {})})
                warnings.extend(found.get("warnings", []))
                for offer in found["offers"]:
                    checked = merge_model_evidence(offer, candidate)
                    if checked and not any(key not in {"quantity", "stock_status", "budget"} for key in checked["mismatched"]):
                        offers.setdefault(checked["url"], checked)
            result = {**results[0], "offers": list(offers.values()),
                "status": "FOUND" if offers else "FAILED" if any(r["status"] == "FAILED" for r in results) else "NOT_FOUND",
                "search_results": [hit for r in results for hit in r.get("search_results", [])
                    if hit["url"] in offers]}
            if len(candidates) > 3:
                warnings.append(f"Searched prices for 3 of {len(candidates)} identified models; remaining models retained")
            if shape_required and not offers and broad_result is None:
                fallback = self._search_once(requirements)
                phases.append({"phase": "retailer_specification_fallback", "query": fallback.get("query"),
                    "status": fallback["status"], "artifact_dir": fallback.get("artifact_dir"),
                    "timing": fallback.get("timing", {})})
                warnings.extend(fallback.get("warnings", []))
                if fallback["status"] == "FOUND" or result["status"] != "FAILED":
                    result = fallback
        result.update(model_candidates=candidates, supplier_model_matches=supplier_matches, search_phases=phases,
            warnings=list(dict.fromkeys([*result.get("warnings", []), *warnings])),
            timing={"seconds": round(time.monotonic() - started, 3)})
        if result["status"] != "FAILED":
            result.pop("error", None)
            result.pop("error_code", None)
            result.pop("next_action", None)
        else:
            result["error"] = "; ".join(result["warnings"])[:1000] or result.get("error", "Model sourcing failed")
        if result.get("artifact_dir"):
            try:
                (Path(result["artifact_dir"]) / "model-sourcing.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                result["warnings"].append("Could not save model sourcing audit")
        return result

    def _find_models(self, requirements, pages, warnings, artifact_dir=None):
        from app.services.model_sourcing import verified_candidates
        candidates = []
        def discover_batch(offset):
            from app.parsers.model_usage import collect_model_usage
            batch = pages[offset:offset + 4]
            started = time.monotonic()
            with collect_model_usage() as calls:
                extracted = self.analyser.discover_models(requirements, batch)
            return extracted, verified_candidates(requirements, batch, extracted), {
                "seconds": round(time.monotonic() - started, 3), "executions": calls}
        with ThreadPoolExecutor(max_workers=self.analysis_workers) as pool:
            futures = [(offset, pool.submit(discover_batch, offset)) for offset in range(0, len(pages), 4)]
            for offset, future in futures:
                try:
                    extracted, accepted, timing = future.result()
                    candidates.extend(accepted)
                    if artifact_dir:
                        (Path(artifact_dir) / f"models-{offset}.json").write_text(json.dumps(
                            {"extracted": extracted, "accepted": accepted, "timing": timing}, ensure_ascii=False, indent=2), encoding="utf-8")
                except (ValueError, OSError) as exc:
                    warnings.append(str(exc))
        return candidates

    def _search_once(self, requirements, *, query=None, listing_pages=None):
        started = time.monotonic()
        try:
            capture = self.capture(requirements) if self.capture else self._discover_and_capture(requirements, query)
        except Exception as exc:
            logger.warning("Google script search failed: %s", type(exc).__name__)
            return {"status": "FAILED", "offers": [], "error": "Google script search failed or timed out", "discovery_source": "google"}
        warnings = list(capture.get("errors", [])) + list(capture.get("warnings", []))
        pages = {page["id"]: page for page in capture.get("pages", [])}
        analyses = {}
        captured = [page for page in pages.values() if page.get("status") == "captured"
                    and (len(page.get("text", "").strip()) >= 10 or page.get("structured_data"))]
        part_pattern = (re.compile(r"(?<![A-Z0-9_./#-])" + re.escape(requirements.exact_sku) +
            r"(?![A-Z0-9_/#-]|\.[A-Z0-9])", re.I) if requirements.exact_sku else None)
        analysis_pages = [page for page in captured if part_pattern is None or part_pattern.search(source_text(page))]
        prefiltered = [{"page_id": page["id"], "url": page["url"], "reason": "Exact part number absent from captured evidence"}
                       for page in captured if page not in analysis_pages]
        quoted_part = f'"{requirements.exact_sku}"' if requirements.exact_sku else None
        model = requirements.extra_constraints.get('model')
        if (quoted_part and captured and not analysis_pages and quoted_part not in (query or capture.get("query", ""))
                and not (model and str(model).casefold() in (query or '').casefold())):
            strict_query = ' '.join(value for value in (requirements.brand, quoted_part) if value)
            result = self._search_once(requirements, query=strict_query)
            result.setdefault('warnings', []).append('Initial results lacked the requested part number; retried an exact quoted search')
            result.setdefault('timing', {})['seconds'] = round(time.monotonic() - started, 3)
            return result
        analysis_errors = {}
        analysis_started = time.monotonic()
        executions = []
        def analyse_batch(batch):
            from app.parsers.model_usage import collect_model_usage
            batch_started = time.monotonic()
            cache_hit = False
            with collect_model_usage() as calls:
                try:
                    if callable(getattr(self.analyser, "cache_key", None)):
                        from app.services.web_search_cache import PAGE_ANALYSIS_CACHE
                        canonical = [{**page, "id": str(index)} for index, page in enumerate(batch, 1)]
                        if self.use_cache:
                            values, cache_hit = PAGE_ANALYSIS_CACHE.get_or_compute(self.analyser.cache_key(requirements, canonical),
                                lambda: self.analyser.analyse(requirements, canonical),
                                cacheable=lambda rows: set(rows) == {page["id"] for page in canonical})
                        else:
                            values = self.analyser.analyse(requirements, canonical)
                        values = {page["id"]: {**values[str(index)], "page_id": page["id"]}
                                  for index, page in enumerate(batch, 1) if str(index) in values}
                    else:
                        values = self.analyser.analyse(requirements, batch)
                    error = None
                except (ValueError, OSError) as exc:
                    values, error = {}, str(exc)
            expected = {page["id"] for page in batch}
            return {key: value for key, value in values.items() if key in expected}, error, {
                "page_ids": sorted(expected), "seconds": round(time.monotonic() - batch_started, 3),
                "executions": calls, "cache_hit": cache_hit}

        batches = [analysis_pages[offset:offset + 4] for offset in range(0, len(analysis_pages), 4)]
        with ThreadPoolExecutor(max_workers=self.analysis_workers) as pool:
            futures = [pool.submit(analyse_batch, batch) for batch in batches]
            for batch, future in zip(batches, futures):
                values, error, timing = future.result()
                analyses.update(values)
                executions.append(timing)
                if error:
                    analysis_errors.update({page["id"]: error for page in batch})
            missing = [[page] for page in analysis_pages if page["id"] not in analyses]
            retries = [pool.submit(analyse_batch, batch) for batch in missing]
            for batch, future in zip(missing, retries):
                values, error, timing = future.result()
                analyses.update(values)
                executions.append({**timing, "retry": True})
                if error:
                    analysis_errors[batch[0]["id"]] = error
        analysis_seconds = time.monotonic() - analysis_started
        offers = []
        accepted_hits = []
        required_shape_keys = set(monitor_shape_requirements(requirements))
        from app.services.thai_market import thai_market_rank
        for hit in capture.get("results", []):
            if not public_url(hit.get("url", "")):
                continue
            analysis = analyses.get(hit["id"])
            page = pages.get(hit["id"])
            if not analysis or not page or page.get("status") != "captured" or not analysis["is_product"]:
                continue
            offer = build_offer(hit, page, analysis, requirements)
            if thai_market_rank(offer["url"], offer["price_text"]) == 2:
                continue
            identity_keys = {"product_identity"} | required_shape_keys | {
                key for key in ("category", "brand", "exact_sku") if getattr(requirements, key)}
            # An exact part can remain a review candidate with an unknown manufacturer label.
            if requirements.exact_sku and any(check["requirement"] == "exact_sku" and check["status"] == "matched"
                                               for check in offer["checks"]):
                identity_keys.discard("brand")
            if any(check["status"] != "matched" for check in offer["checks"] if check["requirement"] in identity_keys):
                continue
            if any(key not in {"budget", "quantity", "stock_status"} for key in offer["mismatched"]):
                continue
            offers.append(offer)
            accepted_hits.append(hit)
        offers.sort(key=lambda row: thai_market_rank(row["url"], row["price_text"]))
        captured_ids = {page["id"] for page in captured}
        capture_failures = [{"page_id": hit["id"], "url": hit["url"],
                             "reason": pages.get(hit["id"], {}).get("error") or "Product-page content was empty or unavailable"}
                            for hit in capture.get("results", [])
                            if hit["id"] not in captured_ids]
        analysis_failures = [{"page_id": page["id"], "url": page["url"],
                              "reason": analysis_errors.get(page["id"], "Codex did not return this page after retry")}
                             for page in analysis_pages if page["id"] not in analyses]
        incomplete = bool(capture_failures or analysis_failures or any(
            row.get("status") == "FAILED" for row in capture.get("store_coverage", [])))
        if capture_failures:
            warnings.append(f"Could not read {len(capture_failures)} product pages; processed the remaining pages")
        if analysis_failures:
            warnings.append(f"Could not analyse {len(analysis_failures)} product pages after retry")
            warnings.extend(dict.fromkeys(row["reason"] for row in analysis_failures))
        if incomplete:
            warnings.append("Some pages could not be captured or analysed and were excluded")
        status = "FOUND" if offers else "FAILED" if capture.get("errors") or (incomplete and not analyses) else "NOT_FOUND"
        if listing_pages is not None and status == "NOT_FOUND":
            listing_pages.extend(page for page in analysis_pages if page["id"] in analyses
                                 and not analyses[page["id"]]["is_product"])
        result = {"status": status, "offers": offers,
            "discovery_source": "google", "query": capture.get("query", ""),
            "search_provider": capture.get("search_provider", "serper"),
            "search_url": capture.get("search_url", ""), "search_results": accepted_hits,
            "warnings": warnings, "artifact_dir": capture.get("artifact_dir"),
            "google_session": capture.get("google_session", "not_used"),
            "analysis": {"model": self.analyser.model, "reasoning_effort": self.analyser.reasoning_effort},
            "coverage": {"discovered": len(capture.get("results", [])), "readable": len(captured),
                         "stores": capture.get("store_coverage", []),
                         "cached_pages": sum(bool(page.get("cache_hit")) for page in captured),
                         "analysed": len(analyses), "capture_failures": capture_failures,
                         "prefiltered_pages": prefiltered,
                         "analysis_failures": analysis_failures, "partial": incomplete or any(
                             row.get("partial") for row in capture.get("store_coverage", []))},
            "timing": {"seconds": round(time.monotonic() - started, 3),
                       **capture.get("phase_timing", {}), "analysis_seconds": round(analysis_seconds, 3),
                       "analysis_workers": self.analysis_workers, "batches": executions}}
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
                (Path(capture["artifact_dir"]) / "analysis.json").write_text(json.dumps(
                    {"pages": analyses, "coverage": result["coverage"]}, ensure_ascii=False, indent=2), encoding="utf-8")
                (Path(capture["artifact_dir"]) / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                result["warnings"].append("Could not save the analysis artifact; discoveries remain available")
        return result
