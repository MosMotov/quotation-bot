from copy import deepcopy
from app.parsers.catalogue_context import prompt_catalogue_context
from app.domain.catalogue_contract import normalize_requirements
from app.domain.schemas import RequirementSet


def test_prompt_context_is_bounded_and_preserves_requested_examples_and_references():
    context = {"attribute_keys": ["model", "notes"], "brands": ["HP"],
        "product_references": [{"sku_normalized": "9T9J6AA", "model": "Voyager Focus 2"}],
        "attribute_values": {"model": [f"Model{i}" for i in range(50)], "notes": ["x" * 10000] * 50}}
    original = deepcopy(context)
    compact = prompt_catalogue_context(context, "ขอราคา Model49 2 เครื่อง")
    assert compact["attribute_values"]["model"][0] == "Model49"
    assert len(compact["attribute_values"]["notes"]) == 10
    assert len(compact["attribute_values"]["notes"][0]) == 256
    assert compact["product_references"] == context["product_references"]
    assert compact["attribute_keys"] == context["attribute_keys"]
    assert compact["attribute_values_are_examples"]
    assert context == original


def test_storage_interface_alias_remains_a_supported_constraint_after_compaction():
    request = RequirementSet(request_type="SPECIFICATION", category="Storage", quantity=2,
        extra_constraints={"storage_type": "SSD", "ssd_interface": "SATA"})
    normalized = normalize_requirements(request, {})
    assert normalized.extra_constraints == {"storage_type": "SSD", "interface": "SATA"}
    notebook = request.model_copy(update={"category": "Notebook"})
    assert normalize_requirements(notebook, {}).extra_constraints["ssd_interface"] == "SATA"


def test_prompt_context_preserves_all_attribute_keys_even_when_definitions_are_sampled():
    values = {f"field_{i}": [str(i)] for i in range(100)}
    context = {"attribute_keys": list(values), "attribute_values": values,
        "attribute_definitions": {key: {"label_en": key} for key in values}}
    compact = prompt_catalogue_context(context, "field_99")
    assert compact["attribute_keys"] == context["attribute_keys"]
    assert "field_99" in compact["attribute_values"]
    assert len(compact["attribute_definitions"]) == 30
