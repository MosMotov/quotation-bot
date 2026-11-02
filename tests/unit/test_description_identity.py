from types import SimpleNamespace

import pytest

from app.services.product_identity import (description_identity_keys, description_key,
    description_suggestion_index, suggest_description_products)


def product(**changes):
    return SimpleNamespace(**({"brand": "Dell", "model": "Laser 300", "manufacturer_part_number": "P-300-TH"} | changes))


@pytest.mark.parametrize("description", ["Dell P-300-TH", "DELL  Laser 300 P/N: P-300-TH",
    "Dell Laser 300 (P-300-TH)", "Dell MPN: P-300-TH"])
def test_complete_brand_mpn_description_can_resolve(description):
    assert description_key(description) in description_identity_keys(product())


@pytest.mark.parametrize("description", ["Toner for Dell P-300-TH", "Compatible with Dell P-300-TH",
    "Dell P-300-TH refurbished", "Dell P-300-TH + toner", "Dell P-300-TH-XL", "Dell Laser 300",
    "HP P-300-TH", "P-300-TH", "Dell P-300-US", "Dell P300TH"])
def test_accessories_configurations_and_weak_model_mentions_are_not_auto_mapped(description):
    assert description_key(description) not in description_identity_keys(product())


@pytest.mark.parametrize("changes", [{"brand": None}, {"brand": " "}, {"manufacturer_part_number": None}])
def test_identity_without_brand_or_mpn_requires_review(changes):
    assert not description_identity_keys(product(**changes))


@pytest.mark.parametrize("description,expected", [
    ("เครื่องพิมพ์ Brother DCP‑T230 พร้อมติดตั้ง", {10, 11}),
    ("เครื่องพิมพ์รุ่นDCP-T230พร้อมติดตั้ง", {10, 11}),
    ("Toner compatible with DCP-T230", {10, 11}),
    ("DCP-T2300", set()), ("DCP-T230 / P-300-TH", {10, 11, 12}),
    ("Printer ＤＣＰ－Ｔ２３０", {10, 11}), (None, set()),
])
def test_description_suggestions_keep_all_variants_and_exact_tokens(description, expected):
    products = [product(id=1, model="DCP-T230", manufacturer_part_number=None),
                product(id=2, model="DCP-T230", manufacturer_part_number="T230-REGION"),
                product(id=3)]
    index = description_suggestion_index(products, {1: 10, 2: 11, 3: 12})
    assert suggest_description_products(description, index) == expected
