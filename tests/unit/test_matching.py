from datetime import timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.clock import TRIAL_NOW
from app.domain.enums import EnquiryStatus, RejectionCode, RequestType
from app.domain.matching import select_offer
from app.domain.schemas import (
    CatalogueOffer,
    PriceCalculation,
    RequirementSet,
    SupplierOffer,
)


def product(**changes) -> CatalogueOffer:
    values = {
        "id": 1,
        "sku_normalized": "SKU-1",
        "brand": "Trial",
        "category": "Notebook",
        "cpu_family": "Core 7",
        "installed_ram_gb": 32,
        "max_ram_gb": 64,
        "ssd_gb": 512,
        "os_edition": "Windows 11 Pro",
        "included_warranty_years": 3,
        "screen_size_inches": None,
        "lifecycle": "Active",
    }
    return CatalogueOffer(**(values | changes))


def offer(**changes) -> SupplierOffer:
    values = {
        "id": 10,
        "supplier_id": 2,
        "sku_normalized": "SKU-1",
        "unit_cost_thb": Decimal("100.00"),
        "stock_qty": 10,
        "currency_normalized": "THB",
        "source_timestamp": TRIAL_NOW,
        "is_valid": True,
        "validation_codes": [],
        "has_open_conflict": False,
    }
    return SupplierOffer(**(values | changes))


def exact_requirements(**changes) -> RequirementSet:
    values = {
        "request_type": RequestType.EXACT_SKU,
        "quantity": 5,
        "exact_sku": " sku-1 ",
    }
    return RequirementSet(**(values | changes))


def spec_requirements(**changes) -> RequirementSet:
    values = {
        "request_type": RequestType.SPECIFICATION,
        "quantity": 5,
        "category": "Notebook",
        "installed_ram_gb_min": 32,
        "ssd_gb_min": 512,
        "os_edition": "Windows 11 Pro",
        "included_warranty_years_min": 3,
    }
    return RequirementSet(**(values | changes))


def rejection_codes(result) -> set[RejectionCode]:
    return {
        code for candidate in result.candidates for code in candidate.rejection_codes
    }


@pytest.mark.parametrize(("title", "attributes", "status"), [
    ("Dell UltraSharp 34 Curved Thunderbolt Hub Monitor", {}, "pass"),
    ("Dell Flat Screen Monitor", {}, "fail"),
    ("Dell monitor with curved stand", {}, "unknown"),
    ("Dell UltraSharp 34 Curved Monitor", {"display_features": "flat"}, "fail"),
])
def test_monitor_shape_matches_explicit_catalogue_description(title, attributes, status):
    req = RequirementSet(request_type=RequestType.SPECIFICATION, quantity=1, category="Monitor",
        brand="Dell", extra_constraints={"display_features": "curved"})
    result = select_offer(req, [product(brand="Dell", category="Monitor", product_name=title, attributes=attributes)],
        [offer()], TRIAL_NOW)
    checks = result.candidates[0].validation_details["requirement_checks"]
    shape = next(check for check in checks if check["requirement"] == "display_features")
    assert shape["status"] == status
    assert bool(result.selected) == (status == "pass")


def test_exact_sku_never_substitutes() -> None:
    result = select_offer(
        exact_requirements(exact_sku="SKU-OTHER"),
        [product(), product(id=2, sku_normalized="SKU-OTHER")],
        [offer()],
        TRIAL_NOW,
    )

    assert result.status == EnquiryStatus.NO_VALID_OFFER
    assert result.selected is None
    assert RejectionCode.SKU_MISMATCH in rejection_codes(result)


def test_unknown_exact_sku_is_reported() -> None:
    result = select_offer(
        exact_requirements(exact_sku="DOES-NOT-EXIST"),
        [product()],
        [offer()],
        TRIAL_NOW,
    )

    assert result.status == EnquiryStatus.NO_VALID_OFFER
    assert RejectionCode.UNKNOWN_SKU in rejection_codes(result)


