from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import asdict
from decimal import Decimal
from inspect import isawaitable
from types import SimpleNamespace

from app.domain.catalogue_contract import category_key
from app.domain.enums import RequestType
from app.domain.schemas import RequirementSet
from app.domain.specifications import constraint_evidence, spec_key, spec_text
from app.importers.normalization import normalize_sku
from app.services.jib_advice_product_finder import os_edition_status
from app.services.supplier_search import Evidence, WebOffer

logger = logging.getLogger(__name__)

_RETAILER_DETAILS = {
    "jib": (
        "JIB",
        "https://www.jib.co.th/web/about/",
        "JIB contact page lists its Bangkok headquarters and official contact channels.",
    ),
    "advice": (
        "Advice",
        "https://www.advice.co.th/contactus",
        "Advice contact page lists its Nonthaburi headquarters and official contact channels.",
    ),
    "banana": (
        "BaNANA",
        "https://www.bnn.in.th/th",
        "BaNANA's Organization structured data identifies Com7 and its Bangkok address.",
    ),
}


def _extra_value(requirements, *terms):
    for name, value in requirements.extra_constraints.items():
        key = str(name).casefold()
        if any(term in key for term in terms):
            return str(value).strip()
    return ""


def _category(value):
    if value and category_key(value) == "notebook":
        return "Notebook"
    aliases = {
        "mouse": "Mouse",
        "wireless mouse": "Mouse",
        "เมาส์": "Mouse",
        "เมาส์ไร้สาย": "Mouse",
        "ssd": "SSD",
        "solid state drive": "SSD",
        "laptop": "Notebook",
        "notebook": "Notebook",
        "โน้ตบุ๊ก": "Notebook",
        "โน๊ตบุ๊ค": "Notebook",
        "desktop": "Desktop",
        "monitor": "Monitor",
    }
    return aliases.get((value or "").casefold().strip(), value or "")


def _retailer_category(requirements):
    category = _category(requirements.category)
    if category.casefold() == "accessory" and _category(_extra_value(requirements, "accessory_type")) == "Mouse":
        return "Mouse"
    return category


