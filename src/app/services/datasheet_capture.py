"""Bounded public document downloads with pinned public IP connections."""
import http.client
import ipaddress
import socket
import ssl
import time
from contextlib import closing
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from truststore import SSLContext

from app.services.public_web import public_url

MAX_BYTES = 20_000_000


def fetch_document(url, *, timeout=30, max_bytes=MAX_BYTES):
    deadline = time.monotonic() + timeout
    for _ in range(6):
        if not public_url(url):
            raise ValueError("Document URL is not public")
        parsed = urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(address[4][0]).is_global for address in addresses):
            raise ValueError("Document destination resolves to a private address")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Document download deadline exceeded")
        family, socktype, proto, _, address = addresses[0]
        sock = socket.socket(family, socktype, proto)
        conn = http.client.HTTPConnection(parsed.hostname, port, timeout=remaining)
        try:
            sock.settimeout(remaining)
            sock.connect(address)
            if parsed.scheme == "https":
                sock = SSLContext(ssl.PROTOCOL_TLS_CLIENT).wrap_socket(sock, server_hostname=parsed.hostname)
            conn.sock = sock
            target = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
            conn.request("GET", target, headers={"Accept": "application/pdf,text/html", "Accept-Encoding": "identity",
                "User-Agent": "QuotationKnowledge/1.0"})
            response = conn.getresponse()
            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location")
                if not location:
                    raise ValueError("Document redirect has no destination")
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise ValueError(f"Document returned HTTP {response.status}")
            if (response.getheader("Content-Encoding") or "identity").lower() != "identity":
                raise ValueError("Unsupported document content encoding")
            media_type = (response.getheader("Content-Type") or "").partition(";")[0].lower().strip()
            if media_type not in {"application/pdf", "text/html", "application/octet-stream"}:
                raise ValueError("Unsupported document content type")
            declared = response.getheader("Content-Length")
            if declared and int(declared) > max_bytes:
                raise ValueError("Document exceeds download limit")
            chunks, size = [], 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Document download deadline exceeded")
                sock.settimeout(remaining)
                chunk = response.read(min(65536, max_bytes + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError("Document exceeds download limit")
            content = b"".join(chunks)
            if content.startswith(b"%PDF-"):
                media_type = "application/pdf"
            if media_type not in {"application/pdf", "text/html"} or not content:
                raise ValueError("Document is empty or unsupported")
            return {"url": url, "content": content, "media_type": media_type}
        finally:
            conn.close()
            sock.close()
    raise ValueError("Too many document redirects")


def extract_sections(content, media_type, *, ocr=None):
    if not content or len(content) > MAX_BYTES:
        raise ValueError("Document must contain between 1 byte and 20 MB")
    if media_type == "application/pdf":
        import pypdfium2 as pdfium
        sections = []
        deadline = time.monotonic() + 120
        ocr_pages = 0
        with closing(pdfium.PdfDocument(content)) as document:
            if len(document) > 300:
                raise ValueError("PDF exceeds 300-page extraction limit")
            total = 0
            for index in range(len(document)):
                with closing(document[index]) as page:
                    with closing(page.get_textpage()) as textpage:
                        text = textpage.get_text_bounded()
                    # Images may contain specifications even when a page has a text header.
                    has_images = any(page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE], max_depth=20))
                    if has_images or not text.strip():
                        if ocr is None:
                            raise ValueError(f"OCR_REQUIRED: PDF page {index + 1} requires image transcription")
                        ocr_pages += 1
                        if ocr_pages > 50:
                            raise ValueError("PDF exceeds 50-page OCR limit")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("Document OCR deadline exceeded")
                        width, height = page.get_size()
                        if width <= 0 or height <= 0:
                            raise ValueError("PDF has invalid page dimensions")
                        scale = min(3, (12_000_000 / (width * height)) ** 0.5, 6000 / max(width, height))
                        with closing(page.render(scale=scale)) as bitmap:
                            with bitmap.to_pil() as image:
                                transcription = ocr.read_page(image, timeout=min(30, remaining))
                        if has_images and not transcription.strip():
                            raise ValueError(f"OCR_UNREADABLE: PDF page {index + 1} has images but no readable transcription")
                        total += len(transcription)
                        if transcription:
                            sections.append({"text": transcription, "page_number": index + 1,
                                             "heading": "OCR transcription — verify against original page"})
                total += len(text)
                if total > 2_000_000:
                    raise ValueError("PDF text exceeds extraction limit")
                if text.strip():
                    sections.append({"text": text, "page_number": index + 1})
        if not sections:
            raise ValueError("OCR_REQUIRED: PDF has no readable text")
        return sections
    if media_type != "text/html":
        raise ValueError("Unsupported document format")
    soup = BeautifulSoup(content, "html.parser")
    for node in soup.select("script,style,noscript,nav,footer"):
        node.decompose()
    sections, total = [], 0
    # Preserve table rows as lines; product associations still require evidence review.
    for table in reversed(soup.select("table")):
        table.replace_with("\n" + "\n".join(" | ".join(cell.get_text(" ", strip=True)
            for cell in row.select("th,td")) for row in table.select("tr")) + "\n")
    text = soup.get_text("\n", strip=True)
    for offset in range(0, len(text), 24000):
        part = text[offset:offset + 24000]
        total += len(part)
        if total > 2_000_000:
            raise ValueError("HTML text exceeds extraction limit")
        if part.strip():
            sections.append({"text": part, "heading": soup.title.get_text() if soup.title else None})
    if not sections:
        raise ValueError("Document has no readable content")
    return sections