@pytest.mark.parametrize("layout,expected", [("Thai", "SKU-1"), ("US", None), (None, None)])
def test_exact_specs_without_current_supplier_offer_only_identify_the_catalogue_model(layout, expected):
    req = exact_requirements(extra_constraints={"keyboard_language": "Thai", "battery_capacity_wh_min": "48 Wh"})
    row = product(attributes={"keyboard_layout": layout, "battery_capacity_wh": 48}, attribute_units={"battery_capacity_wh": "Wh"})
    result = select_offer(req, [row], [], TRIAL_NOW)
    assert result.status == EnquiryStatus.NO_VALID_OFFER and result.selected is None
    assert result.catalogue_only_sku == expected


def test_exact_lookup_alias_selects_original_supplier_code():
    result = select_offer(exact_requirements(exact_sku='PART'),
        [product(sku_normalized='PART.', identifier_aliases=['PART'])],
        [offer(sku_normalized='PART.')], TRIAL_NOW)
    assert result.selected is not None
    assert RejectionCode.UNKNOWN_SKU not in rejection_codes(result)


def test_unverified_source_spec_cannot_be_selected_automatically():
    result = select_offer(exact_requirements(), [product(extraction_status='NEEDS_REVIEW')], [offer()], TRIAL_NOW)
    assert result.selected is None
    assert RejectionCode.CATALOGUE_DATA_UNVERIFIED in rejection_codes(result)


def test_primary_sku_wins_over_another_product_alias():
    result = select_offer(exact_requirements(exact_sku='PART'),
        [product(sku_normalized='PART'),product(id=2,sku_normalized='PART.',identifier_aliases=['PART'])],
        [offer(sku_normalized='PART',unit_cost_thb=Decimal('200')),offer(id=11,sku_normalized='PART.',unit_cost_thb=Decimal('100'))],TRIAL_NOW)
    assert result.selected.sku_normalized == 'PART'


def test_shared_nonprimary_part_number_needs_clarification():
    result = select_offer(exact_requirements(exact_sku='SHARED'),
        [product(identifier_aliases=['SHARED']),product(id=2,sku_normalized='OTHER',identifier_aliases=['SHARED'])],
        [offer()],TRIAL_NOW)
    assert result.status == EnquiryStatus.NEEDS_CLARIFICATION
    assert result.selected is None


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"installed_ram_gb": 16, "max_ram_gb": 64}, RejectionCode.RAM_TOO_LOW),
        ({"included_warranty_years": None}, RejectionCode.WARRANTY_UNVERIFIED),
        ({"included_warranty_years": 1}, RejectionCode.WARRANTY_TOO_SHORT),
        ({"os_edition": "Windows 11 Home"}, RejectionCode.OS_MISMATCH),
        ({"lifecycle": "End of Sale"}, RejectionCode.INACTIVE_PRODUCT),
    ],
)
def test_catalogue_hard_constraints(changes, code) -> None:
    result = select_offer(
        spec_requirements(), [product(**changes)], [offer()], TRIAL_NOW
    )

    assert result.selected is None
    assert code in rejection_codes(result)


def test_cpu_unspecified_is_unconstrained_but_specified_is_exact() -> None:
    unconstrained = select_offer(
        spec_requirements(cpu_family=None),
        [product(cpu_family="Ryzen 7")],
        [offer()],
        TRIAL_NOW,
    )
    constrained = select_offer(
        spec_requirements(cpu_family="Core 7"),
        [product(cpu_family="Ryzen 7")],
        [offer()],
        TRIAL_NOW,
    )

    assert unconstrained.selected is not None
    assert constrained.selected is None
    assert RejectionCode.CPU_MISMATCH in rejection_codes(constrained)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"unit_cost_thb": None}, RejectionCode.INVALID_PRICE),
        ({"unit_cost_thb": Decimal(0)}, RejectionCode.INVALID_PRICE),
        ({"currency_normalized": "USD"}, RejectionCode.NON_THAI_CURRENCY),
        ({"stock_qty": None}, RejectionCode.UNKNOWN_STOCK),
        (
            {"source_timestamp": TRIAL_NOW + timedelta(seconds=1)},
            RejectionCode.FUTURE_TIMESTAMP,
        ),
        ({"has_open_conflict": True}, RejectionCode.SUPPLIER_DATA_CONFLICT),
    ],
)
def test_supplier_offer_rejections(changes, code) -> None:
    result = select_offer(
        exact_requirements(), [product()], [offer(**changes)], TRIAL_NOW
    )

    assert result.selected is None
    assert code in rejection_codes(result)


