"""A fresh, read-only Codex interpretation for each Telegram enquiry."""
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from PIL import Image

from app.enquiry_ai import ENQUIRY_MODEL, ENQUIRY_REASONING_EFFORT
from app.domain.schemas import RequirementSet
from app.parsers.codex_enquiries import CodexEnquiryParser, _Response
from app.parsers.email_images import stage_email_images
from app.parsers.model_usage import run_model_command


class _ImageText(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image_index: int = Field(ge=1, le=10)
    text: str = Field(max_length=30000)


class _ImageEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image_index: int = Field(ge=1, le=10)
    quote: str = Field(min_length=1, max_length=1000)


class _TelegramItem(_Response):
    image_evidence: list[_ImageEvidence] = Field(default_factory=list, max_length=20)


class TelegramPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["request", "unclear", "other"]
    uses_reference: bool
    items: list[_TelegramItem] = Field(max_length=20)
    image_text: list[_ImageText] = Field(default_factory=list, max_length=10)


class CodexTelegramParser:
    parser_type = "CODEX_TELEGRAM"
    parser_version = "6"

    def __init__(self, cli_path="codex", timeout_seconds=120, *, model=ENQUIRY_MODEL,
                 reasoning_effort=ENQUIRY_REASONING_EFFORT):
        self.cli_path, self.timeout_seconds = cli_path, timeout_seconds
        self.model, self.reasoning_effort = model, reasoning_effort
        if not model or any(c.isspace() for c in model) or reasoning_effort not in {"low", "medium", "high", "xhigh"}:
            raise ValueError("Explicit Telegram model and reasoning effort are required")
        prompts = Path(__file__).resolve().parents[1] / "prompts"
        self.prompt = (prompts / "telegram_request.md").read_text(encoding="utf-8") + "\n" + (prompts / "email_to_query.md").read_text(encoding="utf-8")
        self.schema = json.loads((prompts / "email_batch_schema.json").read_text(encoding="utf-8"))
        self.schema["properties"]["intent"] = {"type": "string", "enum": ["request", "unclear", "other"]}
        self.schema["properties"]["uses_reference"] = {"type": "boolean"}
        self.schema["required"] = ["intent", "uses_reference", "items", "image_text"]
        self.schema["properties"]["items"].update(minItems=0, maxItems=20)
        self.schema["properties"]["image_text"] = self._image_schema("text", 30000, 10)
        item = self.schema["properties"]["items"]["items"]
        item["required"].append("image_evidence")
        item["properties"]["image_evidence"] = self._image_schema("quote", 1000, 20)

    @staticmethod
    def _image_schema(field, length, count):
        return {"type": "array", "maxItems": count, "items": {"type": "object", "additionalProperties": False,
            "required": ["image_index", field], "properties": {
                "image_index": {"type": "integer", "minimum": 1, "maximum": 10},
                field: {"type": "string", "maxLength": length, **({"minLength": 1} if field == "quote" else {})}}}}

    @staticmethod
    def _stage_images(source, directory):
        current = source.get("image_attachments") or []
        reference = source.get("reference_image_attachments") or []
        attachments = current + reference
        for attachment in attachments:
            if not re.fullmatch(r"[a-fA-F0-9]{64}", attachment.get("sha256") or ""):
                raise ValueError("Image checksum is required")
        arguments = stage_email_images({"image_attachments": attachments}, directory)
        manifest = []
        for index, path in enumerate(arguments[1::2], 1):
            with Image.open(path) as image:
                image.verify()
            # Staging deduplicates bytes and expands GIF frames; use its source index for the role.
            source_index = int(re.match(r"email-image-(\d+)", Path(path).stem)[1])
            manifest.append({"image_index": index, "role": "current" if source_index <= len(current) else "reference"})
        return arguments, manifest

    @staticmethod
    def _contains_sku(sku, text):
        return bool(re.search(r"(?<![A-Z0-9_./#-])" + re.escape(sku) +
            r"(?![A-Z0-9_/#-]|\.[A-Z0-9_./#-])", text, re.I))

    @staticmethod
    def _reference_requirements(source):
        requirements = []
        for reference in source.get("reference_requirements") or []:
            query = {key: value for key, value in reference.items()
                if key in RequirementSet.model_fields and key != "raw_extraction"}
            query.setdefault("request_type", "EXACT_SKU" if query.get("exact_sku") else "SPECIFICATION")
            requirements.append(RequirementSet.model_validate(query).model_dump(mode="json", exclude={"raw_extraction"}))
        return requirements

    def _validate_evidence(self, plan, source, manifest):
        reference_keys = ("reference_requirements", "reference_customer_text", "reference_messages", "reference_image_attachments")
        if plan.uses_reference and not any(source.get(key) for key in reference_keys):
            raise ValueError("No referenced request")
        evidence = str(source.get("message") or "") + " " + str(source.get("quoted_customer_text") or "")
        if plan.uses_reference:
            evidence += " " + " ".join(json.dumps(source[key], ensure_ascii=False)
                for key in reference_keys[:-1] if source.get(key))
        roles = {image["image_index"]: image["role"] for image in manifest}
        transcripts = {image.image_index: image.text for image in plan.image_text}
        if len(transcripts) != len(plan.image_text) or any(index not in roles for index in transcripts):
            raise ValueError("Invalid image transcript index")
        for item in plan.items:
            if manifest and not evidence.strip() and not item.image_evidence:
                raise ValueError("Image-only requirements need visible evidence")
            for quote in item.image_evidence:
                if (quote.image_index not in transcripts or quote.quote not in transcripts[quote.image_index]
                        or (roles[quote.image_index] == "reference" and not plan.uses_reference)):
                    raise ValueError("Invalid visible image evidence")
            sku = item.query.exact_sku
            if sku and not self._contains_sku(sku, evidence) and not any(
                    self._contains_sku(sku, quote.quote) and self._contains_sku(sku, transcripts[quote.image_index])
                    for quote in item.image_evidence):
                raise ValueError("SKU is absent from supplied evidence")

    def interpret(self, source):
        from app.parsers.catalogue_context import prompt_catalogue_context
        payload = {key: source.get(key) for key in
                   ("message", "quoted_customer_text", "reference_requirements", "reference_customer_text",
                    "reference_messages", "reference_clarification_questions", "catalogue_context")}
        message = " ".join(str(payload.get(key) or "") for key in payload if key != "catalogue_context")
        payload["catalogue_context"] = prompt_catalogue_context(source.get("catalogue_context") or {}, message)
        with tempfile.TemporaryDirectory(prefix="quotation-telegram-") as directory:
            schema, output = Path(directory) / "schema.json", Path(directory) / "result.json"
            schema.write_text(json.dumps(self.schema), encoding="utf-8")
            command = [self.cli_path, "exec", "--model", self.model,
                "-c", f'model_reasoning_effort="{self.reasoning_effort}"',
                "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
                "-c", "features.shell_tool=false", "--sandbox", "read-only", "--skip-git-repo-check",
                "--ephemeral", "--ignore-user-config", "--ignore-rules", "--json",
                "--output-schema", str(schema), "--output-last-message", str(output), "--color", "never", "-"]
            try:
                payload["reference_requirements"] = self._reference_requirements(source)
                image_arguments, payload["images"] = self._stage_images(source, directory)
                command[-1:-1] = image_arguments
                result = run_model_command(self.model, 'TelegramParsing', command, input=self.prompt + "\nUNTRUSTED TELEGRAM DATA:\n" +
                    json.dumps(payload, ensure_ascii=False), text=True, encoding="utf-8", capture_output=True,
                    timeout=self.timeout_seconds, cwd=directory, env=CodexEnquiryParser._cli_environment())
                if result.returncode or not output.is_file():
                    raise ValueError()
                for line in result.stdout.splitlines():
                    event = json.loads(line)
                    if event.get("item", {}).get("type") in {"command_execution", "mcp_tool_call", "web_search", "file_change"}:
                        raise ValueError()
                plan = TelegramPlan.model_validate_json(output.read_text(encoding="utf-8"))
                if (plan.intent == "request") != bool(plan.items):
                    raise ValueError()
                self._validate_evidence(plan, {**source, "reference_requirements": payload["reference_requirements"]}, payload["images"])
            except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, Image.DecompressionBombError):
                raise ValueError("อ่านคำขอไม่สำเร็จ กรุณาตรวจ Codex CLI และลองส่งข้อความใหม่") from None
        requirements = [CodexEnquiryParser._requirements(item).model_dump(mode="json") for item in plan.items]
        return {"intent": plan.intent, "uses_reference": plan.uses_reference, "requirements": requirements, "ai_contract": {
            "model": self.model, "reasoning_effort": self.reasoning_effort, "parser_version": self.parser_version,
            "prompt_sha256": hashlib.sha256(self.prompt.encode()).hexdigest(),
            "schema_sha256": hashlib.sha256(json.dumps(self.schema, sort_keys=True).encode()).hexdigest()}}
