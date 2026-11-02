import json
import hashlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from app.parsers.codex_telegram import CodexTelegramParser


def response(**changes):
    query = dict(request_type="EXACT_SKU", exact_sku="M185", quantity=2, category=None,
        installed_ram_gb_min=None, ssd_gb_min=None, os_edition=None, included_warranty_years_min=None,
        cpu_family=None, brand=None, screen_size_inches=None, budget=None, extra_constraints=[])
    return {"intent": "request", "uses_reference": False,
            "items": [{"query": query, "clarification_questions": []}], **changes}


def install(monkeypatch, output, events=""):
    calls = []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        Path(command[command.index("--output-last-message") + 1]).write_text(json.dumps(output), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout=events)
    monkeypatch.setattr("app.parsers.codex_telegram.subprocess.run", run)
    return calls


def test_each_message_gets_fresh_read_only_session_and_only_supplied_context(monkeypatch):
    monkeypatch.setenv("SERPER_API_KEY", "private-secret")
    calls = install(monkeypatch, response())
    parser = CodexTelegramParser()
    for message in ("ขอใบเสนอราคา M185 2 ชิ้น", "ช่วยหาราคา M185 2 ชิ้น"):
        plan = parser.interpret({"message": message, "catalogue_context": {}, "secret": "do-not-pass"})
        assert plan["requirements"][0]["exact_sku"] == "M185"
        assert plan["ai_contract"]["model"] == "gpt-6.1-sol"
    assert calls[0][1]["cwd"] != calls[1][1]["cwd"]
    for command, kwargs in calls:
        assert "--ephemeral" in command and "resume" not in command
        assert "features.shell_tool=false" in command and 'web_search="disabled"' in command
        assert "--ignore-user-config" in command and "--ignore-rules" in command
        assert kwargs["encoding"] == "utf-8" and "SERPER_API_KEY" not in kwargs["env"]
        payload = json.loads(kwargs["input"].split("UNTRUSTED TELEGRAM DATA:\n")[1])
        assert "secret" not in payload and "reference_requirements" in payload


@pytest.mark.parametrize("intent", ["other", "unclear"])
def test_unrelated_or_unclear_text_does_not_invent_products(monkeypatch, intent):
    install(monkeypatch, response(intent=intent, items=[]))
    result = CodexTelegramParser().interpret({"message": "asdf"})
    assert result["intent"] == intent and result["requirements"] == []


def test_unverified_or_prefix_only_sku_is_rejected(monkeypatch):
    install(monkeypatch, response())
    for message in ("ช่วยหาราคา", "หา M185D จำนวน 2"):
        with pytest.raises(ValueError):
            CodexTelegramParser().interpret({"message": message})


def test_short_answer_can_only_use_explicit_backend_reference(monkeypatch):
    install(monkeypatch, response(uses_reference=True))
    with pytest.raises(ValueError):
        CodexTelegramParser().interpret({"message": "2 ชิ้น"})
    plan = CodexTelegramParser().interpret({"message": "2 ชิ้น", "reference_requirements": [{"exact_sku": "M185"}]})
    assert plan["uses_reference"] and plan["requirements"][0]["quantity"] == 2


@pytest.mark.parametrize("events", ['{"item":{"type":"command_execution"}}', '{"item":{"type":"mcp_tool_call"}}', 'malformed'])
def test_tool_use_and_invalid_event_streams_fail_closed(monkeypatch, events):
    install(monkeypatch, response(), events)
    with pytest.raises(ValueError):
        CodexTelegramParser().interpret({"message": "M185 2"})


def test_timeout_does_not_produce_a_fake_query(monkeypatch):
    def run(*args, **kwargs):
        raise subprocess.TimeoutExpired("codex", 120)
    monkeypatch.setattr("app.parsers.codex_telegram.subprocess.run", run)
    with pytest.raises(ValueError, match="ไม่สำเร็จ"):
        CodexTelegramParser().interpret({"message": "M185 2"})


