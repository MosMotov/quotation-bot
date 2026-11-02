from app.clock import TRIAL_NOW
from app.domain.matching import select_offer
from tests.unit.test_matching import product, offer, spec_requirements


def test_all_complete_products_retain_their_allocation_without_changing_default():
    products = [product(id=i, sku_normalized=f"SKU-{i}") for i in range(1, 5)]
    offers = [offer(id=1, supplier_id=1, stock_qty=2), offer(id=2, supplier_id=2, stock_qty=3),
              offer(id=3, sku_normalized="SKU-2", unit_cost_thb=200),
              offer(id=4, sku_normalized="SKU-3", stock_qty=4),
              offer(id=5, sku_normalized="SKU-4", unit_cost_thb=1000)]
    result = select_offer(spec_requirements(budget=2000), products, offers, TRIAL_NOW)
    options = [row for row in result.candidates if "product_option" in row.validation_details]
    assert {row.catalogue_product_id for row in options} == {1, 2}
    assert result.selected.catalogue_product_id == 1
    assert [(row.supplier_observation_id, row.allocated_quantity) for row in result.allocations] == [(1, 2), (2, 3)]
    for product_id in (1, 2):
        plans = [row.validation_details["product_option"] for row in options if row.catalogue_product_id == product_id]
        assert sum(plan["allocated_quantity"] for plan in plans) == 5
        assert len({plan["line_total"] for plan in plans}) == 1
    assert not any(row.is_selected for row in options if row.catalogue_product_id == 2)


def test_unknown_specs_never_become_selectable_product_options():
    result = select_offer(spec_requirements(extra_constraints={"monthly_print_volume": 3000}),
                          [product()], [offer()], TRIAL_NOW)
    assert result.candidates and not result.selected
    assert all("product_option" not in row.validation_details for row in result.candidates)
