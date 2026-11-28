from types import SimpleNamespace

import pytest

from app.domain.schemas import RequirementSet
from app.services.google_product_search import search_query, specification_query
from app.services.google_supplier_search import GoogleSupplierSearch
from app.services.model_sourcing import verified_candidates, merge_model_evidence
from tests.unit.test_google_supplier_search import config


def fixture():
    req = RequirementSet(request_type="SPECIFICATION", category="Printer", quantity=2,
        extra_constraints={"monthly_print_volume": "3000 pages/month"})
    quote = "HP LaserJet 4003dw recommended monthly volume 750 to 4000 pages"
    page = {"id": "1", "title": "HP", "url": "https://hp.com/spec", "text": quote,
        "structured_data": [], "status": "captured"}
    candidate = {"page_id": "1", "brand": "HP", "model": "LaserJet 4003dw", "identity_evidence": quote,
        "checks": [{"requirement": key, "status": "matched", "evidence": quote}
            for key in ("product_identity", "category", "extra_constraints.monthly_print_volume")]}
    return req, page, candidate


def test_spec_query_preserves_constraints_and_omits_quantity_and_budget():
    req, _, _ = fixture()
    req.screen_size_inches = 27
    req.budget = 10000
    query = specification_query(req)
    assert "3000 pages/month" in query and "27 inch" in query
    assert "10000" not in query and "quantity" not in query


def test_printer_purchase_query_uses_thai_terms_without_changing_datasheet_query():
    req, _, _ = fixture()
    req.brand = "Brother"
    assert search_query(req) == "เครื่องพิมพ์ Brother ปริมาณพิมพ์แนะนำ 3000 แผ่น/เดือน ราคา ร้านไทย"
    assert specification_query(req) == "Printer Brother recommended monthly print volume 3000 pages/month"


@pytest.mark.parametrize(("capacity", "term"), [
    ("1024 GB", "1TB"), (2048, "2TB"), ("500 GB", "500GB"), ("2 TB", "2TB"),
    (">= 1024 GB", ">= 1024 GB"),
])
def test_external_drive_query_uses_retail_terms_without_changing_capacity(capacity, term):
    req = RequirementSet(request_type="SPECIFICATION", category="Storage", quantity=6,
        extra_constraints={"storage_capacity_gb": capacity, "storage_type": "HDD", "form_factor": "External"})
    assert specification_query(req) == f"External HDD {term}"
    assert search_query(req) == f"External HDD {term} ราคา ร้านไทย"
    assert req.extra_constraints["storage_capacity_gb"] == capacity and req.quantity == 6


def test_models_require_source_identity_and_each_spec_stays_separate():
    req, page, candidate = fixture()
    assert verified_candidates(req, [page], [candidate])[0]["status"] == "VERIFIED"
    assert not verified_candidates(req, [page], [{**candidate, "model": "LaserJet 4003dn"}])
    assert not verified_candidates(req, [page], [{**candidate, "model": "LaserJet 4003"}])
    candidate["checks"][-1]["evidence"] = "made up evidence"
    assert verified_candidates(req, [page], [candidate])[0]["status"] == "INCOMPLETE"
    candidate["checks"][-1].update(status="mismatch", evidence=page["text"])
    assert not verified_candidates(req, [page], [candidate])


def test_curved_models_without_shape_evidence_do_not_get_named_searches():
    req = RequirementSet(request_type="SPECIFICATION", category="Monitor", brand="Dell", quantity=1,
        extra_constraints={"display_features": "curved"})
    model = "P2424HT"
    quote = f"Dell {model} monitor with Full HD touchscreen"
    page = {"id": "1", "status": "captured", "url": "https://example.com/spec", "text": quote}
    candidate = {"page_id": "1", "brand": "Dell", "model": model, "identity_evidence": quote,
        "checks": [{"requirement": key, "status": "matched", "evidence": quote}
                   for key in ("product_identity", "category", "brand", "extra_constraints.display_features")]}
    assert verified_candidates(req, [page], [candidate]) == []


