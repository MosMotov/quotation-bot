"""Independent source-grounded verification of extracted specification proposals."""
import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from app.parsers.codex_datasheets import CodexDatasheetAnalyser
from app.services.product_knowledge import contains_quote


class FactVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    assertion_id: int
    exact_model: bool
    brand_supported: bool
    value_supported: bool
    unit_supported: bool
    scope_supported: bool
    verified_value: str | float | bool | None
    verified_unit: str | None
    quote: str = Field(max_length=8000)
    reason: str = Field(min_length=1, max_length=2000)


class FactVerdicts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdicts: list[FactVerdict] = Field(max_length=20)


def supported(verdict, fact, source):
    if not all((verdict.exact_model, verdict.brand_supported, verdict.value_supported,
                verdict.unit_supported, verdict.scope_supported)):
        return False
    if not contains_quote(verdict.quote, source) or verdict.verified_unit != fact["unit"]:
        return False
    if fact["key"].startswith("recommended_monthly_volume"):
        if not re.search(r"recommend\w*|แนะนำ", verdict.quote, re.I) or not re.search(r"month\w*|เดือน", verdict.quote, re.I):
            return False
    original, checked = fact["value"], verdict.verified_value
    if isinstance(original, bool):
        return type(checked) is bool and original == checked
    if isinstance(original, (int, float)):
        if isinstance(checked, bool) or not isinstance(checked, (int, float)) or Decimal(str(original)) != Decimal(str(checked)):
            return False
        numbers = re.findall(r"(?<![\w.])[-+]?\d+(?:,\d{3})*(?:\.\d+)?(?![\w.])", verdict.quote)
        if Decimal(str(original)) in {Decimal(value.replace(",", "")) for value in numbers}:
            return True
        # Vendors print "512GB" or "1x 32GB". Require the same unit and a whole
        # measurement, so digits embedded in a part number cannot prove capacity.
        unit = fact["unit"]
        if unit not in {"GB", "MB", "TB", "Wh", "W", "Hz", "MHz", "GHz", "mm", "cm", "kg", "mAh"}:
            return False
        measures = re.finditer(r"(?<![\w./#-])(?:(\d+)\s*[x×]\s*)?([-+]?\d+(?:,\d{3})*(?:\.\d+)?)"
                               + re.escape(unit) + r"(?![\w/#-]|\.[\w])", verdict.quote)
        return any(match[1] in (None, "1") and Decimal(match[2].replace(",", "")) == Decimal(str(original))
                   for match in measures)
    return isinstance(original, str) and isinstance(checked, str) and original == checked


class CodexDatasheetVerifier(CodexDatasheetAnalyser):
    @property
    def prompt(self):
        return (Path(__file__).resolve().parents[1] / "prompts/datasheet_verification.md").read_text(encoding="utf-8")

    @property
    def revision(self):
        return "datasheet-verifier-v2:" + hashlib.sha256((self.model + self.prompt).encode()).hexdigest()[:24]

    def verify(self, product, sections, facts, source):
        expected = {row["assertion_id"] for row in facts}
        if not facts or len(expected) != len(facts):
            raise ValueError("Unique assertion IDs are required")
        payload = {"product": product, "sections": sections, "proposals": facts, "source": source}
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        if len(encoded) > 120000 or len(facts) > 20:
            raise ValueError("Verification batch exceeds limit")
        result = self._run(self.prompt, encoded, FactVerdicts)
        if len(result.verdicts) != len(expected) or {row.assertion_id for row in result.verdicts} != expected:
            raise ValueError("Codex verification coverage mismatch")
        return result.verdicts
