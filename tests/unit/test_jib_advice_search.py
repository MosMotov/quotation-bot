from decimal import Decimal
from types import SimpleNamespace
import pytest

from app.domain.schemas import RequirementSet
from app.services.jib_advice_search import JibAdviceSupplierSearch, finder_arguments


@pytest.mark.parametrize("category,expected_status", [("Mouse", "FOUND"), ("Keyboard", "NOT_FOUND")])
def test_accessory_mouse_uses_specific_retailer_category(category, expected_status):
    from app.services.jib_advice_product_finder import Product

    req = RequirementSet(request_type="SPECIFICATION", category="Accessory", brand="Logitech",
        quantity=1, budget=3000, extra_constraints={"accessory_type": "Mouse"})
    args = finder_arguments(req)
    assert args.category == "Mouse"
    assert args.search_term == "Mouse Logitech"
    assert req.category == "Accessory"
    product = Product("jib", "Logitech peripheral", "https://www.jib.co.th/web/product/readProduct/1",
        500, None, None, None, None, "Logitech", "in_stock", None, "In stock", "2026-10-20",
        category=category)
    result = JibAdviceSupplierSearch(runner=lambda args: {"products": [product], "errors": []}).search(req)
    assert result["status"] == expected_status


def test_accessory_without_mouse_type_keeps_its_category():
    req = RequirementSet(request_type="SPECIFICATION", category="Accessory", quantity=1,
        extra_constraints={"accessory_type": "Battery pack"})
    assert finder_arguments(req).category == "Accessory"


@pytest.mark.parametrize("wording", ["รอเติมสต็อก", "สินค้าหมด", "รอสินค้าเข้า", "Backorder", "Pre-order", "Coming soon"])
def test_restock_status_overrides_buy_button_and_positive_count(wording):
    from app.services.jib_advice_product_finder import stock_check
    status, _, _ = stock_check(f"{wording} Stock remaining: 5", "", buy_button_enabled=True)
    assert status == "out_of_stock"


def test_preorder_structured_data_is_not_current_stock():
    from app.services.jib_advice_product_finder import stock_check
    assert stock_check("Stock remaining: 5", "", buy_button_enabled=True, availability_hint="PreOrder")[0] == "out_of_stock"


@pytest.mark.parametrize("status,count,reason", [
    ("out_of_stock",None,"Awaiting restock"),
    ("unknown",None,"No reliable stock evidence"),
    ("in_stock",0,"Stock remaining: 0"),
    ("in_stock",5,"รอเติมสต็อก"),
])
def test_retailer_adapter_returns_only_currently_available_products(status,count,reason):
    from app.services.jib_advice_product_finder import Product
    product = Product("jib", "ABC-123", "https://www.jib.co.th/web/product/readProduct/1",
        25000,16,512,None,None,None,status,count,reason,"2026-10-02")
    result = JibAdviceSupplierSearch(runner=lambda args:{"products":[product],"errors":[]}).search(
        RequirementSet(request_type="EXACT_SKU",exact_sku="ABC-123",quantity=1))
    assert result["status"] == "NOT_FOUND"
    assert result["offers"] == []


def test_retailer_matching_accepts_catalogue_category_aliases_and_gpu_spacing():
    from app.services.jib_advice_product_finder import Product

    requirements = RequirementSet(
        request_type="SPECIFICATION",
        quantity=1,
        category="Laptop",
        extra_constraints={"GPU": "RTX4050"},
    )
    assert finder_arguments(requirements).search_term == "Notebook RTX4050"
    product = Product(
        "advice", "Example", "https://www.advice.co.th/product/notebook/asus/example",
        25000, 16, 512, "RTX 4050", None, None, "in_stock", None,
        "Count not published", "2026-10-01", category="Notebook",
    )
    checks = {check.requirement: check.status for check in JibAdviceSupplierSearch._checks(product, requirements)}
    assert checks["category"] == "matched"
    assert checks["gpu"] == "matched"


def test_part_number_prefix_is_not_confirmed_as_the_exact_part():
    from app.services.jib_advice_product_finder import Product

    requirements = RequirementSet(request_type="EXACT_SKU", exact_sku="ABC-123", quantity=1)
    product = Product(
        "jib", "Notebook ABC-1234", "https://www.jib.co.th/web/product/readProduct/123",
        25000, 16, 512, None, None, None, "in_stock", None,
        "Count not published", "2026-10-01",
    )
    checks = {check.requirement: check.status for check in JibAdviceSupplierSearch._checks(product, requirements)}
    assert checks["exact_sku"] == "unverified"