def test_curved_model_without_a_store_retries_by_display_shape(tmp_path, monkeypatch):
    req = RequirementSet(request_type="SPECIFICATION", category="Monitor", brand="Dell", quantity=1,
        extra_constraints={"display_features": "curved"})
    search = GoogleSupplierSearch(config=config(), artifact_dir=tmp_path)
    monkeypatch.setattr(search, "_find_models", lambda *_: [{"brand": "Dell", "model": "U4919DW", "status": "VERIFIED"}])
    tried = []
    def run(original, *, query=None):
        tried.append(query)
        if query is not None:
            return {"status": "NOT_FOUND", "offers": []}
        assert original == req
        return {"status": "FOUND", "offers": [{"product": "Dell U4025QW"}], "query": "จอโค้ง Dell ราคา ร้านไทย"}
    monkeypatch.setattr(search, "_search_once", run)
    result = search.search(req, knowledge_pages=[{}])
    assert tried == ["Dell U4919DW ราคา ร้านไทย", None]
    assert result["status"] == "FOUND" and result["offers"][0]["product"] == "Dell U4025QW"


def test_models_are_rechecked_in_supplier_before_named_price_search(tmp_path):
    req, page, candidate = fixture()
    calls = []
    search = GoogleSupplierSearch(config=config(), artifact_dir=tmp_path,
        analyser=SimpleNamespace(discover_models=lambda req, pages: [candidate]),
        capture=lambda req: {"pages": [page], "results": [page]})
    def lookup(candidates):
        calls.append("supplier")
        return [{"sku": "supplier-4003dw"}]
    def price(original, *, query=None):
        calls.append(query)
        assert original.quantity == 2 and original.extra_constraints["monthly_print_volume"] == "3000 pages/month"
        assert original.extra_constraints["model"] == "LaserJet 4003dw"
        return {"status": "NOT_FOUND", "offers": [], "warnings": []}
    search._search_once = price
    result = search.search(req, supplier_lookup=lookup)
    assert calls == ["supplier", "HP LaserJet 4003dw ราคา ร้านไทย"]
    assert result["supplier_model_matches"][0]["sku"] == "supplier-4003dw"
    assert result["model_candidates"][0]["status"] == "VERIFIED"


def test_knowledge_is_used_first_and_no_candidate_falls_back_without_relaxation(tmp_path):
    req, page, candidate = fixture()
    def forbidden(req):
        raise AssertionError("Should use cached knowledge")
    search = GoogleSupplierSearch(config=config(), artifact_dir=tmp_path, capture=forbidden,
        analyser=SimpleNamespace(discover_models=lambda req, pages: [candidate]))
    search._search_once = lambda req, **kw: {"status": "NOT_FOUND", "offers": []}
    assert search.search(req, knowledge_pages=[page])["model_candidates"]
    search.capture = lambda req: {"pages": [], "results": []}
    seen = []
    def fallback(original, **kw):
        seen.append(original)
        return {"status": "NOT_FOUND", "offers": []}
    search._search_once = fallback
    assert not search.search(req)["model_candidates"]
    assert seen == [req]


def test_retailer_model_suffix_must_match_and_knowledge_cannot_override_contradiction():
    candidate = {"model": "M185"}
    offer = {"checks": [{"requirement": "brand", "status": "matched"},
        {"requirement": "extra_constraints.model", "status": "unverified"}]}
    assert merge_model_evidence(offer, candidate) is None
    offer["checks"][1]["status"] = "matched"
    assert merge_model_evidence(offer, candidate)["model_knowledge"] == candidate


