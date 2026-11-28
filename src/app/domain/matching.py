from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from app.domain.enums import EnquiryStatus, RejectionCode, RequestType
from app.domain.catalogue_contract import attribute_key, attribute_matches, attribute_value_key, category_constraint_status, needs_attribute_review
from app.domain.specifications import NUMERIC_ATTRIBUTES, SPEC_KEYS, constraint_evidence, numeric_constraint_status
from app.domain.attribute_queries import base_attribute_key, numeric_attribute_status
from app.domain.pricing import PricingPolicy, TrialPricingPolicy
from app.domain.schemas import (
    CandidateEvaluation,
    CatalogueOffer,
    RequirementSet,
    SelectionResult,
    SupplierOffer,
)
from app.importers.normalization import normalize_sku

SPEC_REQUIRED_FIELDS = (
    "quantity",
    "category",
)


def _canonical_text(value: str | None) -> str | None:
    if value is None:
        return None
    return " ".join(value.split()).casefold()


def _same_text(left: str | None, right: str | None) -> bool:
    return _canonical_text(left) == _canonical_text(right)


def missing_requirement_fields(requirements: RequirementSet) -> list[str]:
    if requirements.request_type == RequestType.EXACT_SKU:
        fields = ("quantity", "exact_sku")
    else:
        fields = SPEC_REQUIRED_FIELDS
        model = requirements.extra_constraints.get("model")
        if isinstance(model, str) and model.strip():
            fields = ("quantity",)
    missing = [field for field in fields if getattr(requirements, field) in (None, "")]
    if (
        requirements.quantity is not None
        and requirements.quantity <= 0
        and "quantity" not in missing
    ):
        missing.append("quantity")
    questions = requirements.raw_extraction.get("clarification_questions", [])
    if isinstance(questions, list) and any(isinstance(q, str) and q.strip() for q in questions):
        missing.append("clarification_questions")
    return missing


def extra_constraint_checks(product, requirements):
    if not requirements.extra_constraints:
        return []
    from app.domain.configuration_constraints import CONFIGURATION_KEYS, configuration_check
    from app.domain.catalogue_contract import product_type_evidence
    from app.domain.monitor_shape import screen_shape, simple_screen_shape
    from app.domain.print_volume import monthly_volume_check
    attributes = {attribute_key(key): value for key, value in product.attributes.items()}
    for field in ("brand", "cpu_family", "os_edition", "installed_ram_gb", "max_ram_gb",
                  "ssd_gb", "included_warranty_years", "screen_size_inches"):
        value = getattr(product, field, None)
        if value is not None:
            attributes.setdefault(field, value)
    checks = []
    for key, expected in requirements.extra_constraints.items():
        canonical = attribute_key(key)
        if canonical in CONFIGURATION_KEYS:
            checks.append(configuration_check(key, expected, lambda branch: extra_constraint_checks(
                product, requirements.model_copy(update={'extra_constraints': branch}))))
            continue
        monthly = monthly_volume_check(canonical, expected, attributes, product.attribute_units, product.knowledge_evidence)
        if monthly is not None:
            checks.append(monthly)
            continue
        base = NUMERIC_ATTRIBUTES.get(canonical, base_attribute_key(canonical))
        actual = attributes.get(canonical, attributes.get(base))
        if canonical == "interface" and actual is None:
            ports = attributes.get("ports")
            if isinstance(ports, list) and ports and all(isinstance(port, str) for port in ports):
                actual = " AND ".join(ports)
            elif isinstance(ports, str):
                actual = ports
        if canonical == "model" and isinstance(expected, str) and any(
                normalize_sku(expected) == normalize_sku(alias) for alias in product.identifier_aliases):
            actual = expected
        if canonical == "model" and isinstance(expected, str):
            series = attributes.get("product_series")
            if (isinstance(series, str) and series.strip()
                    and product.knowledge_evidence.get("product_series", {}).get("status") != "conflict"
                    and attribute_value_key("model", series) == attribute_value_key("model", expected)):
                actual = series
        if product.knowledge_evidence.get(base, {}).get("status") == "conflict":
            checks.append({"requirement": key, "requested": expected, "actual": actual, "status": "conflict"})
            continue
        requested_shape = simple_screen_shape(canonical, expected)
        if requested_shape and category_constraint_status(product, "Monitor") == "pass":
            title = product.product_name or ""
            observed_shape = (simple_screen_shape(canonical, actual) or screen_shape(str(actual))
                              if actual is not None else screen_shape(title))
            if observed_shape:
                check = {"requirement": key, "requested": expected, "actual": observed_shape,
                         "status": "pass" if observed_shape == requested_shape else "fail"}
                if actual is None:
                    check["evidence"] = title
                checks.append(check)
                continue
        if canonical == "product_type":
            actual, type_status = product_type_evidence(product)
            if type_status == "conflict":
                checks.append({"requirement": key, "requested": expected, "actual": None, "status": "conflict"})
                continue
        unknown = actual is None or needs_attribute_review({key: expected}, set(attributes) | ({canonical} if actual is not None else set()))
        if not unknown and canonical in NUMERIC_ATTRIBUTES:
            checks.append({"requirement": key, "requested": expected, "actual": actual,
                "status": numeric_constraint_status(canonical, actual, expected,
                    unit=product.attribute_units.get(canonical, product.attribute_units.get(base)))})
            continue
        if (not unknown and canonical not in SPEC_KEYS and canonical not in NUMERIC_ATTRIBUTES
                and isinstance(actual, (int, float, Decimal)) and not isinstance(actual, bool)):
            checks.append({"requirement": key, "requested": expected, "actual": actual,
                "status": numeric_attribute_status(canonical, actual, expected,
                    unit=product.attribute_units.get(canonical, product.attribute_units.get(base)))})
            continue
        if not unknown and canonical in SPEC_KEYS:
            evidence_status, explanation = constraint_evidence(canonical, expected, str(actual))
            checks.append({"requirement": key, "requested": expected, "actual": actual,
                "status": {"matched": "pass", "mismatch": "fail", "unverified": "unknown"}[evidence_status],
                "explanation": explanation})
            continue
        matched = not unknown and attribute_matches(key, actual, expected,
            unit=product.attribute_units.get(canonical, product.attribute_units.get(base)))
        checks.append({"requirement": key, "requested": expected, "actual": actual,
                       "status": "unknown" if unknown else "pass" if matched else "fail"})
    return checks


