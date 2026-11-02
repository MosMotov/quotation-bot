from decimal import Decimal

from app.domain.quotations import (
    QuoteContent,
    QuoteLineContent,
    QuoteSupplierAllocation,
    content_hash,
)


def test_content_hash_is_stable_and_material_fields_change_it() -> None:
    line = QuoteLineContent(
        sku="SKU-1", supplier_id=1, quantity=2, unit_selling_price=Decimal("10.00")
    )
    original = content_hash(QuoteContent(lines=[line]))

    assert original == content_hash(QuoteContent(lines=[line]))
    assert original != content_hash(
        QuoteContent(lines=[line.model_copy(update={"supplier_id": 2})])
    )
    assert original != content_hash(
        QuoteContent(lines=[line.model_copy(update={"sku": "SKU-2"})])
    )
    assert original != content_hash(
        QuoteContent(lines=[line.model_copy(update={"quantity": 3})])
    )
    assert original != content_hash(
        QuoteContent(
            lines=[line.model_copy(update={"unit_selling_price": Decimal("10.01")})]
        )
    )


def test_content_hash_changes_when_supplier_allocation_changes() -> None:
    line = QuoteLineContent(
        sku="SKU-1",
        supplier_id=None,
        quantity=5,
        unit_selling_price=Decimal("176.00"),
        allocations=[
            QuoteSupplierAllocation(
                supplier_observation_id=11,
                supplier_id=1,
                quantity=2,
                unit_cost_thb=Decimal("100.00"),
            ),
            QuoteSupplierAllocation(
                supplier_observation_id=22,
                supplier_id=2,
                quantity=3,
                unit_cost_thb=Decimal("200.00"),
            ),
        ],
    )
    original = content_hash(QuoteContent(lines=[line]))
    changed = line.model_copy(
        update={"allocations": [line.allocations[0].model_copy(update={"quantity": 1}), line.allocations[1].model_copy(update={"quantity": 4})]}
    )

    assert original != content_hash(QuoteContent(lines=[changed]))