def test_exactly_48_hours_is_fresh() -> None:
    result = select_offer(
        exact_requirements(),
        [product()],
        [offer(source_timestamp=TRIAL_NOW - timedelta(hours=48))],
        TRIAL_NOW,
    )

    assert result.selected is not None
    assert result.candidates[0].age_seconds == 48 * 60 * 60


def test_invalid_timestamp_remains_rejected_without_a_source_timestamp() -> None:
    result = select_offer(
        exact_requirements(),
        [product()],
        [
            offer(
                source_timestamp=None,
                is_valid=False,
                validation_codes=["INVALID_TIMESTAMP"],
            )
        ],
        TRIAL_NOW,
    )

    assert result.selected is None
    assert RejectionCode.INVALID_TIMESTAMP in rejection_codes(result)


def test_lowest_cost_then_sku_then_supplier_id_determines_order() -> None:
    products = [
        product(id=1, sku_normalized="SKU-B"),
        product(id=2, sku_normalized="SKU-A"),
    ]
    offers = [
        offer(id=1, supplier_id=3, sku_normalized="SKU-B"),
        offer(id=2, supplier_id=2, sku_normalized="SKU-A"),
        offer(id=3, supplier_id=1, sku_normalized="SKU-A"),
    ]

    result = select_offer(spec_requirements(), products, offers, TRIAL_NOW)

    assert result.selected is not None
    assert (result.selected.sku_normalized, result.selected.supplier_id) == ("SKU-A", 1)
    assert [
        candidate.rank_order for candidate in result.candidates if candidate.is_eligible
    ] == [3, 2, 1]


def test_missing_spec_fields_need_clarification_without_comparison() -> None:
    result = select_offer(
        RequirementSet(request_type=RequestType.SPECIFICATION, quantity=20),
        [product()],
        [offer()],
        TRIAL_NOW,
    )

    assert result.status == EnquiryStatus.NEEDS_CLARIFICATION
    assert result.selected is None
    assert "category" in result.missing_fields


@pytest.mark.parametrize(
    "changes",
    [
        {"budget": Decimal(0)},
        {"budget": Decimal(-1)},
        {"screen_size_inches": Decimal(0)},
        {"installed_ram_gb_min": -1},
        {"ssd_gb_min": -1},
        {"included_warranty_years_min": -1},
    ],
)
def test_requirement_numeric_constraints_must_be_positive_or_nonnegative(
    changes,
) -> None:
    with pytest.raises(ValidationError):
        spec_requirements(**changes)


def test_old_and_missing_source_timestamps_do_not_disqualify_an_offer() -> None:
    result = select_offer(
        exact_requirements(),
        [product()],
        [offer(source_timestamp=TRIAL_NOW - timedelta(days=365))],
        TRIAL_NOW,
    )

    assert result.selected is not None
    assert result.selected.age_seconds == 365 * 24 * 60 * 60

    missing_timestamp = select_offer(
        exact_requirements(), [product()], [offer(source_timestamp=None)], TRIAL_NOW
    )
    assert missing_timestamp.selected is not None
    assert missing_timestamp.selected.age_seconds is None


def test_same_sku_stock_is_allocated_cheapest_first_across_suppliers() -> None:
    result = select_offer(
        exact_requirements(quantity=5),
        [product()],
        [
            offer(id=8, supplier_id=2, unit_cost_thb=Decimal("100"), stock_qty=5),
            offer(id=3, supplier_id=1, unit_cost_thb=Decimal("100"), stock_qty=3),
            offer(id=4, supplier_id=3, unit_cost_thb=Decimal("110"), stock_qty=5),
        ],
        TRIAL_NOW,
    )

    assert result.selected is not None
    assert result.selected.supplier_observation_id == 3
    assert [
        (candidate.supplier_id, candidate.supplier_observation_id, candidate.allocated_quantity)
        for candidate in result.allocations
    ] == [(1, 3, 3), (2, 8, 2)]
    assert [candidate.is_selected for candidate in result.candidates] == [True, True, False]