def core_constraint_checks(product, requirements):
    checks = []
    for requirement, field, minimum in (
        ("category", "category", False), ("brand", "brand", False),
        ("cpu_family", "cpu_family", False), ("os_edition", "os_edition", False),
        ("installed_ram_gb_min", "installed_ram_gb", True), ("ssd_gb_min", "ssd_gb", True),
        ("included_warranty_years_min", "included_warranty_years", True),
        ("screen_size_inches", "screen_size_inches", False),
    ):
        expected = getattr(requirements, requirement)
        if expected is None:
            continue
        actual = getattr(product, field)
        status = "unknown"
        if field == "category":
            status = category_constraint_status(product, expected)
        elif product.knowledge_evidence.get(field, {}).get("status") == "conflict":
            status = "conflict"
        elif actual is not None:
            matched = (actual >= expected if minimum else _same_text(actual, expected)
                if isinstance(actual, str) else actual == expected)
            status = "pass" if matched else "fail"
        checks.append({"requirement": requirement, "requested": str(expected),
            "actual": str(actual) if actual is not None else None, "status": status})
    return checks


def _evaluate_product(product, requirements, primary_sku_known, exact_sku_unknown=False):
    if product is None:
        return [RejectionCode.UNKNOWN_SKU], []
    extra = extra_constraint_checks(product, requirements)
    core = core_constraint_checks(product, requirements)
    checks = extra + core
    if exact_sku_unknown:
        return [RejectionCode.UNKNOWN_SKU], checks
    codes: list[RejectionCode] = []
    if product.extraction_status not in {'LEGACY','COMPLETE'}:
        codes.append(RejectionCode.CATALOGUE_DATA_UNVERIFIED)
    if not _same_text(product.lifecycle, "Active"):
        codes.append(RejectionCode.INACTIVE_PRODUCT)
    for check in extra:
        if check["status"] in {"unknown", "conflict"}:
            codes.append(RejectionCode.EXTRA_CONSTRAINT_UNVERIFIED)
        elif check["status"] == "fail":
            codes.append(RejectionCode.EXTRA_CONSTRAINT_FAILED)
    if requirements.request_type == RequestType.EXACT_SKU:
        requested = normalize_sku(requirements.exact_sku)
        product_part_number = (
            normalize_sku(product.manufacturer_part_number)
            if product.manufacturer_part_number
            and product.manufacturer_part_number.strip()
            else None
        )
        if product.sku_normalized != requested and (primary_sku_known or
                (product_part_number != requested and requested not in product.identifier_aliases)):
            codes.append(RejectionCode.SKU_MISMATCH)
    failures = {"category": RejectionCode.CATEGORY_MISMATCH, "brand": RejectionCode.BRAND_MISMATCH,
        "cpu_family": RejectionCode.CPU_MISMATCH, "os_edition": RejectionCode.OS_MISMATCH,
        "installed_ram_gb_min": RejectionCode.RAM_TOO_LOW, "ssd_gb_min": RejectionCode.SSD_TOO_LOW,
        "included_warranty_years_min": RejectionCode.WARRANTY_TOO_SHORT,
        "screen_size_inches": RejectionCode.SCREEN_MISMATCH}
    for check in core:
        if check["status"] == "fail":
            codes.append(failures[check["requirement"]])
        elif check["status"] in {"unknown", "conflict"}:
            codes.append(RejectionCode.WARRANTY_UNVERIFIED if check["requirement"] == "included_warranty_years_min"
                else RejectionCode.EXTRA_CONSTRAINT_UNVERIFIED)
    return codes, checks


