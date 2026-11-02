import pytest

from app.domain.matching import missing_requirement_fields
from app.domain.schemas import RequirementSet
from app.services.google_product_search import search_query


def test_model_question_blocks_selection_even_when_required_fields_exist():
    req = RequirementSet(request_type="SPECIFICATION", category="Printer", brand="HP", quantity=1,
        raw_extraction={"clarification_questions": ["เครื่องเดิมเป็นรุ่นอะไร?"]})
    assert "clarification_questions" in missing_requirement_fields(req)


def test_empty_model_questions_do_not_block_complete_request():
    req = RequirementSet(request_type="EXACT_SKU", exact_sku="M185", quantity=2,
        raw_extraction={"clarification_questions": [" ", ""]})
    assert not missing_requirement_fields(req)


@pytest.mark.parametrize("category,brand,model", [("Accessory", "Logitech", "M185"),
    ("Monitor", "Dell", "P2425H"), ("Accessory", None, "K120")])
def test_search_keeps_requested_marketing_model(category, brand, model):
    req = RequirementSet(request_type="SPECIFICATION", category=category, brand=brand, quantity=2,
        extra_constraints={"model": model})
    assert model in search_query(req)


def test_exact_part_number_is_not_replaced_by_marketing_model():
    req = RequirementSet(request_type="EXACT_SKU", exact_sku="NX.TEST.001", quantity=2,
        extra_constraints={"model": "different model"})
    assert search_query(req).startswith("NX.TEST.001 ")
