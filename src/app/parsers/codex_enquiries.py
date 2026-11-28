from __future__ import annotations

import json
import hashlib
import logging
import os
import subprocess
import tempfile
from decimal import Decimal
from importlib.resources import as_file, files
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.domain.enums import RequestType
from app.domain.catalogue_contract import normalize_requirements
from app.domain.schemas import RequirementSet
from app.enquiry_ai import ENQUIRY_MODEL, ENQUIRY_REASONING_EFFORT, ENQUIRY_PROMPT_VERSION
from app.parsers.email_images import stage_email_images
from app.parsers.model_usage import run_model_command

logger = logging.getLogger(__name__)


class _ExtraConstraint(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    requirement: str
    details: str


class _Query(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_type: RequestType
    quantity: int | None = Field(ge=1)
    exact_sku: str | None
    category: str | None
    installed_ram_gb_min: int | None = Field(ge=0)
    ssd_gb_min: int | None = Field(ge=0)
    os_edition: str | None
    included_warranty_years_min: int | None = Field(ge=0)
    cpu_family: str | None
    brand: str | None
    screen_size_inches: Decimal | None = Field(gt=0)
    budget: Decimal | None = Field(gt=0)
    extra_constraints: list[_ExtraConstraint]


class _Response(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: _Query
    clarification_questions: list[str]


class _BatchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[_Response] = Field(min_length=1)


class CodexEnquiryError(ValueError):
    pass


class CodexEnquiryParser:
    parser_type = "CODEX_CLI_QUERY"
    parser_version = "4"
    prompt_version = ENQUIRY_PROMPT_VERSION
    requires_catalogue_context = True

    def __init__(self, cli_path: str = "codex", timeout_seconds: int = 120, *,
                 model=ENQUIRY_MODEL, reasoning_effort=ENQUIRY_REASONING_EFFORT) -> None:
        if not model or any(character.isspace() for character in model):
            raise ValueError("An explicit enquiry model is required")
        if reasoning_effort not in {"low", "medium", "high", "xhigh"}:
            raise ValueError("Invalid enquiry reasoning effort")
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.cli_path = cli_path
        self.timeout_seconds = timeout_seconds
        prompt_resource = files("app").joinpath("prompts", "email_to_query.md")
        self.prompt_template = prompt_resource.read_text(encoding="utf-8")
        self.output_schema = files("app").joinpath("prompts", "email_query_schema.json")

    def contract(self, *, batch=True):
        schema = files("app").joinpath("prompts", "email_batch_schema.json") if batch else self.output_schema
        return {"model": self.model, "reasoning_effort": self.reasoning_effort,
                "parser_version": self.parser_version, "prompt_version": self.prompt_version,
                "prompt_sha256": hashlib.sha256(self.prompt_template.encode("utf-8")).hexdigest(),
                "schema_sha256": hashlib.sha256(schema.read_bytes()).hexdigest()}

    def parse(self, enquiry: dict[str, Any]) -> RequirementSet:
        return self._parse(enquiry, batch=False)[0]

    def parse_many(self, enquiry: dict[str, Any]) -> list[RequirementSet]:
        return self._parse(enquiry, batch=True)

    def _parse(self, enquiry, *, batch):
        from app.parsers.catalogue_context import prompt_catalogue_context
        catalogue_context = json.dumps(
            prompt_catalogue_context(enquiry.get("catalogue_context") or {},
                str(enquiry.get("subject") or "") + " " + str(enquiry.get("body") or "")), ensure_ascii=False
        )
        email = json.dumps(
            {
                "from": enquiry.get("from"),
                "subject": enquiry.get("subject"),
                "body": enquiry.get("body") or "",
            },
            ensure_ascii=False,
        )
        prompt = (
            f"{self.prompt_template}\n\n"
            f"Current database catalogue options (JSON data):\n{catalogue_context}\n\n"
            f"Email to analyze (JSON data):\n{email}"
        )
        schema_resource = (
            files("app").joinpath("prompts", "email_batch_schema.json")
            if batch
            else self.output_schema
        )
        if not batch:
            prompt += "\nSingle-item compatibility mode: return one query and clarification_questions."
        try:
            with tempfile.TemporaryDirectory(prefix="quotation-codex-") as cwd:
                image_arguments = stage_email_images(enquiry, cwd)
                with as_file(schema_resource) as output_schema:
                    result = run_model_command(self.model, 'EnquiryParsing',
                        [
                            self.cli_path,
                            "exec",
                            "--sandbox",
                            "read-only",
                            "--skip-git-repo-check",
                            "--ephemeral",
                            "--ignore-user-config",
                            "--ignore-rules",
                            "--model",
                            self.model,
                            "-c",
                            "model_reasoning_effort=" + json.dumps(self.reasoning_effort),
                            "--output-schema",
                            str(output_schema),
                            "--color",
                            "never",
                            *image_arguments,
                            "-",
                        ],
                        input=prompt,
                        text=True,
                        encoding="utf-8",
                        capture_output=True,
                        check=False,
                        timeout=self.timeout_seconds,
                        cwd=cwd,
                        env=self._cli_environment(),
                    )
        except FileNotFoundError:
            raise CodexEnquiryError(
                "Codex CLI was not found. Configure CODEX_CLI_PATH and retry."
            ) from None
        except subprocess.TimeoutExpired:
            raise CodexEnquiryError(
                "Codex analysis timed out. The email is still pending; retry it."
            ) from None
        except OSError:
            raise CodexEnquiryError(
                "Codex CLI could not start. Check its installation and sign-in."
            ) from None

        if result.returncode:
            logger.warning(
                "Codex email analysis failed with exit code %s", result.returncode
            )
            raise CodexEnquiryError(
                "Codex could not analyze this email. Check CLI sign-in and retry."
            )
        try:
            response = (_BatchResponse if batch else _Response).model_validate_json(
                result.stdout
            )
        except ValidationError:
            logger.warning("Codex returned an invalid email query plan")
            raise CodexEnquiryError(
                "Codex returned an invalid query. The email is still pending; retry it."
            ) from None

        requirements = []
        for item in (response.items if batch else [response]):
            parsed = normalize_requirements(self._requirements(item), enquiry.get("catalogue_context", {}))
            parsed.raw_extraction["ai_contract"] = self.contract(batch=batch)
            requirements.append(parsed)
        return requirements

    @staticmethod
    def _requirements(response):
        query = response.query
        query_values = query.model_dump(mode="json")
        query_values["extra_constraints"] = {
            item["requirement"]: item["details"]
            for item in query_values["extra_constraints"]
        }
        return RequirementSet(
            **query_values,
            raw_extraction={
                "query": query_values,
                "clarification_questions": response.clarification_questions,
            },
        )

    @staticmethod
    def _cli_environment() -> dict[str, str]:
        allowed = (
            "PATH",
            "PATHEXT",
            "SYSTEMROOT",
            "WINDIR",
            "USERPROFILE",
            "HOMEDRIVE",
            "HOMEPATH",
            "HOME",
            "APPDATA",
            "LOCALAPPDATA",
            "TEMP",
            "TMP",
            "CODEX_HOME",
        )
        return {key: os.environ[key] for key in allowed if key in os.environ}