def test_partial_known_stock_is_eligible_but_insufficient_aggregate_has_no_plan() -> None:
    result = select_offer(
        exact_requirements(quantity=6),
        [product()],
        [
            offer(id=1, supplier_id=1, stock_qty=3),
            offer(id=2, supplier_id=2, stock_qty=2),
        ],
        TRIAL_NOW,
    )

    assert result.status == EnquiryStatus.NO_VALID_OFFER
    assert result.allocations == []
    assert all(candidate.is_eligible for candidate in result.candidates)
    assert all(candidate.allocated_quantity is None for candidate in result.candidates)


def test_unknown_stock_and_different_skus_never_complete_an_allocation() -> None:
    unknown_stock = select_offer(
        exact_requirements(quantity=5),
        [product()],
        [
            offer(id=1, supplier_id=1, stock_qty=None),
            offer(id=2, supplier_id=2, stock_qty=3),
        ],
        TRIAL_NOW,
    )
    different_skus = select_offer(
        exact_requirements(quantity=5),
        [product(), product(id=2, sku_normalized="SKU-2")],
        [
            offer(id=1, supplier_id=1, stock_qty=3),
            offer(id=2, supplier_id=2, sku_normalized="SKU-2", stock_qty=3),
        ],
        TRIAL_NOW,
    )

    assert unknown_stock.selected is None
    assert RejectionCode.UNKNOWN_STOCK in rejection_codes(unknown_stock)
    assert different_skus.selected is None
    assert different_skus.allocations == []


def test_blended_cost_drives_customer_price_and_budget() -> None:
    offers = [
        offer(id=1, supplier_id=1, unit_cost_thb=Decimal("100"), stock_qty=2),
        offer(id=2, supplier_id=2, unit_cost_thb=Decimal("200"), stock_qty=3),
    ]
    within_budget = select_offer(
        exact_requirements(quantity=5, budget=Decimal("880")),
        [product()],
        offers,
        TRIAL_NOW,
    )
    over_budget = select_offer(
        exact_requirements(quantity=5, budget=Decimal("879.99")),
        [product()],
        offers,
        TRIAL_NOW,
    )

    assert within_budget.selected is not None
    assert len(within_budget.allocations) == 2
    assert within_budget.selected.validation_details["total_supplier_cost"] == "800"
    assert within_budget.selected.validation_details["weighted_average_cost"] == "160"
    assert within_budget.selected.validation_details["line_total"] == "880.00"
    assert over_budget.selected is None
    assert RejectionCode.BUDGET_EXCEEDED in rejection_codes(over_budget)


def test_complete_plans_rank_by_total_procurement_cost_then_sku() -> None:
    products = [product(id=1, sku_normalized="SKU-B"), product(id=2, sku_normalized="SKU-A")]
    cheaper_b = select_offer(
        spec_requirements(),
        products,
        [
            offer(id=1, sku_normalized="SKU-A", unit_cost_thb=Decimal("100")),
            offer(id=2, sku_normalized="SKU-B", unit_cost_thb=Decimal("90")),
        ],
        TRIAL_NOW,
    )
    sku_tie = select_offer(
        spec_requirements(),
        products,
        [
            offer(id=1, sku_normalized="SKU-A", unit_cost_thb=Decimal("100")),
            offer(id=2, sku_normalized="SKU-B", unit_cost_thb=Decimal("100")),
        ],
        TRIAL_NOW,
    )

    assert cheaper_b.selected.sku_normalized == "SKU-B"
    assert sku_tie.selected.sku_normalized == "SKU-A"


def test_newest_supplier_observation_supersedes_older_price() -> None:
    result = select_offer(
        spec_requirements(),
        [product()],
        [
            offer(
                id=1,
                supplier_id=1,
                unit_cost_thb=Decimal("100.00"),
                source_timestamp=TRIAL_NOW - timedelta(hours=1),
            ),
            offer(
                id=2,
                supplier_id=1,
                unit_cost_thb=Decimal("120.00"),
                source_timestamp=TRIAL_NOW,
            ),
        ],
        TRIAL_NOW,
    )

    assert result.selected is not None
    assert result.selected.supplier_observation_id == 2
    assert [candidate.supplier_observation_id for candidate in result.candidates] == [2]


