import subprocess
import json
import pytest

from app.domain.enums import RequestType
from app.parsers.codex_enquiries import CodexEnquiryParser


def test_prompt_queries_explicit_part_number_before_product_attributes():
    prompt = CodexEnquiryParser().prompt_template

    assert "manufacturer_part_number" in prompt
    assert "If the customer explicitly provides a manufacturer part number" in prompt
    assert "only when no explicit part number" in prompt


def test_codex_parser_sends_unicode_prompt_as_utf8(monkeypatch):
    response = """{"query":{"request_type":"SPECIFICATION","quantity":2,"exact_sku":null,"category":"Laptop","installed_ram_gb_min":16,"ssd_gb_min":512,"os_edition":null,"included_warranty_years_min":null,"cpu_family":null,"brand":null,"screen_size_inches":null,"budget":null,"extra_constraints":[]},"clarification_questions":[]}"""
    body = "Quotation request: \u0e01"

    def run_codex(args, **kwargs):
        assert args[args.index("--model") + 1] == "gpt-6.1-sol"
        assert 'model_reasoning_effort="medium"' in args
        assert kwargs["encoding"] == "utf-8"
        assert body in kwargs["input"]
        return subprocess.CompletedProcess(args, 0, stdout=response, stderr="")

    monkeypatch.setattr("app.parsers.codex_enquiries.subprocess.run", run_codex)

    result = CodexEnquiryParser().parse(
        {"subject": "Request", "body": body, "catalogue_context": {}}
    )

    assert result.request_type == RequestType.SPECIFICATION
    assert result.quantity == 2
    assert result.category == "Laptop"
    assert result.raw_extraction["ai_contract"] == CodexEnquiryParser().contract(batch=False)


def test_batch_parser_preserves_unknown_skus_and_order(monkeypatch):
    import json

    base = dict(
        request_type="EXACT_SKU",
        quantity=2,
        exact_sku="UNKNOWN-ONE",
        category=None,
        installed_ram_gb_min=None,
        ssd_gb_min=None,
        os_edition=None,
        included_warranty_years_min=None,
        cpu_family=None,
        brand=None,
        screen_size_inches=None,
        budget=None,
        extra_constraints=[],
    )
    response = {
        "items": [
            {"query": base, "clarification_questions": []},
            {
                "query": {**base, "exact_sku": "UNKNOWN-TWO", "quantity": 3},
                "clarification_questions": [],
            },
        ]
    }

    def run(args, **kwargs):
        return subprocess.CompletedProcess(
            args, 0, stdout=json.dumps(response), stderr=""
        )

    monkeypatch.setattr("app.parsers.codex_enquiries.subprocess.run", run)
    results = CodexEnquiryParser().parse_many({"body": "two products"})
    assert [(r.exact_sku, r.quantity) for r in results] == [
        ("UNKNOWN-ONE", 2),
        ("UNKNOWN-TWO", 3),
    ]


def test_explicit_model_and_effort_override_is_passed_without_fallback(monkeypatch):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        assert args[args.index("--model") + 1] == "candidate-model"
        assert 'model_reasoning_effort="high"' in args
        return subprocess.CompletedProcess(args, 1, "", "Model unavailable")
    monkeypatch.setattr("app.parsers.codex_enquiries.subprocess.run", run)
    from app.parsers.codex_enquiries import CodexEnquiryError
    with pytest.raises(CodexEnquiryError):
        CodexEnquiryParser(model="candidate-model", reasoning_effort="high").parse_many({"body":"test"})
    assert len(calls) == 1


@pytest.mark.parametrize("options", [{"model":""}, {"model":"  "}, {"reasoning_effort":"automatic"}])
def test_implicit_or_invalid_model_configuration_is_rejected(options):
    with pytest.raises(ValueError):
        CodexEnquiryParser(**options)
