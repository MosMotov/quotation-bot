"""Extract reviewable assertions from captured documents, never from model memory."""
import json
import re
import subprocess
import tempfile
from pathlib import Path
from time import perf_counter

from pydantic import BaseModel, ConfigDict, Field

from app.parsers.codex_enquiries import CodexEnquiryParser
from app.services.product_knowledge import contains_quote
from app.parsers.model_usage import record_model_usage


class DatasheetFact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False,
                              json_schema_serialization_defaults_required=True)
    section_id: int
    key: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    value: str | float | bool
    unit: str | None
    quote: str = Field(min_length=1, max_length=8000)
    identity_quote: str = Field(min_length=1, max_length=2000)
    identity_section_id: int | None = Field(default=None, gt=0)
    applicability: str = Field(min_length=1, max_length=2000)


class DatasheetAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    facts: list[DatasheetFact] = Field(max_length=200)
    unresolved: list[str] = Field(max_length=100)


def validate_evidence(analysis, product, sections):
    by_id = {section["id"]: section["text"] for section in sections}
    identifiers = [product.get("model"), product.get("manufacturer_part_number")]
    identifiers = [value.strip() for value in identifiers if value and value.strip()]
    if analysis.facts and not identifiers:
        raise ValueError("Product requires an exact model or manufacturer part number")
    for fact in analysis.facts:
        source = by_id.get(fact.section_id, "")
        identity_source = by_id.get(fact.identity_section_id or fact.section_id, "")
        if not contains_quote(fact.quote, source) or not contains_quote(fact.identity_quote, identity_source):
            raise ValueError("Datasheet assertion has missing source evidence")
        if not any(re.search(r"(?<!\w)" + re.escape(identifier) + r"(?!\w)",
                             fact.identity_quote, re.I) for identifier in identifiers):
            raise ValueError("Datasheet assertion does not identify the exact product")
        if fact.key in {"price", "cost", "stock", "brand", "model", "sku", "category", "manufacturer_part_number"}:
            raise ValueError("Datasheets cannot change commercial data or product identity")
    return analysis


def filter_evidence(analysis, product, sections):
    accepted, rejected = [], []
    for fact in analysis.facts:
        try:
            validate_evidence(DatasheetAnalysis(facts=[fact], unresolved=[]), product, sections)
        except ValueError as error:
            rejected.append(f"{fact.key[:80]} @ section {fact.section_id}: {error}")
        else:
            accepted.append(fact)
    unresolved = list(analysis.unresolved)
    if rejected:
        summary = f"Rejected {len(rejected)} unsupported proposals: " + "; ".join(rejected)
        if len(unresolved) < 100:
            unresolved.append(summary)
        else:
            unresolved[-1] += "\n" + summary
    return DatasheetAnalysis(facts=accepted, unresolved=unresolved)


class CodexDatasheetAnalyser:
    def __init__(self, cli_path="codex", *, model="gpt-6-luna", timeout_seconds=120):
        self.cli_path, self.model, self.timeout_seconds = cli_path, model, timeout_seconds

    def analyse(self, product, sections, requested_keys=()):
        if not sections or len({row["id"] for row in sections}) != len(sections):
            raise ValueError("Unique document sections are required")
        payload = {"product": product, "sections": sections, "requested_keys": list(requested_keys)}
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        if len(encoded) > 120000:
            raise ValueError("Datasheet analysis exceeds batch size; split document sections")
        prompt = (Path(__file__).resolve().parents[1] / "prompts/datasheets.md").read_text(encoding="utf-8")
        analysis = self._run(prompt, encoded, DatasheetAnalysis)
        return filter_evidence(analysis, product, sections)

    def _run(self, prompt, encoded, response_model):
        with tempfile.TemporaryDirectory(prefix="quotation-datasheet-") as directory:
            schema, output = Path(directory) / "schema.json", Path(directory) / "result.json"
            schema.write_text(json.dumps(response_model.model_json_schema(mode="serialization")), encoding="utf-8")
            command = [self.cli_path, "exec", "--model", self.model,
                "-c", 'model_reasoning_effort="high"', "-c", 'approval_policy="never"',
                "-c", 'web_search="disabled"', "-c", "features.shell_tool=false",
                "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral",
                "--ignore-user-config", "--ignore-rules", "--json", "--output-schema", str(schema),
                "--output-last-message", str(output), "--color", "never", "-"]
            started, result, timed_out = perf_counter(), None, False
            try:
                result = subprocess.run(command, input=prompt + "\nUNTRUSTED SOURCE DATA:\n" + encoded,
                    text=True, encoding="utf-8", capture_output=True, timeout=self.timeout_seconds,
                    cwd=directory, env=CodexEnquiryParser._cli_environment())
            except subprocess.TimeoutExpired:
                timed_out = True
                raise ValueError("Codex datasheet analysis timed out") from None
            finally:
                record_model_usage(self.model, response_model.__name__, started, result=result, timed_out=timed_out)
            if result.returncode or not output.is_file():
                if '"invalid_json_schema"' in result.stdout.replace('\\"', '"'):
                    raise ValueError("Datasheet output schema rejected: invalid_json_schema")
                raise ValueError("Codex datasheet analysis failed")
            for line in result.stdout.splitlines():
                event = json.loads(line)
                if event.get("item", {}).get("type") in {"command_execution", "mcp_tool_call", "web_search"}:
                    raise ValueError("Codex attempted tool use during document analysis")
            return response_model.model_validate_json(output.read_text(encoding="utf-8"))
