from types import SimpleNamespace as N
from unittest.mock import Mock

from app.services.research_queue import enqueue_candidate_gaps


def candidate(product_id=1, status="unknown", key="recommended_monthly_volume_min"):
    return N(catalogue_product_id=product_id, validation_details={"requirement_checks": [
        {"requirement": key, "status": status}]})


def test_multiple_supplier_candidates_share_research_job_and_collect_gaps():
    product = N(id=10, identity_key="stable", category="Printer")
    session, queue = Mock(), Mock()
    session.execute.return_value.all.return_value = [(1, product)]
    queue.enqueue_in_session.return_value = N(id=123, status="PENDING")
    rows = [candidate(), candidate(key="installed_ram_gb_min")]
    coverage = enqueue_candidate_gaps(session, queue, rows)
    queue.enqueue_in_session.assert_called_once()
    payload = queue.enqueue_in_session.call_args.args[2]
    assert payload["requested_keys"] == ["installed_ram_gb", "recommended_monthly_volume"]
    assert coverage == {"job_ids": [123], "product_count": 1, "identity_review_count": 0}
    assert all(row.validation_details["knowledge_research"]["job_id"] == 123 for row in rows)


def test_known_failure_does_not_create_irrelevant_spec_research():
    session, queue = Mock(), Mock()
    session.execute.return_value.all.return_value = [(1, N(id=10, identity_key="stable"))]
    row = candidate()
    row.validation_details["requirement_checks"].append({"requirement": "brand", "status": "fail"})
    coverage = enqueue_candidate_gaps(session, queue, [row])
    assert coverage["product_count"] == 0
    queue.enqueue_in_session.assert_not_called()


def test_missing_identity_requires_mapping_review():
    session, queue = Mock(), Mock()
    session.execute.return_value.all.return_value = []
    row = candidate()
    coverage = enqueue_candidate_gaps(session, queue, [row])
    assert coverage["identity_review_count"] == 1
    assert row.validation_details["knowledge_research"]["status"] == "IDENTITY_REVIEW_REQUIRED"
    queue.enqueue_in_session.assert_not_called()
