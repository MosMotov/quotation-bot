from io import BytesIO
from unittest.mock import MagicMock

import pytest
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader
from PIL import Image

from app.services import datasheet_capture as capture


def test_pdf_preserves_page_evidence():
    output = BytesIO()
    pdf = canvas.Canvas(output)
    pdf.drawString(30, 700, "Printer X100")
    pdf.showPage()
    pdf.drawString(30, 700, "Recommended monthly volume: 5000 pages")
    pdf.save()
    sections = capture.extract_sections(output.getvalue(), "application/pdf")
    assert [row["page_number"] for row in sections] == [1, 2]
    assert "Printer X100" in sections[0]["text"]
    assert "5000 pages" in sections[1]["text"]


def test_image_only_pdf_requires_ocr():
    output = BytesIO()
    pdf = canvas.Canvas(output)
    pdf.rect(10, 10, 50, 50)
    pdf.showPage()
    pdf.save()
    with pytest.raises(ValueError, match="OCR_REQUIRED"):
        capture.extract_sections(output.getvalue(), "application/pdf")


def mixed_pdf():
    output = BytesIO()
    pdf = canvas.Canvas(output)
    pdf.drawString(30, 700, "Printer X100")
    pdf.showPage()
    pdf.drawString(30, 700, "Specifications")
    pdf.drawImage(ImageReader(Image.new("RGB", (100, 100), "white")), 30, 500, 100, 100)
    pdf.save()
    return output.getvalue()


def test_mixed_pdf_does_not_silently_skip_image_specs():
    with pytest.raises(ValueError, match="OCR_REQUIRED: PDF page 2"):
        capture.extract_sections(mixed_pdf(), "application/pdf")
    ocr = MagicMock()
    ocr.read_page.return_value = "Printer X100: Recommended monthly volume 5000 pages"
    sections = capture.extract_sections(mixed_pdf(), "application/pdf", ocr=ocr)
    transcribed = [row for row in sections if row.get("heading", "").startswith("OCR transcription")]
    assert len(transcribed) == 1 and transcribed[0]["page_number"] == 2
    assert "5000" in transcribed[0]["text"]
    assert any("Specifications" in row["text"] for row in sections)
    assert ocr.read_page.call_count == 1
    assert 0 < ocr.read_page.call_args.kwargs["timeout"] <= 30


def test_failed_ocr_does_not_publish_partial_document():
    ocr = MagicMock()
    ocr.read_page.side_effect = TimeoutError("OCR timeout")
    with pytest.raises(TimeoutError, match="OCR timeout"):
        capture.extract_sections(mixed_pdf(), "application/pdf", ocr=ocr)


def test_empty_ocr_does_not_hide_an_unreadable_image_page():
    ocr = MagicMock()
    ocr.read_page.return_value = ""
    with pytest.raises(ValueError, match="OCR_UNREADABLE: PDF page 2"):
        capture.extract_sections(mixed_pdf(), "application/pdf", ocr=ocr)


def test_html_preserves_table_rows_and_removes_navigation():
    html = b'<title>X100</title><nav>Shop</nav><script>bad()</script><table><tr><th>Model</th><th>Volume</th></tr><tr><td>X100</td><td>5000 pages</td></tr></table>'
    sections = capture.extract_sections(html, "text/html")
    assert "X100 | 5000 pages" in sections[0]["text"]
    assert "Shop" not in sections[0]["text"] and "bad()" not in sections[0]["text"]


def mock_download(monkeypatch, body=b"<html>Printer X100</html>", headers=None, status=200):
    sock, conn = MagicMock(), MagicMock()
    response = conn.getresponse.return_value
    response.status = status
    headers = {"Content-Type": "text/html", **(headers or {})}
    response.getheader.side_effect = headers.get
    response.read.side_effect = BytesIO(body).read
    monkeypatch.setattr(capture.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("8.8.8.8", 80))])
    monkeypatch.setattr(capture.socket, "socket", lambda *a: sock)
    monkeypatch.setattr(capture.http.client, "HTTPConnection", lambda *a, **k: conn)
    return sock, conn