def test_specification_search_reuses_retail_listing_and_looks_up_three_verified_models(tmp_path, monkeypatch):
    from app.services.google_supplier_search import required_checks
    from app.services.retailer_keyword_search import RetailerKeywordSearch
    from tests.unit.test_google_supplier_search import analysis, captured_page

    req = RequirementSet(request_type="SPECIFICATION", category="Storage", quantity=6,
        extra_constraints={"storage_type": "HDD", "form_factor": "External", "storage_capacity_gb": "1024 GB"})
    model_names = [f"WD Elements Portable (WDBUZG0010BBK{i})" for i in range(4)]
    rejected = "WD Elements Portable (WDBUZG0020BBK)"
    listing = captured_page(url="https://www.advice.co.th/category/hdd", title="External HDD",
        text="\n".join([rejected + " External HDD 2TB", *(name + " External HDD 1TB" for name in model_names)]))
    queries = []
    def capture(self, original, query=None):
        queries.append(query)
        if query and query.endswith("datasheet"):
            return {"pages": [], "results": []}
        if query is None:
            assert original == req
            page = listing
        else:
            code = original.extra_constraints["model"]
            assert query == f"WD {code} ราคา ร้านไทย"
            assert original.quantity == 6 and original.extra_constraints["storage_capacity_gb"] == "1024 GB"
            page = captured_page(url=f"https://www.advice.co.th/product/{code}", title=code,
                text=f"WD {code} External HDD 1TB Price 1990 THB In stock")
        return {"pages": [page], "results": [page], "query": query or "External HDD 1TB ราคา ร้านไทย"}

    def check_rows(requirement, evidence):
        return [{"requirement": key, "status": "matched", "evidence": evidence} for key in required_checks(requirement)
                if key not in {"quantity", "stock_status", "budget"}]

    def discover_models(original, pages):
        assert pages == [listing]
        rows = []
        for model in [rejected, *model_names]:
            evidence = next(line for line in listing["text"].splitlines() if line.startswith(model))
            checks = check_rows(original, evidence)
            if model == rejected:
                next(check for check in checks if check["requirement"] == "extra_constraints.storage_capacity_gb")["status"] = "mismatch"
            rows.append({"page_id": "1", "brand": "WD", "model": model,
                         "identity_evidence": evidence, "checks": checks})
        return rows

    def analyse(original, pages):
        page = pages[0]
        return {"1": analysis(is_product=page != listing, product=page["title"],
            checks=check_rows(original, page["text"]), price_amount="1990", price_evidence="Price 1990 THB",
            stock_evidence="In stock", stock_count=None)}

    monkeypatch.setattr(RetailerKeywordSearch, "_discover_and_capture", capture)
    search = RetailerKeywordSearch(config=config(), artifact_dir=tmp_path, use_cache=False,
        analyser=SimpleNamespace(analyse=analyse, discover_models=discover_models, model="test", reasoning_effort="medium"))
    result = search.search(req)

    assert [offer["product"] for offer in result["offers"]] == [f"WDBUZG0010BBK{i}" for i in range(3)]
    assert [offer["unverified"] for offer in result["offers"]] == [["quantity"]] * 3
    assert len(result["model_candidates"]) == 3
    assert len(queries) == 5
    assert [p["phase"] for p in result["search_phases"]] == [
        "model_discovery", "retailer_listing_model_discovery", "retailer_price", "retailer_price", "retailer_price"]


def test_known_model_skips_research_and_model_limit_is_visible(tmp_path):
    req, page, candidate = fixture()
    search = GoogleSupplierSearch(config=config(), artifact_dir=tmp_path)
    calls = []
    def price(requirements, *, query=None):
        calls.append(query)
        return {"status": "NOT_FOUND", "offers": []}
    search._search_once = price
    known = req.model_copy(update={"extra_constraints": {**req.extra_constraints, "model": "4003dw"}})
    search.search(known)
    assert calls == ["4003dw ราคา ร้านไทย"]
    search._find_models = lambda *args: [{**candidate, "model": f"Model{i}", "status": "VERIFIED"} for i in range(5)]
    result = search.search(req, knowledge_pages=[page])
    assert len(calls) == 4 and len(result["model_candidates"]) == 5
    assert any("3 of 5" in message for message in result["warnings"])
