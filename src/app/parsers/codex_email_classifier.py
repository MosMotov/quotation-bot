from __future__ import annotations

import json
import logging
import subprocess
import tempfile
from importlib.resources import as_file, files

from pydantic import ValidationError

from app.domain.schemas import EmailClassificationResult
from app.parsers.codex_enquiries import CodexEnquiryParser
from app.parsers.email_images import stage_email_images

logger = logging.getLogger(__name__)


class CodexEmailClassificationError(ValueError):
    pass


class CodexEnquiryClassifier:
    model = "gpt-6-luna"
    reasoning_effort = "low"

    def __init__(self, cli_path: str = "codex", timeout_seconds: int = 120) -> None:
        self.cli_path = cli_path
        self.timeout_seconds = timeout_seconds
        prompt_resource = files("app").joinpath("prompts", "email_classification.md")
        self.prompt_template = prompt_resource.read_text(encoding="utf-8")
        self.output_schema = files("app").joinpath(
            "prompts", "email_classification_schema.json"
        )

    def classify(self, email: dict) -> EmailClassificationResult:
        body = " ".join((email.get("body") or "").split())
        prompt = (
            f"{self.prompt_template}\n\n"
            "Email to classify (JSON data):\n"
            + json.dumps(
                {
                    "from": email.get("from"),
                    "subject": email.get("subject"),
                    "body": body,
                },
                ensure_ascii=False,
            )
        )
        try:
            with tempfile.TemporaryDirectory(prefix="quotation-codex-classifier-") as cwd:
                image_arguments = stage_email_images(email, cwd)
                with as_file(self.output_schema) as output_schema:
                    result = subprocess.run(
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
                            f"model_reasoning_effort={self.reasoning_effort}",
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
                        env=CodexEnquiryParser._cli_environment(),
                    )
        except FileNotFoundError:
            raise CodexEmailClassificationError(
                "Codex CLI was not found. Configure CODEX_CLI_PATH and retry."
            ) from None
        except subprocess.TimeoutExpired:
            raise CodexEmailClassificationError(
                "Codex email classification timed out; the email remains pending."
            ) from None
        except OSError:
            raise CodexEmailClassificationError(
                "Codex CLI could not start. Check its installation and sign-in."
            ) from None

        if result.returncode:
            logger.warning(
                "Codex email classification failed with exit code %s",
                result.returncode,
            )
            raise CodexEmailClassificationError(
                "Codex could not classify this email. Check CLI sign-in and retry."
            )
        try:
            return EmailClassificationResult.model_validate_json(result.stdout)
        except ValidationError:
            logger.warning("Codex returned an invalid email classification")
            raise CodexEmailClassificationError(
                "Codex returned an invalid classification; the email remains pending."
            ) from None
