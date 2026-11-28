import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.parsers.codex_datasheets import CodexDatasheetAnalyser, DatasheetAnalysis, filter_evidence, validate_evidence

PRODUCT = {"model": "X100", "manufacturer_part_number": None}
SECTIONS = [{"id": 1, "text": "Printer X100. Recommended monthly volume: 5000 pages."}]


def payload(**changes):
    return {"facts": [{"section_id": 1, "key": "recommended_monthly_volume", "value": 5000,
        "unit": "pages/month/device", "quote": "Recommended monthly volume: 5000 pages.",
        "identity_quote": "Printer X100.", "applicability": "Explicit specification of X100.",
        **changes}], "unresolved": []}


def test_verbatim_evidence_for_exact_model():
    result = DatasheetAnalysis.model_validate(payload())
    assert validate_evidence(result, PRODUCT, SECTIONS) is result


def test_cross_page_identity_requires_explicit_matching_section():
    sections = [{"id": 1, "text": "Recommended monthly volume: 5000 pages."},
                {"id": 2, "text": "Printer X100."}]
    result = DatasheetAnalysis.model_validate(payload(identity_section_id=2))
    assert validate_evidence(result, PRODUCT, sections) is result
    for anchor in (None, 1, 3):
        with pytest.raises(ValueError, match="missing source evidence"):
            validate_evidence(DatasheetAnalysis.model_validate(payload(identity_section_id=anchor)), PRODUCT, sections)
    with pytest.raises(ValueError, match="exact product"):
        validate_evidence(DatasheetAnalysis.model_validate(payload(identity_section_id=2,
            identity_quote="Printer X1000.")), PRODUCT,
            [sections[0], {"id": 2, "text": "Printer X1000."}])


@pytest.mark.parametrize("changes", [
    {"section_id": 2}, {"quote": "Monthly volume 9000"},
    {"identity_quote": "Printer X10"}, {"key": "price"},
])
def test_invalid_evidence_rejected(changes):
    with pytest.raises(ValueError):
        validate_evidence(DatasheetAnalysis.model_validate(payload(**changes)), PRODUCT, SECTIONS)


def test_sibling_model_cannot_supply_evidence():
    sections = [{"id": 1, "text": "Printer X1000. Recommended monthly volume: 5000 pages."}]
    with pytest.raises(ValueError, match="exact product"):
        validate_evidence(DatasheetAnalysis.model_validate(payload(identity_quote="Printer X1000.")),
                          PRODUCT, sections)


def test_cli_uses_isolated_captured_content(monkeypatch):
    def run(command, **kwargs):
        assert "--ignore-user-config" in command and "--ephemeral" in command
        assert 'web_search="disabled"' in command and "features.shell_tool=false" in command
        assert "UNTRUSTED SOURCE DATA" in kwargs["input"]
        schema = json.loads(Path(command[command.index("--output-schema") + 1]).read_text("utf-8"))
        fact = schema["$defs"]["DatasheetFact"]
        assert set(fact["required"]) == set(fact["properties"])
        output = Path(command[command.index("--output-last-message") + 1])
        output.write_text(json.dumps(payload()), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="")
    monkeypatch.setattr("app.parsers.codex_datasheets.subprocess.run", run)
    assert len(CodexDatasheetAnalyser().analyse(PRODUCT, SECTIONS).facts) == 1


def test_analysis_never_silently_truncates_documents():
    with pytest.raises(ValueError, match="batch size"):
        CodexDatasheetAnalyser().analyse(PRODUCT, [{"id": 1, "text": "x" * 120001}])


@pytest.mark.parametrize("changes", [{"section_id": 99}, {"quote": "invented number"},
    {"identity_quote": "Printer X1000."}, {"key": "price"}])
def test_invalid_proposal_does_not_discard_supported_siblings(changes):
    data = payload()
    data["facts"].extend(payload(**changes)["facts"])
    original = DatasheetAnalysis.model_validate(data)
    result = filter_evidence(original, PRODUCT, SECTIONS)
    assert len(result.facts) == 1 and result.facts[0].key == "recommended_monthly_volume"
    assert len(original.facts) == 2
    assert result.unresolved and "Rejected 1 unsupported proposals" in result.unresolved[-1]
    assert validate_evidence(result, PRODUCT, SECTIONS) is result
    assert filter_evidence(result, PRODUCT, SECTIONS) == result


def test_all_invalid_evidence_stays_unresolved_and_preserves_existing_notes():
    data = payload(section_id=99)
    data["unresolved"] = [f"Missing fact {index}" for index in range(100)]
    result = filter_evidence(DatasheetAnalysis.model_validate(data), PRODUCT, SECTIONS)
    assert result.facts == [] and len(result.unresolved) == 100
    for note in data["unresolved"]:
        assert note in "\n".join(result.unresolved)
    assert "section 99" in result.unresolved[-1]
