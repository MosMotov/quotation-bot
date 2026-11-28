from types import SimpleNamespace

from app.services.search_metrics import external_search_reason, request_outcome_summary, supplier_search_metrics


def test_external_reason_does_not_infer_missing_evidence_from_no_offer():
    assert external_search_reason(None) == "UNKNOWN"
    assert external_search_reason({"evidence_gap_candidates": 1}) == "INCOMPLETE_SUPPLIER_EVIDENCE"
    assert external_search_reason({"identity_review_candidates": 1}) == "INCOMPLETE_SUPPLIER_EVIDENCE"
    assert external_search_reason({"evidence_gap_candidates": 0}) == "NO_FULFILLABLE_SUPPLIER_OFFER"


def test_request_rates_deduplicate_retries_and_keep_partial_requests_separate():
    report = request_outcome_summary([(1, "OFFER_SELECTED"), (1, "NO_VALID_OFFER"),
        (2, "OFFER_SELECTED"), (3, None)], [(1, "INCOMPLETE_SUPPLIER_EVIDENCE"),
        (1, "INCOMPLETE_SUPPLIER_EVIDENCE"), (3, "UNKNOWN"), (99, "UNKNOWN")])
    assert report["requests"] == 3
    assert report["counts"] == {"supplier_any_item": 2, "supplier_all_items": 1,
        "external_search": 2, "external_search_incomplete_evidence": 1,
        "external_search_unknown_reason": 1, "unevaluated_requests": 1}
    assert report["rates"]["supplier_all_items"] == 1 / 3
    assert all(value is None for value in request_outcome_summary([], [])["rates"].values())


def test_metrics_count_offer_rows_separately_and_expose_untracked_gaps():
    def candidate(statuses, research=None, **changes):
        return SimpleNamespace(**({"catalogue_product_id": 1, "supplier_id": 1, "is_eligible": False, "sku_normalized": "TEST",
            "validation_details": {"requirement_checks": [{"status": status} for status in statuses],
                                   "knowledge_research": research or {}}} | changes))
    rows = [candidate(["unknown"], {"job_id": 11}),
            candidate(["conflict"], {"job_id": 11}, supplier_id=2),
            candidate(["unknown", "fail"]), candidate(["unknown"]),
            candidate(["unknown"], {"status": "IDENTITY_REVIEW_REQUIRED"}, catalogue_product_id=None),
            candidate(["pass"], is_eligible=True)]
    report = supplier_search_metrics(rows, catalogue_count=1, mode="active", elapsed_ms=12.3456)
    assert report == {"version": 2, "mode": "active", "evaluation_ms": 12.346,
        "specification_outcomes": {"matched_products": 0, "contradicted_products": 0, "unverified_products": 1, "unmapped_supplier_items": 1},
        "catalogue_products": 1, "supplier_candidates": 6, "supplier_count": 2, "eligible_candidates": 1,
        "unmapped_candidates": 1, "evidence_gap_candidates": 4, "identity_review_candidates": 1,
        "untracked_evidence_gap_candidates": 1, "research_job_ids": [11]}
    empty = supplier_search_metrics([], catalogue_count=0, mode="off", elapsed_ms=0)
    assert empty["evidence_gap_candidates"] == empty["supplier_candidates"] == 0
    assert not empty["research_job_ids"]
