import json
import subprocess
from pathlib import Path

import pytest

from app.domain.schemas import RequirementSet


def requirement():
    return RequirementSet(request_type="EXACT_SKU", exact_sku="ABC-123", quantity=2)


def offer():
    return {
        "supplier": "Thai Supplier",
        "product": "ABC-123",
        "url": "https://supplier.co.th/product/abc",
        "thai_supplier_evidence": "Bangkok office",
        "thai_supplier_url": "https://supplier.co.th/contact",
        "price_text": "25,000 THB VAT unknown",
        "stock_text": "In stock now; inventory count not published",
        "stock_status": "in_stock",
        "stock_count": None,
        "checks": [
            {
                "requirement": "exact_sku",
                "status": "matched",
                "evidence": "ABC-123 on product page",
            }
        ],
    }


def install_cli(monkeypatch, offers, *, searched=True):
    def run(args, **kwargs):
        assert 'web_search="live"' in args
        assert "customer_email" not in kwargs["input"]
        Path(args[args.index("--output-last-message") + 1]).write_text(
            json.dumps({"offers": offers}), encoding="utf-8"
        )
        event = {
            "type": "item.completed",
            "item": {"type": "web_search", "status": "completed"},
        }
        return subprocess.CompletedProcess(
            args, 0, stdout=json.dumps(event) if searched else "", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", run)


def test_search_preserves_unverified_quantity_and_source(monkeypatch):
    from app.services.supplier_search import CodexSupplierSearch

    install_cli(monkeypatch, [offer()])
    result = CodexSupplierSearch().search(requirement())
    assert result["status"] == "FOUND"
    assert result["offers"][0]["unverified"] == ["quantity"]
    assert result["offers"][0]["url"] == "https://supplier.co.th/product/abc"


def test_search_keeps_matching_product_with_lower_published_stock(monkeypatch):
    from app.services.supplier_search import CodexSupplierSearch

    row = {**offer(), "stock_count": 1, "stock_text": "In stock: 1 unit"}
    row["checks"].append({"requirement": "quantity", "status": "mismatch", "evidence": "1 of 2 units"})
    install_cli(monkeypatch, [row])
    result = CodexSupplierSearch().search(requirement())
    assert result["status"] == "FOUND"
    assert result["offers"][0]["stock_count"] == 1 and result["offers"][0]["unverified"] == ["quantity"]


@pytest.mark.parametrize(
    "change",
    [
        {"url": "http://127.0.0.1/a"},
        {"thai_supplier_evidence": ""},
        {
            "checks": [
                {
                    "requirement": "exact_sku",
                    "status": "mismatch",
                    "evidence": "different model",
                }
            ]
        },
    ],
)
def test_search_rejects_unsupported_supplier_results(monkeypatch, change):
    from app.services.supplier_search import CodexSupplierSearch

    install_cli(monkeypatch, [{**offer(), **change}])
    result = CodexSupplierSearch().search(requirement())
    assert result["status"] in {"NOT_FOUND", "FAILED"}
    assert not result["offers"]


def test_search_without_search_event_is_failure_not_not_found(monkeypatch):
    from app.services.supplier_search import CodexSupplierSearch

    install_cli(monkeypatch, [], searched=False)
    assert CodexSupplierSearch().search(requirement())["status"] == "FAILED"


def test_search_timeout_is_failure(monkeypatch):
    from app.services.supplier_search import CodexSupplierSearch

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("codex", 120)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert CodexSupplierSearch().search(requirement())["status"] == "FAILED"


def test_additional_uncertainty_is_not_silently_discarded(monkeypatch):
    from app.services.supplier_search import CodexSupplierSearch

    row = offer()
    row["checks"].append(
        {"requirement": "VAT", "status": "unverified", "evidence": "not stated"}
    )
    install_cli(monkeypatch, [row])
    result = CodexSupplierSearch().search(requirement())
    assert "VAT" in result["offers"][0]["unverified"]


def test_combined_search_keeps_offers_from_both_searchers_and_coverage_warnings():
    from app.services.supplier_search import CombinedSupplierSearch

    class Search:
        def __init__(self, result):
            self.result = result

        def search(self, requirements):
            assert requirements.exact_sku == "ABC-123"
            return self.result

    primary_offer = offer()
    primary_offer["supplier"] = "Other Thai Supplier"
    jib_offer = {**offer(), "supplier": "JIB", "url": "https://www.jib.co.th/web/product/readProduct/1"}
    advice_offer = {**offer(), "supplier": "Advice", "url": "https://www.advice.co.th/product/A0147720"}

    result = CombinedSupplierSearch(
        Search({"status": "FOUND", "offers": [primary_offer]}),
        Search(
            {
                "status": "FOUND",
                "offers": [jib_offer, advice_offer],
                "warnings": ["JIB/Advice scan is bounded"],
            }
        ),
    ).search(requirement())

    assert result["status"] == "FOUND"
    assert {row["supplier"] for row in result["offers"]} == {
        "Other Thai Supplier",
        "JIB",
        "Advice",
    }
    assert "JIB/Advice scan is bounded" in result["warnings"]


def test_combined_search_keeps_retailer_offers_when_codex_search_fails():
    from app.services.supplier_search import CombinedSupplierSearch

    class Search:
        def __init__(self, result):
            self.result = result

        def search(self, requirements):
            return self.result

    retailer_offer = {**offer(), "supplier": "JIB"}
    result = CombinedSupplierSearch(
        Search({"status": "FAILED", "offers": [], "error": "Codex unavailable"}),
        Search({"status": "FOUND", "offers": [retailer_offer]}),
    ).search(requirement())

    assert result["status"] == "FOUND"
    assert result["offers"] == [retailer_offer]
    assert result["warnings"] == ["Codex unavailable"]


@pytest.mark.parametrize("change", [
    {"stock_status":"out_of_stock", "stock_text":"รอเติมสต็อก"},
    {"stock_status":"unknown", "stock_text":"Buy now"},
    {"stock_status":"in_stock", "stock_text":"รอเติมสต็อก"},
    {"stock_status":"in_stock", "stock_text":"Pre-order; coming soon"},
    {"stock_status":"in_stock", "stock_text":"unknown"},
    {"stock_status":"in_stock", "stock_count":0},
])
def test_cli_search_rejects_non_available_or_contradictory_stock(monkeypatch, change):
    from app.services.supplier_search import CodexSupplierSearch
    install_cli(monkeypatch, [{**offer(), **change}])
    result = CodexSupplierSearch().search(requirement())
    assert result["status"] == "NOT_FOUND"
    assert result["offers"] == []


def test_final_stock_filter_rejects_old_cached_offers_without_stock_verification():
    from app.domain.web_stock import only_in_stock
    cached = offer()
    del cached["stock_status"]
    assert only_in_stock({"status":"FOUND", "offers":[cached]}) == {"status":"NOT_FOUND", "offers":[]}
