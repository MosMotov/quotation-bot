from __future__ import annotations

import json
import os
import sqlite3
import time
import hmac
from datetime import datetime, timezone
from uuid import uuid4
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel
from app.domain.peak import PeakQuotationRequest, tax_totals
from app.services.peak import peak_signature
from mock_quotation.documents import quotation_html, quotation_pdf
from app.ops.logging import configure_service_logging

configure_service_logging("mock-quotation")


class FailureModeInput(BaseModel):
    mode: Literal[
        "NORMAL",
        "TIMEOUT_BEFORE_SAVE",
        "SAVE_THEN_TIMEOUT",
        "HTTP_500",
        "DELAY_10_SECONDS",
    ]


class CustomerInput(BaseModel):
    name: str


class QuoteItemInput(BaseModel):
    sku: str
    description: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal


class CreateQuotationInput(BaseModel):
    idempotency_key: str
    request_id: str
    version: int
    customer: CustomerInput
    items: list[QuoteItemInput]


class MockStore:
    def __init__(self) -> None:
        self.path = Path(os.getenv("MOCK_QUOTATION_DB", "/tmp/mock-quotation.sqlite3"))
        self.failure_mode = "NORMAL"

    def configure(self, path: Path) -> None:
        self.path = path
        self.failure_mode = "NORMAL"
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute(
            "CREATE TABLE IF NOT EXISTS quotations (external_id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE, payload TEXT NOT NULL)"
        )
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection, connection:
            pass

    def get_by_key(self, key: str) -> dict[str, Any] | None:
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT external_id, idempotency_key, payload FROM quotations WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
        return self._result(row) if row else None

    def get(self, external_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT external_id, idempotency_key, payload FROM quotations WHERE external_id = ?",
                (external_id,),
            ).fetchone()
        return self._result(row) if row else None

    def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        key = ("PEAK:" + payload["peakQuotations"]["quotations"][0]["reference"]
               if "peakQuotations" in payload else payload["idempotency_key"])
        existing = self.get_by_key(key)
        if existing:
            return existing
        with closing(self._connect()) as connection, connection:
            number = (
                connection.execute("SELECT COUNT(*) FROM quotations").fetchone()[0] + 1
            )
            external_id = str(uuid4()) if "peakQuotations" in payload else f"MQ-{number:06d}"
            connection.execute(
                "INSERT INTO quotations VALUES (?, ?, ?) ON CONFLICT(idempotency_key) DO NOTHING",
                (
                    external_id,
                    key,
                    json.dumps(payload, ensure_ascii=False),
                ),
            )
        return self.get_by_key(key)

    @staticmethod
    def _result(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "external_id": row["external_id"],
            "status": "DRAFT",
            "idempotency_key": row["idempotency_key"],
            "payload": json.loads(row["payload"]),
        }


store = MockStore()
app = FastAPI(title="PEAK API Simulator")
_client_tokens = {}


