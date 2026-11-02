import pytest

from app.domain.matching import missing_requirement_fields
from app.domain.schemas import RequirementSet


@pytest.mark.parametrize('model,quantity,missing', [
    ('M185', 2, []), ('M185', None, ['quantity']),
    ('', 2, ['category']), ('   ', 2, ['category']), (None, 2, ['category']),
])
def test_model_can_replace_missing_category_but_not_quantity(model, quantity, missing):
    req = RequirementSet(request_type='SPECIFICATION', quantity=quantity,
        extra_constraints={'model': model} if model is not None else {})
    assert missing_requirement_fields(req) == missing


def test_model_does_not_remove_real_ambiguity():
    req = RequirementSet(request_type='SPECIFICATION', quantity=2,
        extra_constraints={'model': 'M185'}, raw_extraction={'clarification_questions': ['Which brand?']})
    assert missing_requirement_fields(req) == ['clarification_questions']
