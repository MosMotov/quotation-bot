from types import SimpleNamespace

from app.services.search_metrics import supplier_search_metrics


def test_metrics_count_offer_rows_separately_and_expose_untracked_gaps():
    def candidate(statuses, research=None, **changes):
        return SimpleNamespace(**({"catalogue_product_id": 1, "supplier_id": 1, "is_eligible": False,
            "validation_details": {"requirement_checks": [{"status": status} for status in statuses],
                                   "knowledge_research": research or {}}} | changes))
    rows = [candidate(["unknown"], {"job_id": 11}),
            candidate(["conflict"], {"job_id": 11}, supplier_id=2),
            candidate(["unknown", "fail"]), candidate(["unknown"]),
            candidate(["unknown"], {"status": "IDENTITY_REVIEW_REQUIRED"}, catalogue_product_id=None),
            candidate(["pass"], is_eligible=True)]
    report = supplier_search_metrics(rows, catalogue_count=1, mode="active", elapsed_ms=12.3456)
    assert report == {"version": 1, "mode": "active", "evaluation_ms": 12.346,
        "catalogue_products": 1, "supplier_candidates": 6, "supplier_count": 2, "eligible_candidates": 1,
        "unmapped_candidates": 1, "evidence_gap_candidates": 4, "identity_review_candidates": 1,
        "untracked_evidence_gap_candidates": 1, "research_job_ids": [11]}
    empty = supplier_search_metrics([], catalogue_count=0, mode="off", elapsed_ms=0)
    assert empty["evidence_gap_candidates"] == empty["supplier_candidates"] == 0
    assert not empty["research_job_ids"]