def _peak_auth(request, *, token_request=False):
    connect_id = "demo-connect-id"
    timestamp = request.headers.get("Time-Stamp", "")
    try:
        parsed = datetime.strptime(timestamp, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        valid_time = abs((datetime.now(timezone.utc) - parsed).total_seconds()) <= 300
    except ValueError:
        valid_time = False
    if not valid_time or not hmac.compare_digest(request.headers.get("Time-Signature", ""), peak_signature(connect_id, timestamp)):
        return "TimeSignature Unauthorized"
    if not token_request:
        token = request.headers.get("Client-Token", "")
        if _client_tokens.get(token, 0) <= time.monotonic():
            return "Client Token Unauthorized"
        if request.headers.get("User-Token") != "demo-user-token":
            return "User Token Unauthorized"
    return None


def _peak_envelope(rows=(), *, code="200", description="PeakQuotations have Completed"):
    return {"PeakQuotations": {"quotations": list(rows), "resCode": code, "resDesc": description}}


def _peak_quote(result):
    quotation = dict(result["payload"]["peakQuotations"]["quotations"][0])
    amount = Decimal("0")
    vat = Decimal("0")
    for row in quotation["products"]:
        line_amount = Decimal(str(row["price"])) * Decimal(str(row["quantity"]))
        discount = row.get("discount", "0")
        reduction = line_amount * Decimal(discount[:-1]) / 100 if discount.endswith("%") else Decimal(discount)
        line_amount -= reduction
        if line_amount < 0:
            raise HTTPException(400, "Discount exceeds line amount")
        line_vat, _ = tax_totals(line_amount, quotation["taxStatus"], row["vatType"])
        vat += line_vat
        amount += line_amount
    discount = quotation.get("discountTotal", "0")
    reduction = amount * Decimal(discount[:-1]) / 100 if discount.endswith("%") else Decimal(discount)
    if reduction > amount:
        raise HTTPException(400, "Document discount exceeds subtotal")
    if reduction:
        amount -= reduction
        vat, _ = tax_totals(amount, quotation["taxStatus"], quotation["products"][0]["vatType"])
    net = amount + vat if quotation["taxStatus"] == 0 else amount
    pre_tax = amount - vat if quotation["taxStatus"] == 1 else amount
    quotation.update(id=result["external_id"], code="DEMO-QT-" + result["external_id"][:8],
                     resCode="200", resDesc="Success", preTaxAmount=float(pre_tax),
                     vatAmount=float(vat), netAmount=float(net))
    base_url = os.getenv("MOCK_PUBLIC_BASE_URL", "http://127.0.0.1:8010").rstrip("/")
    quotation.update(documentLink=f"{base_url}/v1/quotations/{result['external_id']}/document",
                     onlineViewLink=f"{base_url}/v1/quotations/{result['external_id']}/view")
    return quotation


@app.post("/api/v1/ClientToken")
def peak_client_token(request: Request, body: dict):
    error = _peak_auth(request, token_request=True)
    credentials = body.get("peakClientToken", {})
    if error or credentials != {"connectId": "demo-connect-id", "connectKey": "demo-connect-key"}:
        return {"PeakClientToken": {"resCode": "600", "resDesc": error or "API Client Token Validate User Failed"}}
    token = str(uuid4())
    _client_tokens[token] = time.monotonic() + 24 * 60 * 60
    return {"PeakClientToken": {"token": token, "resCode": "200", "resDesc": "Token Authorized"}}


@app.post("/api/v1/Quotations")
def peak_create_quotation(request: Request, body: PeakQuotationRequest):
    error = _peak_auth(request)
    if error:
        return _peak_envelope(code="600", description=error)
    if store.failure_mode == "TIMEOUT_BEFORE_SAVE":
        raise HTTPException(504, "Simulated timeout before save")
    if store.failure_mode == "HTTP_500":
        raise HTTPException(500, "Simulated server error")
    if store.failure_mode == "DELAY_10_SECONDS":
        time.sleep(10)
    payload = body.wire_payload()
    _peak_quote({"payload": payload, "external_id": "validation"})
    result = store.create(payload)
    if store.failure_mode == "SAVE_THEN_TIMEOUT":
        raise HTTPException(504, "Simulated lost response after save")
    return _peak_envelope([_peak_quote(result)])


@app.get("/api/v1/Quotations")
def peak_get_quotation(request: Request, reference: str):
    error = _peak_auth(request)
    if error:
        return _peak_envelope(code="600", description=error)
    result = store.get_by_key("PEAK:" + reference)
    return _peak_envelope([_peak_quote(result)] if result and "peakQuotations" in result["payload"] else [])


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/admin/failure-mode")
def failure_mode(value: FailureModeInput) -> dict[str, str]:
    store.failure_mode = value.mode
    return {"mode": value.mode}


@app.post("/v1/quotations")
def create_quotation(request: CreateQuotationInput) -> dict[str, Any]:
    payload = request.model_dump(mode="json")
    mode = store.failure_mode
    if mode == "TIMEOUT_BEFORE_SAVE":
        raise HTTPException(504, "simulated timeout before save")
    if mode == "HTTP_500":
        raise HTTPException(500, "simulated server error")
    if mode == "DELAY_10_SECONDS":
        time.sleep(10)
    result = store.create(payload)
    if mode == "SAVE_THEN_TIMEOUT":
        raise HTTPException(504, "simulated lost response after save")
    return result


@app.get("/v1/quotations/by-key/{idempotency_key}")
def by_key(idempotency_key: str) -> dict[str, Any]:
    result = store.get_by_key(idempotency_key)
    if not result:
        raise HTTPException(404, "quotation not found")
    return result


@app.get("/v1/quotations/{external_id}")
def by_id(external_id: str) -> dict[str, Any]:
    result = store.get(external_id)
    if not result:
        raise HTTPException(404, "quotation not found")
    return result


@app.get("/v1/quotations/{external_id}/document")
def document(external_id: str) -> Response:
    result = store.get(external_id)
    if not result:
        raise HTTPException(404, "quotation not found")
    return Response(quotation_pdf(_document_html(result)), media_type="application/pdf",
                    headers={"Content-Disposition": 'inline; filename="quotation.pdf"'})


def _document_html(result):
    if "peakQuotations" in result["payload"]:
        return quotation_html(_peak_quote(result))
    return quotation_html({**result["payload"], "external_id": result["external_id"]}, legacy=True)


@app.get("/v1/quotations/{external_id}/view", response_class=HTMLResponse)
def view_document(external_id: str):
    result = store.get(external_id)
    if not result:
        raise HTTPException(404, "quotation not found")
    return _document_html(result)


def _demo_quotation():
    return _peak_quote({"external_id": "preview", "payload": {"peakQuotations": {"quotations": [{
        "issuedDate": "20261005", "dueDate": "20261012", "reference": "MOS-DEMO-QT:V1",
        "contactId": "00000000-0000-0000-0000-000000000001", "taxStatus": 0,
        "remark": "เสนอราคา Notebook สำหรับใช้งานในสำนักงาน\nกำหนดส่งมอบและการรับประกันตามข้อตกลง",
        "products": [{"description": "Business Notebook 14 นิ้ว\nIntel Core Ultra 7 / RAM 32 GB / SSD 512 GB\nWindows 11 Pro / ประกัน 3 ปี",
                      "quantity": 2, "price": 28500, "discount": "0", "vatType": 3},
                     {"description": "USB-C Docking Station\nรองรับ HDMI, LAN และ Power Delivery",
                      "quantity": 2, "price": 2500, "discount": "0", "vatType": 3}],
    }]}}})


@app.get("/demo/quotation/view", response_class=HTMLResponse)
def demo_view():
    return quotation_html(_demo_quotation())


@app.get("/demo/quotation/document")
def demo_document():
    return Response(quotation_pdf(quotation_html(_demo_quotation())), media_type="application/pdf",
                    headers={"Content-Disposition": 'inline; filename="peak-mock-quotation.pdf"'})
