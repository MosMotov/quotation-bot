import base64
import hashlib
import json
import subprocess
from pathlib import Path
from PIL import Image
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.clock import FixedTrialClock
from app.domain.enums import EmailClassification, EmailStatus, RequestType
from app.domain.schemas import EmailClassificationResult, RequirementSet
from app.email.gmail import GmailHttpProvider
from app.jobs.email_classification import EmailClassificationJobHandler
from app.parsers.codex_email_classifier import CodexEnquiryClassifier
from app.parsers.codex_enquiries import CodexEnquiryParser
from app.parsers.email_images import stage_email_images


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jF8sAAAAASUVORK5CYII=")


def image(tmp_path):
    path = tmp_path / "customer,image.png"
    path.write_bytes(PNG)
    return {"stored_path": str(path), "filename": path.name, "mime_type": "image/png",
            "sha256": hashlib.sha256(PNG).hexdigest()}


@pytest.mark.parametrize("mode", ["classification", "query"])
def test_images_are_passed_to_both_cli_analysis_steps(tmp_path, monkeypatch, mode):
    attachment = image(tmp_path)
    calls = []
    def run(args, **kwargs):
        staged = Path(args[args.index("--image") + 1])
        assert staged.is_absolute()
        assert staged.read_bytes() == PNG
        assert "," not in staged.name
        calls.append(staged)
        if mode == "classification":
            result = {"verdict": "ENQUIRY", "reason": "Image contains a quotation request."}
        else:
            query = RequirementSet(request_type=RequestType.EXACT_SKU, quantity=2,
                                   exact_sku="ABC-123").model_dump(mode="json", exclude={"raw_extraction", "preferences"})
            query["extra_constraints"] = []
            result = {"query": query, "clarification_questions": []}
        return subprocess.CompletedProcess(args, 0, json.dumps(result), "")
    monkeypatch.setattr(subprocess, "run", run)
    email = {"body": "", "image_attachments": [attachment]}
    if mode == "classification":
        assert CodexEnquiryClassifier().classify(email).verdict == EmailClassification.ENQUIRY
    else:
        result = CodexEnquiryParser().parse(email)
        assert result.exact_sku == "ABC-123"
        assert result.quantity == 2
    assert len(calls) == 1
    assert not calls[0].exists()


def test_image_only_email_is_not_overridden_to_uncertain(tmp_path):
    attachment = SimpleNamespace(**image(tmp_path))
    email = SimpleNamespace(body_text="", body_html=None, from_address="buyer@example.com",
        subject="Quote attached", enquiry_classification=None, classification_model=None,
        status=EmailStatus.NEW)
    session = MagicMock()
    session.__enter__.return_value = session
    session.get.return_value = email
    session.scalars.return_value.all.return_value = [attachment]
    factory = MagicMock(return_value=session)
    factory.begin.return_value = session
    classifier = MagicMock()
    classifier.model = "gpt-6-luna"
    classifier.classify.return_value = EmailClassificationResult(verdict="ENQUIRY", reason="Image enquiry")
    workflow = MagicMock()
    workflow._html_to_text.return_value = ""
    EmailClassificationJobHandler(factory=factory, clock=FixedTrialClock(),
                                  classifier=classifier, workflow=workflow)({"email_id": 1})
    assert classifier.classify.call_args.args[0]["image_attachments"][0]["stored_path"] == attachment.stored_path
    assert email.enquiry_classification == EmailClassification.ENQUIRY
    workflow.notify_email.assert_called_once_with(1)


def test_gmail_preserves_inline_image_without_filename():
    provider = GmailHttpProvider(client_id="test", client_secret="test", refresh_token="test")
    attachments = []
    provider._walk_parts("mail", {"mimeType": "image/png", "body": {
        "data": base64.urlsafe_b64encode(PNG).decode(),
    }}, {"text/plain": [], "text/html": []}, attachments)
    assert attachments[0].filename == "inline-image-1"
    assert attachments[0].content == PNG


def test_corrupt_changed_and_excessive_images_fail_before_cli(tmp_path):
    attachment = image(tmp_path)
    with pytest.raises(ValueError, match="more than 10"):
        stage_email_images({"image_attachments": [attachment] * 11}, tmp_path)
    Path(attachment["stored_path"]).write_bytes(b"not an image")
    with pytest.raises(ValueError, match="checksum"):
        stage_email_images({"image_attachments": [attachment]}, tmp_path)
    attachment.pop("sha256")
    with pytest.raises(ValueError, match="Unsupported"):
        stage_email_images({"image_attachments": [attachment]}, tmp_path)


def test_gif_frames_are_converted_to_png_without_changing_source(tmp_path):
    source = tmp_path / "request.gif"
    frames = [Image.new("RGB", (4, 4), color) for color in ("red", "blue")]
    frames[0].save(source, save_all=True, append_images=frames[1:])
    original = source.read_bytes()
    attachment = {"stored_path": str(source), "sha256": hashlib.sha256(original).hexdigest()}
    args = stage_email_images({"image_attachments": [attachment]}, tmp_path)
    assert len(args) == 4
    for path, color in zip(args[1::2], ((255, 0, 0), (0, 0, 255))):
        with Image.open(path) as converted:
            assert converted.format == "PNG"
            assert converted.getpixel((0, 0))[:3] == color
    assert source.read_bytes() == original


def test_gif_cannot_exceed_analysis_frame_limit(tmp_path):
    source = tmp_path / "animated.gif"
    frames = [Image.new("RGB", (2, 2), (i * 20, 0, 0)) for i in range(11)]
    frames[0].save(source, save_all=True, append_images=frames[1:])
    with pytest.raises(ValueError, match="more than 10 image frames"):
        stage_email_images({"image_attachments": [{"stored_path": str(source)}]}, tmp_path)


def test_identical_images_are_staged_once(tmp_path):
    attachment = image(tmp_path)
    args = stage_email_images({"image_attachments": [attachment, attachment]}, tmp_path)
    assert len(args) == 2
