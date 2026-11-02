from types import SimpleNamespace

import pytest

from app.services.product_identity import identity_for


def product(**changes):
    return SimpleNamespace(**({"brand": "Maker", "model": "X100", "manufacturer_part_number": "MPN-100",
        "sku_normalized": "SHOP-100", "attributes_json": {}} | changes))


@pytest.mark.parametrize("scope", [{"demo_unit": True}, {"region": "TH"}, {"bundle_variant": "with toner"},
    {"regional_language_variant": "Thai"}, {"configuration_code": "32GB"}, {"condition": "refurbished"},
    {"storage_capacity_gb": 256}, {"cpu_model": "i7"}])
def test_same_mpn_does_not_merge_distinct_sellable_variants(scope):
    assert identity_for(product(attributes_json=scope)) != identity_for(product())


def test_normalization_preserves_aliases_but_does_not_treat_missing_scope_as_confirmed():
    first = product(attributes_json={"region": " TH  "})
    second = product(sku_normalized="OTHER-SHOP-CODE", attributes_json={"region": "th", "stock": 9})
    assert identity_for(first) == identity_for(second)
    assert identity_for(first) != identity_for(product())
    assert identity_for(product(attributes_json={"demo_unit": False})) != identity_for(product())