def test_download_connects_to_validated_address(monkeypatch):
    sock, conn = mock_download(monkeypatch)
    result = capture.fetch_document("http://example.com/spec?q=1")
    assert result["media_type"] == "text/html"
    sock.connect.assert_called_once_with(("8.8.8.8", 80))
    assert conn.request.call_args.args[:2] == ("GET", "/spec?q=1")
    conn.close.assert_called_once()


def test_redirect_to_private_network_is_rejected(monkeypatch):
    mock_download(monkeypatch, headers={"Location": "http://127.0.0.1/private"}, status=302)
    with pytest.raises(ValueError, match="not public"):
        capture.fetch_document("http://example.com/spec")


def test_https_preserves_pinned_address_and_hostname_verification(monkeypatch):
    sock, _ = mock_download(monkeypatch)
    context = MagicMock()
    context.wrap_socket.return_value = sock
    constructor = MagicMock(return_value=context)
    monkeypatch.setattr(capture, "SSLContext", constructor)
    capture.fetch_document("https://example.com/spec")
    constructor.assert_called_once_with(capture.ssl.PROTOCOL_TLS_CLIENT)
    context.wrap_socket.assert_called_once_with(sock, server_hostname="example.com")
    sock.connect.assert_called_once_with(("8.8.8.8", 80))


def test_https_certificate_failure_is_not_retried_without_verification(monkeypatch):
    sock, conn = mock_download(monkeypatch)
    context = MagicMock()
    context.wrap_socket.side_effect = capture.ssl.SSLCertVerificationError("untrusted certificate")
    monkeypatch.setattr(capture, "SSLContext", lambda protocol: context)
    with pytest.raises(capture.ssl.SSLCertVerificationError):
        capture.fetch_document("https://example.com/spec")
    context.wrap_socket.assert_called_once()
    conn.request.assert_not_called()
    sock.close.assert_called_once()


def test_native_tls_context_requires_valid_certificate_and_hostname():
    context = capture.SSLContext(capture.ssl.PROTOCOL_TLS_CLIENT)
    assert context.verify_mode == capture.ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_private_dns_answer_is_rejected_before_connection(monkeypatch):
    sock, _ = mock_download(monkeypatch)
    monkeypatch.setattr(capture.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("10.0.0.1", 80))])
    with pytest.raises(ValueError, match="private address"):
        capture.fetch_document("http://example.com/spec")
    sock.connect.assert_not_called()


@pytest.mark.parametrize("headers", [{}, {"Content-Length": "1000"}])
def test_download_limit_with_or_without_content_length(monkeypatch, headers):
    mock_download(monkeypatch, body=b"x" * 1000, headers=headers)
    with pytest.raises(ValueError, match="download limit"):
        capture.fetch_document("http://example.com/spec", max_bytes=100)


def test_unexpected_compression_rejected(monkeypatch):
    mock_download(monkeypatch, headers={"Content-Encoding": "gzip"})
    with pytest.raises(ValueError, match="content encoding"):
        capture.fetch_document("http://example.com/spec")


def test_capture_stores_final_url_without_assuming_manufacturer(monkeypatch, tmp_path):
    from app.services.product_knowledge import ProductKnowledgeService

    monkeypatch.setattr(capture, "fetch_document", lambda url: {
        "url": "https://example.com/final", "content": b"<p>X100: 5000 pages</p>",
        "media_type": "text/html"})
    service = ProductKnowledgeService(None, None, tmp_path)
    service.store_document = MagicMock(return_value=42)
    assert service.capture_document("https://example.com/start") == 42
    args = service.store_document.call_args
    assert args.args[0] == "https://example.com/final"
    assert args.args[3][0]["text"] == "X100: 5000 pages"
    assert args.kwargs["source_kind"] == "unclassified"
