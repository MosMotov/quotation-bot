import json
import subprocess

import pytest


def _classifier_api():
    from app.domain.enums import EmailClassification
    from app.parsers.codex_email_classifier import (
        CodexEmailClassificationError,
        CodexEnquiryClassifier,
    )

    return EmailClassification, CodexEmailClassificationError, CodexEnquiryClassifier


@pytest.mark.parametrize(
    "verdict", ["ENQUIRY", "NOT_ENQUIRY", "UNCERTAIN"]
)
def test_classifier_uses_luna_low_and_returns_schema_validated_verdict(
    monkeypatch, verdict
):
    EmailClassification, _, CodexEnquiryClassifier = _classifier_api()
    email = {"from": "fixture-31722a45d3a3@example.invalid", "subject": "ขอใบเสนอราคา", "body": "ต้องการ 4 เครื่อง"}
    response = json.dumps({"verdict": verdict, "reason": "Asks for product pricing."})
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout=response, stderr="")

    monkeypatch.setenv("CODEX_HOME", "C:/Users/test/.codex")
    monkeypatch.setattr("app.parsers.codex_email_classifier.subprocess.run", run)

    result = CodexEnquiryClassifier(cli_path="codex").classify(email)

    assert result.verdict == EmailClassification(verdict)
    assert result.reason == "Asks for product pricing."
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[:2] == ["codex", "exec"]
    assert args[args.index("--model") + 1] == "gpt-6-luna"
    assert args[args.index("-c") + 1] == "model_reasoning_effort=low"
    assert "--output-schema" in args
    assert kwargs["encoding"] == "utf-8"
    assert "ต้องการ 4 เครื่อง" in kwargs["input"]
    assert kwargs["env"]["CODEX_HOME"] == "C:/Users/test/.codex"


def test_empty_email_is_classified_as_uncertain_by_codex(monkeypatch):
    EmailClassification, _, CodexEnquiryClassifier = _classifier_api()
    response = json.dumps(
        {"verdict": "UNCERTAIN", "reason": "There is no readable request."}
    )
    calls = []

    def run(args, **kwargs):
        calls.append(kwargs["input"])
        return subprocess.CompletedProcess(args, 0, stdout=response, stderr="")

    monkeypatch.setattr("app.parsers.codex_email_classifier.subprocess.run", run)

    result = CodexEnquiryClassifier().classify(
        {"from": None, "subject": "", "body": "  "}
    )

    assert result.verdict == EmailClassification.UNCERTAIN
    assert len(calls) == 1
    assert '"body": ""' in calls[0]


@pytest.mark.parametrize(
    "stdout",
    [
        "not json",
        '{"verdict":"MAYBE","reason":"unclear"}',
        json.dumps({"verdict": "ENQUIRY", "reason": "x" * 501}),
    ],
)
def test_classifier_rejects_invalid_cli_output(monkeypatch, stdout):
    _, CodexEmailClassificationError, CodexEnquiryClassifier = _classifier_api()
    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

    monkeypatch.setattr("app.parsers.codex_email_classifier.subprocess.run", run)

    with pytest.raises(CodexEmailClassificationError):
        CodexEnquiryClassifier().classify(
            {"from": "fixture-31722a45d3a3@example.invalid", "subject": "RFQ", "body": "Please quote."}
        )


def test_classifier_cli_failure_is_retryable(monkeypatch):
    _, CodexEmailClassificationError, CodexEnquiryClassifier = _classifier_api()
    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="not signed in")

    monkeypatch.setattr("app.parsers.codex_email_classifier.subprocess.run", run)

    with pytest.raises(CodexEmailClassificationError, match="Codex"):
        CodexEnquiryClassifier().classify(
            {"from": "fixture-31722a45d3a3@example.invalid", "subject": "RFQ", "body": "Please quote."}
        )


def test_classifier_timeout_is_retryable(monkeypatch):
    _, CodexEmailClassificationError, CodexEnquiryClassifier = _classifier_api()
    def run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, timeout=120)

    monkeypatch.setattr("app.parsers.codex_email_classifier.subprocess.run", run)

    with pytest.raises(CodexEmailClassificationError, match="timed out"):
        CodexEnquiryClassifier().classify(
            {"from": "fixture-31722a45d3a3@example.invalid", "subject": "RFQ", "body": "Please quote."}
        )
