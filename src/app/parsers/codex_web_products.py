"""Extract product facts from captured pages; Codex never performs discovery."""
import json
import subprocess
import tempfile
from threading import BoundedSemaphore
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.parsers.codex_enquiries import CodexEnquiryParser
from app.services.supplier_search import Evidence

WEB_PRODUCT_MODEL = "gpt-6-luna"
WEB_PRODUCT_REASONING = "medium"
WEB_MODEL_SLOTS = BoundedSemaphore(2)


class PageAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_id: str
    is_product: bool
    product: str = Field(max_length=250)
    summary: str = Field(max_length=1000)
    price_amount: str | None
    currency: str | None
    price_evidence: str = Field(max_length=500)
    stock_status: Literal["in_stock", "out_of_stock", "unknown"]
    stock_count: int | None = Field(ge=0, strict=True)
    stock_evidence: str = Field(max_length=500)
    checks: list[Evidence]


class PageAnalyses(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pages: list[PageAnalysis]


class ModelCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_id: str
    brand: str = Field(min_length=1, max_length=80)
    model: str = Field(min_length=1, max_length=120)
    identity_evidence: str = Field(min_length=1, max_length=1000)
    checks: list[Evidence]


class ModelCandidates(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidates: list[ModelCandidate] = Field(max_length=12)


class CodexWebProductAnalyser:
    def __init__(self, cli_path="codex", *, model=WEB_PRODUCT_MODEL,
                 reasoning_effort=WEB_PRODUCT_REASONING, timeout_seconds=90):
        self.cli_path, self.model = cli_path, model
        self.reasoning_effort, self.timeout_seconds = reasoning_effort, timeout_seconds

    def cache_key(self, requirements, pages):
        from app.domain.web_offer_evidence import digest
        prompt = (Path(__file__).resolve().parents[1] / "prompts/web_products.md").read_text(encoding="utf-8")
        return digest({"model": self.model, "reasoning_effort": self.reasoning_effort,
            "prompt": prompt, "schema": PageAnalyses.model_json_schema(), "evidence_schema_version": 2,
            "requirements": requirements.model_dump(mode="json", exclude={"raw_extraction", "preferences"}),
            "pages": [{key: page[key] for key in ("id", "url", "title", "text", "structured_data")} for page in pages]})

    def analyse(self, requirements, pages):
        from app.services.google_supplier_search import configuration_checks, required_checks
        inputs = []
        for page in pages:
            inputs.append({key: page[key] for key in ("id", "url", "title") } | {
                "text": page["text"][:36000],
                "structured_data": json.dumps(page["structured_data"], ensure_ascii=False)[:16000]})
        prompt = (Path(__file__).resolve().parents[1] / "prompts/web_products.md").read_text(encoding="utf-8")
        payload = {"requirements": requirements.model_dump(mode="json", exclude={"raw_extraction", "preferences"}),
                   "required_checks": sorted(required_checks(requirements)),
                   "configuration_checks": configuration_checks(requirements), "pages": inputs}
        response = self._run(prompt, payload, PageAnalyses)
        expected = {page["id"] for page in pages}
        counts = {}
        for page in response.pages:
            counts[page.page_id] = counts.get(page.page_id, 0) + 1
        return {page.page_id: page.model_dump() for page in response.pages
                if page.page_id in expected and counts[page.page_id] == 1}

    def discover_models(self, requirements, pages):
        from app.services.google_supplier_search import configuration_checks, required_checks
        prompt = (Path(__file__).resolve().parents[1] / "prompts/model_discovery.md").read_text(encoding="utf-8")
        payload = {"requirements": requirements.model_dump(mode="json", exclude={"raw_extraction", "preferences"}),
            "required_checks": sorted(required_checks(requirements) - {"quantity", "stock_status", "budget"}),
            "configuration_checks": configuration_checks(requirements),
            "pages": [{key: page.get(key) for key in ("id", "url", "title", "text", "structured_data")}
                | {"text": page.get("text", "")[:36000],
                   "structured_data": json.dumps(page.get("structured_data", []), ensure_ascii=False)[:16000]} for page in pages]}
        return [row.model_dump() for row in self._run(prompt, payload, ModelCandidates).candidates]

    def _run(self, prompt, payload, schema_type):
        with tempfile.TemporaryDirectory(prefix="quotation-page-analysis-") as directory:
            schema, output = Path(directory) / "schema.json", Path(directory) / "result.json"
            output_schema = schema_type.model_json_schema()
            if payload.get("required_checks"):
                output_schema["$defs"]["Evidence"]["properties"]["requirement"]["enum"] = payload["required_checks"]
            schema.write_text(json.dumps(output_schema), encoding="utf-8")
            command = [self.cli_path, "exec", "--model", self.model,
                "-c", f'model_reasoning_effort="{self.reasoning_effort}"',
                "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
                "-c", "features.shell_tool=false", "--sandbox", "read-only",
                "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                "--json", "--output-schema", str(schema), "--output-last-message", str(output),
                "--color", "never", "-"]
            try:
                from app.parsers.model_usage import run_model_command
                with WEB_MODEL_SLOTS:
                    result = run_model_command(self.model, "WebProductAnalysis" if schema_type is PageAnalyses else "WebModelDiscovery",
                        command, input=prompt + "\nUNTRUSTED SOURCE DATA:\n" +
                        json.dumps(payload, ensure_ascii=False), text=True, encoding="utf-8",
                        capture_output=True, timeout=self.timeout_seconds, cwd=directory,
                        env=CodexEnquiryParser._cli_environment())
            except subprocess.TimeoutExpired:
                raise ValueError("Codex page analysis timed out") from None
            if result.returncode or not output.is_file():
                raise ValueError("Codex page analysis failed; check model access, CLI sign-in and usage limits")
            for line in result.stdout.splitlines():
                event = json.loads(line)
                if event.get("item", {}).get("type") in {"command_execution", "mcp_tool_call", "web_search"}:
                    raise ValueError("Codex attempted tool use instead of captured-page analysis")
            return schema_type.model_validate_json(output.read_text(encoding="utf-8"))