def test_shortlist_keeps_both_retailers_when_one_has_more_results():
    from app.services.jib_advice_product_finder import Product

    products = [
        Product(
            store, "Notebook ABC-123", url, 25000, 16, 512, None, None, None,
            "in_stock", None, "Count not published", "2026-10-01",
        )
        for store, url in (
            *[("advice", f"https://www.advice.co.th/product/notebook/asus/item-{i}") for i in range(6)],
            ("jib", "https://www.jib.co.th/web/product/readProduct/123"),
        )
    ]
    result = JibAdviceSupplierSearch(
        runner=lambda args: {"products": products, "errors": []}
    ).search(RequirementSet(request_type="EXACT_SKU", exact_sku="ABC-123", quantity=1))

    assert len(result["offers"]) == 6
    assert {offer["supplier"] for offer in result["offers"]} == {"JIB", "Advice"}


def test_finder_arguments_map_catalogue_requirements_and_total_budget():
    requirements = RequirementSet(
        request_type="SPECIFICATION",
        quantity=4,
        exact_sku=None,
        category="Notebook",
        installed_ram_gb_min=16,
        ssd_gb_min=512,
        os_edition="Windows 11 Pro",
        included_warranty_years_min=3,
        cpu_family="Core Ultra 7",
        brand="ASUS",
        budget=Decimal("180000"),
        extra_constraints={"GPU": "RTX 4050"},
    )

    args = finder_arguments(requirements)

    assert args.quantity == 4
    assert args.max_price == 45000
    assert args.min_ram == 16
    assert args.min_ssd == 512
    assert args.gpu == "RTX 4050"
    assert args.cpu == "Core Ultra 7"
    assert args.brand == "ASUS"
    assert args.category == "Notebook"
    assert args.os_edition == "Windows 11 Pro"
    assert args.min_warranty == 3
    assert args.evidence >= 1
    assert args.delay >= 1.5


def test_exact_part_number_becomes_the_web_search_term():
    requirements = RequirementSet(
        request_type="EXACT_SKU", exact_sku="MPN-AT14-001", quantity=2
    )

    args = finder_arguments(requirements)

    assert args.keyword == ""
    assert args.exact_sku == "MPN-AT14-001"
    assert args.search_term == "MPN-AT14-001"

    from app.services.jib_advice_product_finder import retailer_search_url

    assert "str_search=MPN-AT14-001" in retailer_search_url("jib", args)


def test_finder_results_require_numeric_stock_and_fresh_screenshot():
    requirements = RequirementSet(
        request_type="EXACT_SKU", exact_sku="ABC-123", quantity=2
    )
    product = SimpleNamespace(
        store="jib",
        name="Notebook ABC-123",
        url="https://www.jib.co.th/web/product/readProduct/1",
        price_thb=25000,
        ram_gb=16,
        ssd_gb=512,
        gpu=None,
        cpu="Core Ultra 7",
        brand="ASUS",
        stock_status="in_stock",
        stock_remaining=4,
        stock_reason="Remaining inventory: 4 units",
        checked_at="2026-10-01T00:00:00+00:00",
        evidence="data:image/jpeg;base64,/9j/2Q==",
    )
    finder_result = {
        "products": [product],
        "coverage": [{"store": "jib", "partial_coverage": True}],
        "errors": [],
    }

    result = JibAdviceSupplierSearch(runner=lambda args: finder_result).search(
        requirements
    )

    assert result["status"] == "FOUND"
    assert result["offers"][0]["supplier"] == "JIB"
    assert result["offers"][0]["stock_text"] == (
        "4 available; requested 2; Remaining inventory: 4 units; "
        "rechecked 2026-10-01T00:00:00+00:00"
    )
    assert "quantity" not in result["offers"][0]["unverified"]
    assert "page_recheck" not in result["offers"][0]["unverified"]
    assert "evidence" not in result["offers"][0]
    assert result["warnings"]

    product.stock_remaining = None
    product.evidence = None
    not_verified = JibAdviceSupplierSearch(
        runner=lambda args: finder_result
    ).search(requirements)
    assert not_verified["status"] == "FOUND"
    assert not_verified["offers"][0]["unverified"] == ["page_recheck", "quantity"]


def test_insufficient_count_is_reported_as_a_requirement_mismatch():
    requirements = RequirementSet(
        request_type="EXACT_SKU", exact_sku="ABC-123", quantity=3
    )
    product = SimpleNamespace(
        store="advice",
        name="Notebook ABC-123",
        url="https://www.advice.co.th/product/A0147720",
        price_thb=25000,
        ram_gb=16,
        ssd_gb=512,
        gpu=None,
        cpu="Core Ultra 7",
        brand="ASUS",
        stock_status="in_stock",
        stock_remaining=1,
        stock_reason="Remaining inventory: 1 unit",
        checked_at="2026-10-01T00:00:00+00:00",
        evidence=None,
    )

    result = JibAdviceSupplierSearch(
        runner=lambda args: {"products": [product], "errors": []}
    ).search(requirements)

    assert result["status"] == "FOUND"
    assert result["offers"][0]["mismatched"] == ["quantity"]
    assert result["offers"][0]["stock_text"].startswith(
        "1 available; requested 3"
    )