def _latest_supplier_offers(offers: list[SupplierOffer]) -> list[SupplierOffer]:
    latest: dict[tuple[int, str], SupplierOffer] = {}
    for offer in offers:
        key = (offer.supplier_id, offer.sku_normalized)
        current = latest.get(key)
        if current is None:
            latest[key] = offer
            continue
        current_time = current.source_timestamp
        offer_time = offer.source_timestamp
        if (
            offer_time is not None
            and (
                current_time is None
                or offer_time > current_time
                or (offer_time == current_time and offer.id > current.id)
            )
        ) or (offer_time is None and current_time is None and offer.id > current.id):
            latest[key] = offer
    return list(latest.values())


def _supplier_rejections(
    offer: SupplierOffer, evaluation_time: datetime
) -> tuple[list[RejectionCode], int | None]:
    codes = [
        RejectionCode(code) for code in offer.validation_codes if code in RejectionCode
    ]
    if offer.unit_cost_thb is None or offer.unit_cost_thb <= 0:
        codes.append(RejectionCode.INVALID_PRICE)
    if offer.currency_normalized != "THB":
        codes.append(RejectionCode.NON_THAI_CURRENCY)
    if offer.stock_qty is None:
        codes.append(RejectionCode.UNKNOWN_STOCK)
    elif offer.stock_qty <= 0:
        codes.append(RejectionCode.INSUFFICIENT_STOCK)
    age_seconds = None
    if offer.source_timestamp is not None:
        age = evaluation_time - offer.source_timestamp
        age_seconds = int(age.total_seconds())
        if age < timedelta(0):
            codes.append(RejectionCode.FUTURE_TIMESTAMP)
    if offer.has_open_conflict:
        codes.append(RejectionCode.SUPPLIER_DATA_CONFLICT)
    return list(dict.fromkeys(codes)), age_seconds