def finder_arguments(requirements: RequirementSet) -> SimpleNamespace:
    quantity = requirements.quantity or 1
    budget = (
        int(Decimal(requirements.budget) // quantity)
        if requirements.budget is not None
        else 0
    )
    gpu = _extra_value(requirements, "gpu", "graphics", "video card", "vga")
    connection = spec_text(next((str(value) for key, value in requirements.extra_constraints.items()
                               if spec_key(key) == "connection"), ""))
    search_term = requirements.exact_sku or " ".join(
        value
        for value in (
            _retailer_category(requirements),
            "Bluetooth" if "bluetooth" in connection else
                "Wireless" if "2.4" in connection or "wireless" in connection else "",
            requirements.brand,
            str(requirements.extra_constraints.get("model") or ""),
            requirements.cpu_family,
            gpu,
        )
        if value
    )
    return SimpleNamespace(
        max_price=budget,
        min_ram=requirements.installed_ram_gb_min or 0,
        min_ssd=requirements.ssd_gb_min or 0,
        gpu=gpu,
        cpu=requirements.cpu_family or "",
        brand=requirements.brand or "",
        keyword="",
        exact_sku=requirements.exact_sku or "",
        search_term=search_term,
        extra_constraints=requirements.extra_constraints,
        quantity=quantity,
        category=_retailer_category(requirements),
        os_edition=requirements.os_edition or "",
        min_warranty=requirements.included_warranty_years_min or 0,
        screen_size_inches=(
            float(requirements.screen_size_inches)
            if requirements.screen_size_inches is not None
            else 0
        ),
        pages=1,
        max_details=6,
        evidence=2,
        delay=1.5,
        headful=False,
        out="",
        jib_url="https://www.jib.co.th/web/product/product_search",
        advice_url="",
        demo=False,
    )


class RetailerSupplierSearch:
    def __init__(self, runner=None, timeout_seconds=120, stores=("jib", "advice", "banana"),
                 *, cache=None, browser_runner=None, max_details=6, evidence_count=2, metrics=None):
        self.runner = runner
        self.timeout_seconds = timeout_seconds
        self.stores = stores
        self.cache = cache
        self.browser_runner = browser_runner
        self.max_details = max_details
        self.evidence_count = evidence_count
        self.metrics = metrics
        self.last_products = []
        if runner is None:
            from app.config import get_settings
            from app.services.retailer_cache import RetailerDiscoveryCache
            from app.services.retailer_browser import shared_browser_runner
            config = get_settings()
            self.cache = cache or RetailerDiscoveryCache(config.retailer_cache_dir,
                ttl_seconds=config.retailer_cache_ttl_seconds,
                max_entries=config.retailer_cache_max_entries)
            self.browser_runner = browser_runner or shared_browser_runner()

    def search(self, requirements: RequirementSet):
        args = finder_arguments(requirements)
        args.stores = self.stores
        args.max_details = self.max_details
        args.evidence = self.evidence_count
        args.store_timeout = max(1, self.timeout_seconds * 0.55)
        args.evidence_timeout = max(1, self.timeout_seconds * 0.35)
        started = time.monotonic()
        cache_status = "disabled"
        launches_before = self.browser_runner.launch_count if self.browser_runner else 0
        try:
            if self.runner is None:
                from app.services import jib_advice_product_finder as finder
                params = vars(args)
                cached = self.cache.get(params)
                async def operation(browser):
                    nonlocal cache_status
                    cache_status = "miss"
                    if cached:
                        try:
                            products = [finder.Product(**p) for p in cached['products']]
                        except (TypeError, KeyError):
                            products = []
                        if products:
                            try:
                                result = await asyncio.wait_for(finder.recheck_products(browser, products, args),
                                                                timeout=args.evidence_timeout)
                            except TimeoutError:
                                result = {'products': []}
                            if result['products']:
                                cache_status = "hit"
                                return result
                    result = await finder.search_products(args, browser=browser)
                    self.cache.put(params, {**result, 'products': [asdict(p) for p in result['products']]})
                    return result
                result = self.browser_runner.run(operation, timeout=self.timeout_seconds)
            else:
                result = self.runner(args)
                if isawaitable(result):
                    result = asyncio.run(
                        asyncio.wait_for(result, timeout=self.timeout_seconds)
                    )
        except TimeoutError:
            self._record_search(started, cache_status, launches_before, failed=True)
            return self._failed("Retailer script search timed out")
        except Exception as exc:
            self._record_search(started, cache_status, launches_before, failed=True)
            logger.warning("Retailer script search failed: %s", type(exc).__name__)
            return self._failed("Retailer script search failed or is unavailable")

        self.last_products = result.get("products", [])
        elapsed = time.monotonic() - started
        self._record_search(started, cache_status, launches_before, failed=bool(result.get('errors')))

        warnings = [
            "Retailer script search is bounded and does not cover the complete websites"
        ]
        for error in result.get("errors", []):
            message = " ".join(str(error).split())
            if message:
                warnings.append(message[:240])
        offers = []
        for product in result.get("products", []):
            offer = self._offer(product, requirements)
            if offer is not None:
                offers.append(offer)
        if not offers and result.get("spec_candidates"):
            warnings.append(
                "Products were found but none passed the specification, quantity, and detail-page checks"
            )
        status = "FOUND" if offers else "FAILED" if result.get("errors") else "NOT_FOUND"
        offers.sort(key=lambda offer: (bool(offer["mismatched"]), len(offer["unverified"])))
        shortlisted, overflow, counts = [], [], {}
        for offer in offers:
            supplier = offer["supplier"]
            if counts.get(supplier, 0) < 2:
                shortlisted.append(offer)
                counts[supplier] = counts.get(supplier, 0) + 1
            else:
                overflow.append(offer)
        shortlisted.extend(overflow[: 6 - len(shortlisted)])
        return {
            "status": status,
            "offers": shortlisted,
            "warnings": list(dict.fromkeys(warnings)),
            "coverage": result.get("coverage", []),
            "cache": {"status": cache_status, "fresh_recheck": cache_status == "hit"},
            "timing": {"seconds": round(elapsed, 3), "browser_launches":
                       self.browser_runner.launch_count if self.browser_runner else 0},
        }

    def _record_search(self, started, cache_status, launches_before, *, failed):
        if self.metrics:
            self.metrics.increment("retailer_searches_total")
            self.metrics.increment("retailer_cache_" + cache_status + "_total")
            self.metrics.increment("retailer_search_seconds_total", time.monotonic() - started)
            if failed:
                self.metrics.increment("retailer_search_errors_total")
            if self.browser_runner:
                self.metrics.increment("retailer_browser_launches_total",
                                       self.browser_runner.launch_count - launches_before)

    @staticmethod
    def _offer(product, requirements):
        from app.domain.web_stock import UNAVAILABLE_STOCK
        if (product.stock_status != "in_stock"
                or (product.stock_remaining is not None and product.stock_remaining <= 0)
                or UNAVAILABLE_STOCK.search(product.stock_reason)):
            return None
        quantity = requirements.quantity or 1
        retailer = _RETAILER_DETAILS.get(product.store)
        if retailer is None:
            return None
        name, contact_url, supplier_evidence = retailer
        checks = RetailerSupplierSearch._checks(product, requirements)
        if any(
            check.status == "mismatch"
            and check.requirement not in {"quantity", "budget"}
            for check in checks
        ):
            return None
        if product.stock_remaining is None:
            stock_summary = (
                f"In stock; quantity not displayed; requested {quantity}; {product.stock_reason}"
            )
        else:
            stock_summary = (
                f"{product.stock_remaining} available; requested {quantity}; "
                f"{product.stock_reason}"
            )
        recheck = f"; rechecked {product.checked_at}" if product.evidence else ""
        return {
            **WebOffer(
                supplier=name,
                product=product.name,
                url=product.url,
                thai_supplier_evidence=supplier_evidence,
                thai_supplier_url=contact_url,
                price_text=(
                    f"{product.price_thb:,} THB (website price)"
                    if product.price_thb is not None
                    else "Price not shown on product page"
                ),
                stock_text=(stock_summary + recheck)[:200],
                stock_status=product.stock_status,
                stock_count=product.stock_remaining,
                checks=checks,
            ).model_dump(),
            "unverified": sorted(
                check.requirement
                for check in checks
                if check.status == "unverified"
            ),
            "mismatched": sorted(
                check.requirement
                for check in checks
                if check.status == "mismatch"
            ),
            "checked_at": product.checked_at,
            "unit_cost_thb": str(product.price_thb) if product.price_thb is not None else None,
            "evidence_image": product.evidence or None,
            "source_excerpt": getattr(product, "source_excerpt", ""),
            "source_schema": getattr(product, "source_schema", None),
        }

    @staticmethod
    def _checks(product, requirements):
        checks = []

        def add(key, status, detail):
            checks.append(Evidence(requirement=key, status=status, evidence=detail))

        if requirements.request_type == RequestType.EXACT_SKU:
            requested = normalize_sku(requirements.exact_sku)
            observed = normalize_sku(product.name)
            add(
                "exact_sku",
                "matched"
                if re.search(r"(?<![A-Z0-9_-])" + re.escape(requested) + r"(?![A-Z0-9_-])", observed)
                else "unverified",
                f"Requested identifier: {requirements.exact_sku}; page title: {product.name}",
            )
        quantity = requirements.quantity or 1
        if product.stock_status == "out_of_stock" or (
            product.stock_remaining is not None
            and product.stock_remaining < quantity
        ):
            quantity_status = "mismatch"
        elif (
            product.stock_status == "in_stock"
            and product.stock_remaining is not None
            and product.stock_remaining >= quantity
        ):
            quantity_status = "matched"
        else:
            quantity_status = "unverified"
        add(
            "quantity",
            quantity_status,
            f"Page states {product.stock_remaining} available; requested {quantity}. {product.stock_reason}",
        )
        add(
            "page_recheck",
            "matched" if product.evidence else "unverified",
            f"Product detail and stock were rechecked with a screenshot at {product.checked_at}"
            if product.evidence
            else "No screenshot recheck was completed",
        )
        if requirements.budget is not None:
            if product.price_thb is None:
                add("budget", "unverified", "Product page price was not available")
            else:
                total = Decimal(product.price_thb) * quantity
                add(
                    "budget",
                    "matched" if total <= requirements.budget else "mismatch",
                    f"Website total {total} THB for {quantity} units; budget {requirements.budget} THB",
                )
        for field, value, observed in (
            (
                "category",
                _retailer_category(requirements),
                getattr(product, "category", None),
            ),
            ("brand", requirements.brand, product.brand),
            ("cpu_family", requirements.cpu_family, product.cpu),
            ("gpu", _extra_value(requirements, "gpu", "graphics", "video card", "vga"), product.gpu),
        ):
            if value:
                requested_value = value.casefold()
                observed_value = observed.casefold() if observed else ""
                if field == "category":
                    requested_value = _category(value).casefold()
                    observed_value = _category(observed).casefold()
                elif field == "gpu":
                    requested_value = re.sub(r"[\s-]+", "", requested_value)
                    observed_value = re.sub(r"[\s-]+", "", observed_value)
                status = (
                    "matched"
                    if observed and requested_value in observed_value
                    else "unverified"
                    if not observed
                    else "mismatch"
                )
                add(field, status, f"Requested {value}; page shows {observed or 'no value'}")
        for field, value, observed in (
            ("installed_ram_gb_min", requirements.installed_ram_gb_min, product.ram_gb),
            ("ssd_gb_min", requirements.ssd_gb_min, product.ssd_gb),
        ):
            if value is not None:
                status = "matched" if observed is not None and observed >= value else "unverified" if observed is None else "mismatch"
                add(field, status, f"Requested at least {value} GB; page shows {observed or 'no value'} GB")
        if requirements.os_edition:
            observed = getattr(product, "os_edition", None)
            status = os_edition_status(requirements.os_edition, observed)
            add("os_edition", status, f"Requested {requirements.os_edition}; page shows {observed or 'no value'}")
        if requirements.included_warranty_years_min is not None:
            observed = getattr(product, "warranty_years", None)
            minimum = requirements.included_warranty_years_min
            status = "matched" if observed is not None and observed >= minimum else "unverified" if observed is None else "mismatch"
            add("included_warranty_years_min", status, f"Requested at least {minimum} years; page shows {observed or 'no value'}")
        if requirements.screen_size_inches is not None:
            observed = getattr(product, "screen_size_inches", None)
            status = "matched" if observed is not None and Decimal(str(observed)) == requirements.screen_size_inches else "unverified" if observed is None else "mismatch"
            add("screen_size_inches", status, f"Requested {requirements.screen_size_inches} inches; page shows {observed or 'no value'}")
        for name, value in requirements.extra_constraints.items():
            if any(term in str(name).casefold() for term in ("gpu", "graphics", "video card", "vga")):
                continue
            status, detail = constraint_evidence(name, value, getattr(product, "source_excerpt", ""))
            add(f"extra_constraints.{name}", status, detail)
        return checks

    @staticmethod
    def _failed(reason):
        logger.warning("Retailer script search: %s", reason)
        return {"status": "FAILED", "offers": [], "warnings": [reason], "error": reason}


JibAdviceSupplierSearch = RetailerSupplierSearch