def test_budget_is_enforced_against_customer_line_total() -> None:
    result = select_offer(
        spec_requirements(quantity=5, budget=Decimal("549.99")),
        [product()],
        [offer(unit_cost_thb=Decimal("100.00"))],
        TRIAL_NOW,
    )

    assert result.selected is None
    assert RejectionCode.BUDGET_EXCEEDED in rejection_codes(result)
    assert result.candidates[0].validation_details["line_total"] == "550.00"


def test_budget_uses_the_injected_customer_pricing_policy() -> None:
    class DoublePricePolicy:
        def calculate(self, cost: Decimal, quantity: int) -> PriceCalculation:
            unit_price = cost * Decimal(2)
            return PriceCalculation(
                unit_selling_price=unit_price,
                line_total=unit_price * quantity,
            )

    result = select_offer(
        spec_requirements(quantity=5, budget=Decimal("999.99")),
        [product()],
        [offer(unit_cost_thb=Decimal("100.00"))],
        TRIAL_NOW,
        pricing=DoublePricePolicy(),
    )

    assert result.selected is None
    assert RejectionCode.BUDGET_EXCEEDED in rejection_codes(result)
    assert result.candidates[0].validation_details["line_total"] == "1000.00"


def test_catalogue_text_constraints_are_case_and_whitespace_insensitive() -> None:
    result = select_offer(
        spec_requirements(
            category=" notebook ",
            cpu_family="core 7",
            os_edition=" windows 11 pro ",
            brand=" trial ",
        ),
        [product(lifecycle=" active ")],
        [offer()],
        TRIAL_NOW,
    )

    assert result.selected is not None


@pytest.mark.parametrize("requirements,changes,code", [
    ({"installed_ram_gb_min": 64}, {}, RejectionCode.RAM_TOO_LOW),
    ({"ssd_gb_min": 1024}, {}, RejectionCode.SSD_TOO_LOW),
    ({"cpu_family": "Core Ultra 7"}, {}, RejectionCode.CPU_MISMATCH),
    ({"brand": "Dell"}, {}, RejectionCode.BRAND_MISMATCH),
    ({"screen_size_inches": 16}, {"screen_size_inches": 14}, RejectionCode.SCREEN_MISMATCH),
    ({"extra_constraints": {"keyboard_layout": "US QWERTY"}}, {"attributes": {"keyboard_layout": "Thai QWERTY"}}, RejectionCode.EXTRA_CONSTRAINT_FAILED),
])
def test_exact_sku_still_enforces_customer_configuration(requirements, changes, code):
    result = select_offer(exact_requirements(**requirements), [product(**changes)], [offer()], TRIAL_NOW)
    assert result.status == EnquiryStatus.NO_VALID_OFFER
    assert code in rejection_codes(result)


def test_exact_sku_matching_specifications_remains_selectable():
    result = select_offer(exact_requirements(installed_ram_gb_min=32, ssd_gb_min=512,
        cpu_family="Core 7", brand="Trial"), [product()], [offer()], TRIAL_NOW)
    assert result.status == EnquiryStatus.OFFER_SELECTED


@pytest.mark.parametrize("field,requirement", [("installed_ram_gb", {"installed_ram_gb_min": 16}),
    ("ssd_gb", {"ssd_gb_min": 512}), ("cpu_family", {"cpu_family": "Core 7"}),
    ("screen_size_inches", {"screen_size_inches": 14}), ("brand", {"brand": "Trial"})])
def test_missing_core_evidence_is_unknown_not_a_specification_failure(field, requirement):
    result = select_offer(exact_requirements(**requirement), [product(**{field: None})], [offer()], TRIAL_NOW)
    assert rejection_codes(result) == {RejectionCode.EXTRA_CONSTRAINT_UNVERIFIED}
    assert result.candidates[0].validation_details["requirement_checks"][0]["status"] == "unknown"
