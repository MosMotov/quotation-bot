from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.persistence.models import Comparison
from app.services.decisions import EnquiryDecisionService
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


def test_pending_question_cannot_select_any_in_stock_product(postgres_session_factory):
    factory = postgres_session_factory
    _selected_comparison(factory)
    with factory() as session:
        before = session.scalar(select(func.count()).select_from(Comparison))
    req = RequirementSet(request_type="SPECIFICATION", category="Notebook", quantity=1,
        raw_extraction={"clarification_questions": ["รุ่นที่เคยสั่งคือรุ่นไหน?"]})
    result = EnquiryDecisionService(factory, FixedTrialClock(), BatchParser([req])).process_enquiry(
        {"request_id": "PENDING-QUESTION-SAFETY", "body": "ขอรุ่นเดิม 1 เครื่อง"})
    assert result.status == "NEEDS_CLARIFICATION" and result.comparison_id is None
    assert "รุ่นที่เคยสั่ง" in result.explanation
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Comparison)) == before