def image_attachment(tmp_path, name="private-customer-name.png"):
    path = tmp_path / name
    Image.new("RGB", (100, 50), "white").save(path)
    return {"stored_path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def image_response(**changes):
    plan = response(image_text=[{"image_index": 1, "text": "SKU M185 quantity 2"}], **changes)
    plan["items"][0]["image_evidence"] = [{"image_index": 1, "quote": "SKU M185"}]
    return plan


def test_image_only_enquiry_stages_image_with_private_manifest(monkeypatch, tmp_path):
    attachment = image_attachment(tmp_path)
    calls = install(monkeypatch, image_response())
    result = CodexTelegramParser().interpret({"message": "", "image_attachments": [attachment]})
    assert result["requirements"][0]["exact_sku"] == "M185"
    command, kwargs = calls[0]
    assert "--image" in command
    assert attachment["stored_path"] not in kwargs["input"]
    assert "private-customer-name" not in kwargs["input"]
    payload = json.loads(kwargs["input"].split("UNTRUSTED TELEGRAM DATA:\n")[1])
    assert payload["images"] == [{"image_index": 1, "role": "current"}]
    assert result["ai_contract"]["parser_version"] == "3"


@pytest.mark.parametrize("damage", ["missing_hash", "wrong_hash", "missing_file", "corrupt"])
def test_invalid_images_fail_before_model_call(monkeypatch, tmp_path, damage):
    attachment = image_attachment(tmp_path)
    if damage == "missing_hash":
        attachment.pop("sha256")
    elif damage == "wrong_hash":
        attachment["sha256"] = "0" * 64
    elif damage == "missing_file":
        Path(attachment["stored_path"]).unlink()
    else:
        Path(attachment["stored_path"]).write_bytes(b"\x89PNG\r\n\x1a\ncorrupt")
        attachment["sha256"] = hashlib.sha256(Path(attachment["stored_path"]).read_bytes()).hexdigest()
    calls = install(monkeypatch, image_response())
    with pytest.raises(ValueError):
        CodexTelegramParser().interpret({"message": "M185 2", "image_attachments": [attachment]})
    assert not calls


@pytest.mark.parametrize("invalid", ["missing_quote", "wrong_quote", "prefix_only", "truncated_quote", "wrong_index", "no_transcript"])
def test_image_sku_requires_matching_visible_quote(monkeypatch, tmp_path, invalid):
    plan = image_response()
    if invalid == "missing_quote":
        plan["items"][0]["image_evidence"] = []
    elif invalid == "wrong_quote":
        plan["items"][0]["image_evidence"][0]["quote"] = "M185 invented"
    elif invalid == "prefix_only":
        plan["image_text"][0]["text"] = "SKU M185D quantity 2"
        plan["items"][0]["image_evidence"][0]["quote"] = "SKU M185D"
    elif invalid == "truncated_quote":
        plan["image_text"][0]["text"] = "SKU M185D quantity 2"
    elif invalid == "wrong_index":
        plan["items"][0]["image_evidence"][0]["image_index"] = 2
    else:
        plan["image_text"] = []
    install(monkeypatch, plan)
    with pytest.raises(ValueError):
        CodexTelegramParser().interpret({"message": "price please", "image_attachments": [image_attachment(tmp_path)]})


def test_followup_can_use_reference_image_without_parsed_requirements(monkeypatch, tmp_path):
    calls = install(monkeypatch, image_response(uses_reference=True))
    result = CodexTelegramParser().interpret({"message": "2 pieces, please quote", "reference_requirements": [],
        "reference_image_attachments": [image_attachment(tmp_path)],
        "reference_messages": [{"original_text": "please quote the attached product"}],
        "reference_clarification_questions": ["How many pieces?"]})
    assert result["uses_reference"] and result["requirements"][0]["quantity"] == 2
    payload = json.loads(calls[0][1]["input"].split("UNTRUSTED TELEGRAM DATA:\n")[1])
    assert payload["images"] == [{"image_index": 1, "role": "reference"}]
    assert payload["reference_messages"][0]["original_text"] == "please quote the attached product"
    assert payload["reference_clarification_questions"] == ["How many pieces?"]


def test_independent_request_cannot_borrow_reference_image_sku(monkeypatch, tmp_path):
    install(monkeypatch, image_response())
    with pytest.raises(ValueError):
        CodexTelegramParser().interpret({"message": "find a different mouse",
            "reference_image_attachments": [image_attachment(tmp_path)]})


def test_short_answer_can_use_original_reference_message(monkeypatch):
    install(monkeypatch, response(uses_reference=True))
    result = CodexTelegramParser().interpret({"message": "2 pieces", "reference_messages": [{"original_text": "quote M185"}]})
    assert result["uses_reference"]


def test_unrelated_image_has_no_requirements(monkeypatch, tmp_path):
    install(monkeypatch, response(intent="other", items=[], image_text=[{"image_index": 1, "text": "a landscape"}]))
    result = CodexTelegramParser().interpret({"image_attachments": [image_attachment(tmp_path)]})
    assert result["intent"] == "other" and result["requirements"] == []


def test_combined_context_image_limit_is_ten(monkeypatch, tmp_path):
    attachment = image_attachment(tmp_path)
    calls = install(monkeypatch, response())
    with pytest.raises(ValueError):
        CodexTelegramParser().interpret({"message": "M185 2", "image_attachments": [attachment] * 6,
            "reference_image_attachments": [attachment] * 5})
    assert not calls


def test_image_output_schema_requires_all_evidence_fields():
    schema = CodexTelegramParser().schema
    assert "image_text" in schema["required"]
    item = schema["properties"]["items"]["items"]
    assert "image_evidence" in item["required"]
    for field in (schema["properties"]["image_text"], item["properties"]["image_evidence"]):
        assert set(field["items"]["properties"]) == set(field["items"]["required"])


def test_reference_questions_cannot_supply_invented_sku(monkeypatch):
    install(monkeypatch, response(uses_reference=True))
    with pytest.raises(ValueError):
        CodexTelegramParser().interpret({"message": "yes 2", "reference_messages": [{"message": "quote a mouse"}],
            "reference_clarification_questions": ["Did you mean M185?"]})


def test_duplicate_image_dedup_keeps_actual_reference_indices(monkeypatch, tmp_path):
    current = image_attachment(tmp_path)
    prior = image_attachment(tmp_path, "prior.png")
    Image.new("RGB", (100, 50), "black").save(prior["stored_path"])
    prior["sha256"] = hashlib.sha256(Path(prior["stored_path"]).read_bytes()).hexdigest()
    plan = image_response(uses_reference=True)
    plan["image_text"][0]["image_index"] = 2
    plan["items"][0]["image_evidence"][0]["image_index"] = 2
    calls = install(monkeypatch, plan)
    result = CodexTelegramParser().interpret({"message": "2 please", "image_attachments": [current, current],
        "reference_image_attachments": [prior]})
    assert result["uses_reference"]
    payload = json.loads(calls[0][1]["input"].split("UNTRUSTED TELEGRAM DATA:\n")[1])
    assert payload["images"] == [{"image_index": 1, "role": "current"}, {"image_index": 2, "role": "reference"}]


def test_image_only_specification_requires_visible_evidence(monkeypatch, tmp_path):
    plan = response(image_text=[{"image_index": 1, "text": "Notebook 16 inch"}])
    plan["items"][0]["query"].update(request_type="SPECIFICATION", exact_sku=None, category="Notebook")
    calls = install(monkeypatch, plan)
    source = {"image_attachments": [image_attachment(tmp_path)]}
    with pytest.raises(ValueError):
        CodexTelegramParser().interpret(source)
    assert len(calls) == 1


def test_image_only_specification_accepts_visible_evidence(monkeypatch, tmp_path):
    plan = response(image_text=[{"image_index": 1, "text": "Notebook 16 inch"}])
    plan["items"][0]["query"].update(request_type="SPECIFICATION", exact_sku=None, category="Notebook")
    plan["items"][0]["image_evidence"] = [{"image_index": 1, "quote": "Notebook 16 inch"}]
    install(monkeypatch, plan)
    result = CodexTelegramParser().interpret({"image_attachments": [image_attachment(tmp_path)]})
    assert result["requirements"][0]["category"] == "Notebook"


@pytest.mark.parametrize("sku, visible", [("NX.KS5ST.001", "NX.KS5ST.001.2"), ("AB123", "AB123/TH"),
    ("AB123", "AB123#TH"), ("AB123", "TH/AB123"), ("AB123", "TH#AB123")])
@pytest.mark.parametrize("source_type", ["text", "image"])
def test_sku_separator_prefixes_are_not_exact_identifiers(monkeypatch, tmp_path, sku, visible, source_type):
    plan = response()
    plan["items"][0]["query"]["exact_sku"] = sku
    if source_type == "image":
        plan["image_text"] = [{"image_index": 1, "text": f"SKU {visible} quantity 2"}]
        plan["items"][0]["image_evidence"] = [{"image_index": 1, "quote": sku}]
        source = {"image_attachments": [image_attachment(tmp_path)]}
    else:
        source = {"message": f"quote {visible} 2 pieces"}
    install(monkeypatch, plan)
    with pytest.raises(ValueError):
        CodexTelegramParser().interpret(source)


@pytest.mark.parametrize("sku", ["NX.KS5ST.001.2", "AB123/TH", "AB123#TH"])
def test_complete_identifiers_with_separators_remain_valid(monkeypatch, sku):
    plan = response()
    plan["items"][0]["query"]["exact_sku"] = sku
    install(monkeypatch, plan)
    result = CodexTelegramParser().interpret({"message": f"quote {sku} 2 pieces"})
    assert result["requirements"][0]["exact_sku"] == sku


def test_nested_reference_clarification_cannot_supply_sku(monkeypatch):
    install(monkeypatch, response(uses_reference=True))
    with pytest.raises(ValueError):
        CodexTelegramParser().interpret({"message": "2 pieces", "reference_requirements": [{
            "request_type": "SPECIFICATION", "category": "Mouse", "exact_sku": None,
            "raw_extraction": {"clarification_questions": ["Is model M185?"],
                "query": {"exact_sku": "M185"}}}]})


def test_unknown_generated_reference_fields_cannot_supply_sku(monkeypatch):
    install(monkeypatch, response(uses_reference=True))
    with pytest.raises(ValueError):
        CodexTelegramParser().interpret({"message": "2 pieces", "reference_requirements": [{
            "request_type": "SPECIFICATION", "category": "Mouse", "exact_sku": None,
            "suggested_product": "M185"}]})


def test_validated_reference_query_keeps_known_sku(monkeypatch):
    calls = install(monkeypatch, response(uses_reference=True))
    result = CodexTelegramParser().interpret({"message": "2 pieces", "reference_requirements": [{
        "request_type": "EXACT_SKU", "exact_sku": "M185", "quantity": None,
        "raw_extraction": {"clarification_questions": ["How many pieces?"]}}]})
    assert result["uses_reference"] and result["requirements"][0]["exact_sku"] == "M185"
    payload = json.loads(calls[0][1]["input"].split("UNTRUSTED TELEGRAM DATA:\n")[1])
    assert "raw_extraction" not in payload["reference_requirements"][0]


@pytest.mark.parametrize("message", ["Please quote M185.", "Please quote M185. Quantity 2",
    "Please quote M185, quantity 2", "Please quote M185,", "Please quote M185.\nQuantity 2"])
def test_sentence_punctuation_does_not_hide_exact_sku(monkeypatch, message):
    install(monkeypatch, response())
    result = CodexTelegramParser().interpret({"message": message})
    assert result["requirements"][0]["exact_sku"] == "M185"


def test_identifier_including_trailing_period_remains_exact(monkeypatch):
    plan = response()
    plan["items"][0]["query"]["exact_sku"] = "M185."
    install(monkeypatch, plan)
    result = CodexTelegramParser().interpret({"message": "Please quote M185. Quantity 2"})
    assert result["requirements"][0]["exact_sku"] == "M185."