def select_offer(
    requirements: RequirementSet,
    catalogue_products: list[CatalogueOffer],
    supplier_observations: list[SupplierOffer],
    evaluation_time: datetime,
    pricing: PricingPolicy | None = None,
) -> SelectionResult:
    missing = missing_requirement_fields(requirements)
    if missing:
        return SelectionResult(
            status=EnquiryStatus.NEEDS_CLARIFICATION,
            missing_fields=missing,
            explanation=f"Missing mandatory requirements: {', '.join(missing)}",
        )
    products = {product.sku_normalized: product for product in catalogue_products}
    products_by_id = {product.id: product for product in catalogue_products}
    requested_sku = (
        normalize_sku(requirements.exact_sku)
        if requirements.request_type == RequestType.EXACT_SKU
        else None
    )
    exact_sku_known = requested_sku is not None and any(
        requested_sku
        in {
            product.sku_normalized,
            *product.identifier_aliases,
            normalize_sku(product.manufacturer_part_number)
            if product.manufacturer_part_number
            and product.manufacturer_part_number.strip()
            else None,
        }
        for product in catalogue_products
    )
    exact_sku_unknown = requested_sku is not None and not exact_sku_known
    primary_sku_known = requested_sku in products
    if exact_sku_known and not primary_sku_known:
        matches = {product.id for product in catalogue_products if requested_sku in product.identifier_aliases
            or (product.manufacturer_part_number and normalize_sku(product.manufacturer_part_number)==requested_sku)}
        if len(matches) > 1:
            return SelectionResult(status=EnquiryStatus.NEEDS_CLARIFICATION,
                missing_fields=['specific_product_code'],
                explanation='Part number matches multiple catalogue products; specify the exact supplier product code')
    candidates: list[CandidateEvaluation] = []
    pricing = pricing or TrialPricingPolicy()
    for offer in _latest_supplier_offers(supplier_observations):
        product = (products.get(offer.sku_normalized) if offer.identity_status == "legacy"
            else products_by_id.get(offer.catalogue_product_id) if offer.identity_status == "matched" else None)
        product_codes, checks = _evaluate_product(product, requirements, primary_sku_known, exact_sku_unknown)
        supplier_codes, age_seconds = _supplier_rejections(offer, evaluation_time)
        codes = list(dict.fromkeys(product_codes + supplier_codes))
        spec_status = ("unknown" if product is None else "fail" if any(row["status"] == "fail" for row in checks)
            or RejectionCode.SKU_MISMATCH in product_codes else "unknown" if any(row["status"] in {"unknown", "conflict"}
            for row in checks) or product.extraction_status not in {"LEGACY", "COMPLETE"} else "pass")
        candidates.append(
            CandidateEvaluation(
                catalogue_product_id=product.id if product else None,
                supplier_observation_id=offer.id,
                sku_normalized=offer.sku_normalized,
                supplier_id=offer.supplier_id,
                unit_cost_thb=offer.unit_cost_thb,
                stock_qty=offer.stock_qty,
                source_timestamp=offer.source_timestamp,
                age_seconds=age_seconds,
                is_eligible=not codes,
                rejection_codes=codes,
                validation_details={"quantity_required": requirements.quantity,
                    "knowledge_evidence": product.knowledge_evidence if product else {},
                    "requirement_checks": checks, "specification_status": spec_status,
                    "identity_status": "known" if product else "unmapped",
                    "supplier_product_id": offer.supplier_product_id,
                    "source_description": offer.source_description,
                    "catalogue_sku": product.sku_normalized if product else None},
            )
        )
    eligible = sorted(
        (candidate for candidate in candidates if candidate.is_eligible),
        key=lambda candidate: (
            candidate.unit_cost_thb,
            candidate.sku_normalized,
            candidate.supplier_id,
            candidate.supplier_observation_id,
        ),
    )
    for rank, candidate in enumerate(eligible, start=1):
        candidate.rank_order = rank
    by_sku: dict[str, list[CandidateEvaluation]] = {}
    for candidate in eligible:
        by_sku.setdefault(candidate.validation_details["catalogue_sku"], []).append(candidate)

    complete_plans = []
    for sku, sku_candidates in by_sku.items():
        aggregate_stock = sum(candidate.stock_qty or 0 for candidate in sku_candidates)
        for candidate in sku_candidates:
            candidate.validation_details["eligible_stock_for_sku"] = aggregate_stock
        if aggregate_stock < requirements.quantity:
            continue

        remaining = requirements.quantity
        plan = []
        for candidate in sorted(
            sku_candidates,
            key=lambda row: (
                row.unit_cost_thb,
                row.supplier_id,
                row.supplier_observation_id,
            ),
        ):
            allocated = min(candidate.stock_qty or 0, remaining)
            if allocated:
                plan.append((candidate, allocated))
                remaining -= allocated
            if remaining == 0:
                break

        total_cost = sum(
            (candidate.unit_cost_thb * allocated for candidate, allocated in plan),
            start=Decimal("0"),
        )
        weighted_cost = total_cost / Decimal(requirements.quantity)
        calculated = pricing.calculate(weighted_cost, requirements.quantity)
        details = {
            "quantity_required": requirements.quantity,
            "total_supplier_cost": str(total_cost),
            "weighted_average_cost": str(weighted_cost),
            "unit_selling_price": str(calculated.unit_selling_price),
            "line_total": str(calculated.line_total),
        }
        if requirements.budget is not None and calculated.line_total > requirements.budget:
            for candidate, allocated in plan:
                candidate.is_eligible = False
                candidate.rejection_codes.append(RejectionCode.BUDGET_EXCEEDED)
                candidate.validation_details.update(details)
                candidate.validation_details["allocated_quantity_if_selected"] = allocated
                candidate.validation_details["budget"] = str(requirements.budget)
            continue
        complete_plans.append((total_cost, sku, plan, details))
        for candidate, allocated in plan:
            candidate.validation_details["product_option"] = {
                **details, "catalogue_product_id": candidate.catalogue_product_id,
                "catalogue_sku": sku, "allocated_quantity": allocated,
            }

    if complete_plans:
        total_cost, sku, plan, details = min(
            complete_plans, key=lambda value: (value[0], value[1])
        )
        for candidate, allocated in plan:
            candidate.is_selected = True
            candidate.allocated_quantity = allocated
            candidate.validation_details.update(details)
            candidate.validation_details["allocated_quantity"] = allocated
        selected = plan[0][0]
        suppliers = ", ".join(
            f"{candidate.supplier_id} x{allocated}"
            for candidate, allocated in plan
        )
        return SelectionResult(
            status=EnquiryStatus.OFFER_SELECTED,
            candidates=candidates,
            selected=selected,
            allocations=[candidate for candidate, _ in plan],
            explanation=(
                f"Selected {sku} from suppliers {suppliers} at total cost "
                f"{total_cost} THB"
            ),
        )
    catalogue_only_sku = None
    if exact_sku_known and not candidates and len(catalogue_products) == 1:
        product = catalogue_products[0]
        codes, _ = _evaluate_product(product, requirements, primary_sku_known)
        if not codes:
            catalogue_only_sku = product.sku_normalized
    return SelectionResult(
        status=EnquiryStatus.NO_VALID_OFFER, catalogue_only_sku=catalogue_only_sku,
        candidates=candidates,
        explanation="No supplier observation satisfies all deterministic rules",
    )