def test_advice_search_api_urls_are_mapped_to_detail_pages():
    from app.services import jib_advice_product_finder as finder

    args = finder_arguments(
        RequirementSet(request_type="SPECIFICATION", category="Notebook", brand="ASUS")
    )
    url = finder.retailer_search_url("advice", args)
    links = finder.advice_api_product_links(
        {
            "data": {
                "type": "SEARCH",
                "product": {
                    "product": [
                        {
                            "code": "A0147720",
                            "product": "ASUS Vivobook 16",
                            "brand": "ASUS",
                            "product_url": "notebook/notebook-asus/vivobook-16",
                            "spec": "15.6 inch / 16GB DDR5 / 512GB SSD / RTX 4050 / Windows 11 Pro",
                            "price_sale_true": 31990,
                            "search_data": {
                                "code": "A0147720",
                                "name": "ASUS Vivobook 16",
                            },
                        }
                    ]
                },
            }
        }
    )
    api_row = finder.advice_api_product_rows(
        {
            "data": {
                "product": [
                    {
                        "code": "A0147720",
                        "product": "ASUS Vivobook 16",
                        "brand": "ASUS",
                        "product_url": "notebook/notebook-asus/vivobook-16",
                        "spec": "15.6 inch / 16GB DDR5 / 512GB SSD / RTX 4050 / Windows 11 Pro",
                        "price_sale_true": 31990,
                    }
                ]
            }
        }
    )[0][1]
    detail = finder.parse_detail(
        "advice",
        links[0][0],
        links[0][1],
        "<h1>ASUS Vivobook 16</h1>",
        "ASUS Vivobook 16",
        False,
    )
    finder.enrich_advice_product(detail, api_row)

    assert url.startswith("https://www.advice.co.th/product/search?keyword=")
    assert links == [
        (
            "https://www.advice.co.th/product/notebook/notebook-asus/vivobook-16",
            "ASUS Vivobook 16",
        )
    ]
    assert detail.price_thb == 31990
    assert detail.ram_gb == 16
    assert detail.ssd_gb == 512
    assert detail.gpu == "RTX 4050"
    assert detail.os_edition == "Windows 11 Pro"
    assert finder.advice_api_row_matches(api_row, args)
    assert not finder.advice_api_row_matches(
        {
            "product": "Battery N/B ASUS A42",
            "brand": "ASUS",
            "product_url": "battery/battery-asus/a42",
            "cate_1": "ACCESSORIES NOTEBOOK",
            "group_name": "ACCESSORIES NOTEBOOK",
        },
        args,
    )


def test_detail_page_parses_os_warranty_screen_and_category():
    from app.services.jib_advice_product_finder import parse_detail

    product = parse_detail(
        "advice",
        "https://www.advice.co.th/product/notebook/asus/vivobook",
        "ASUS Vivobook",
        "<h1>ASUS Vivobook</h1>",
        "ASUS Vivobook 15.6 inch Windows 11 Pro 3 years warranty",
        False,
    )

    assert product.os_edition == "Windows 11 Pro"
    assert product.warranty_years == 3
    assert product.screen_size_inches == 15.6
    assert product.category == "Notebook"
    accessory = parse_detail(
        "jib",
        "https://www.jib.co.th/web/product/readProduct/1",
        "ASUS Notebook Sleeve 16-inch",
        "<h1>ASUS Notebook Sleeve 16-inch</h1>",
        "ASUS Notebook Sleeve 16-inch",
        False,
    )
    assert accessory.category == "Accessories"


def test_generic_windows_version_does_not_claim_an_unknown_edition():
    from app.services.jib_advice_product_finder import os_edition_status

    assert os_edition_status("Windows 11 Pro", "Windows 11") == "unverified"
    assert os_edition_status("Windows 11 Pro", "Windows 11 Home") == "mismatch"
    assert os_edition_status("Windows 11", "Windows 11 Pro") == "matched"


def test_telegram_web_result_states_known_mismatch_before_unknown_fields():
    from app.services.enquiry_report import offer_certainty

    assert offer_certainty(
        {"mismatched": ["quantity"], "unverified": ["page_recheck"]}
    ) == "ไม่ผ่านเงื่อนไข: จำนวน"
    assert offer_certainty(
        {"mismatched": [], "unverified": ["quantity", "page_recheck"]}
    ) == "ยังยืนยันไม่ได้: จำนวน, page recheck"
