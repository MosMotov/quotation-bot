import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.domain.peak import PeakQuotationRequest, tax_totals
from app.config import Settings
from app.services.peak import PeakError, PeakQuotationProvider, PeakRetryableError, PeakUnknownOutcome, peak_signature
from mock_quotation.main import app, store


def payload(reference="QT-TEST:V1", tax_status=2, vat_type=1):
    return {"peakQuotations": {"quotations": [{
        "issuedDate": "20261002", "dueDate": "20261009",
        "contactId": "00000000-0000-0000-0000-000000000001",
        "reference": reference, "taxStatus": tax_status, "status": "Draft",
        "products": [{"productId": "00000000-0000-0000-0000-000000000002",
            "description": "Notebook", "quantity": 2, "price": 1000, "vatType": vat_type}]
    }]}}


def provider(client, **kwargs):
    return PeakQuotationProvider(client, connect_id="demo-connect-id", connect_key="demo-connect-key",
        user_token="demo-user-token", **kwargs)


@pytest.fixture
def simulator(tmp_path):
    store.configure(tmp_path / "peak.sqlite3")
    with TestClient(app) as client:
        yield client
    store.failure_mode = "NORMAL"


def test_real_contract_with_simulator_and_reference_lookup(simulator):
    api = provider(simulator)
    assert api.find_by_key("QT-TEST:V1") is None
    first = api.create(payload())
    repeated = api.create(payload())
    found = api.find_by_key("QT-TEST:V1")
    assert first["external_id"] == repeated["external_id"] == found["external_id"]
    assert first["status"] == "Draft"
    assert first["provider_response"]["netAmount"] == 2000
    assert store.get_by_key("PEAK:QT-TEST:V1")["payload"] == PeakQuotationRequest.model_validate(payload()).wire_payload()


@pytest.mark.parametrize("tax_status,vat_type,vat,total", [(0,3,140,2140),(1,3,Decimal("130.84"),2000),(2,1,0,2000)])
def test_simulator_tax_modes(simulator, tax_status, vat_type, vat, total):
    result = provider(simulator).create(payload(tax_status=tax_status, vat_type=vat_type))["provider_response"]
    assert Decimal(str(result["vatAmount"])) == vat
    assert result["netAmount"] == total
    assert tax_totals(Decimal("2000"), tax_status, vat_type) == (vat, total)


def test_simulator_rejects_bad_signature_and_discount_without_saving(simulator):
    api = provider(simulator)
    token = api._client_token()
    headers = {**api._headers(), "Client-Token": token, "User-Token": "demo-user-token", "Time-Signature": "bad"}
    response = simulator.post("/api/v1/Quotations", headers=headers, json=payload())
    assert response.json()["PeakQuotations"]["resCode"] == "600"
    bad = payload()
    bad["peakQuotations"]["quotations"][0]["products"][0]["discount"] = "2001"
    with pytest.raises(PeakError):
        api.create(bad)
    assert api.find_by_key("QT-TEST:V1") is None


@pytest.mark.parametrize("field,value", [("dueDate","20261002"),("contactId","local-customer"),("taxStatus",3),("status","Approved")])
def test_invalid_quotation_fields_are_rejected(field, value):
    body = payload()
    body["peakQuotations"]["quotations"][0][field] = value
    with pytest.raises(ValidationError):
        PeakQuotationRequest.model_validate(body)


@pytest.mark.parametrize("discount", ["bad", "101%", "-1", "NaN", "Infinity"])
def test_invalid_discounts_are_validation_errors(discount):
    body = payload()
    body["peakQuotations"]["quotations"][0]["products"][0]["discount"] = discount
    with pytest.raises(ValidationError):
        PeakQuotationRequest.model_validate(body)


def test_token_cache_and_expiry_use_official_token_payload():
    calls, counter = [], [0]
    def handle(request):
        calls.append(request)
        if request.url.path.endswith("ClientToken"):
            assert json.loads(request.content) == {"peakClientToken": {"connectId": "demo-connect-id", "connectKey": "demo-connect-key"}}
            assert request.headers["time-stamp"] == "20261002000000"
            return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "cached-token"}})
        assert request.headers["client-token"] == "cached-token"
        return httpx.Response(200, json={"PeakQuotations": {"resCode":"200", "quotations":[]}})
    with httpx.Client(base_url="https://peak.test", transport=httpx.MockTransport(handle)) as client:
        api = provider(client, monotonic=lambda: counter[0], now=lambda: datetime(2026,10,2,tzinfo=timezone.utc))
        api.find_by_key("first")
        api.find_by_key("second")
        counter[0] = 23 * 60 * 60
        api.find_by_key("third")
    assert sum(r.url.path.endswith("ClientToken") for r in calls) == 2
    assert all(r.url.params["reference"] in {"first","second","third"} for r in calls if r.url.path.endswith("Quotations"))


@pytest.mark.parametrize("outer,row,exception", [("200","400",PeakError),("200","500",PeakUnknownOutcome),("600",None,PeakError),("429",None,PeakRetryableError)])
def test_business_errors_inside_http_200_are_not_success(outer, row, exception):
    def handle(request):
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200,json={"PeakClientToken":{"resCode":"200","token":"token"}})
        rows = [{"resCode":row,"resDesc":"invalid request"}] if row else []
        return httpx.Response(200,json={"PeakQuotations":{"resCode":outer,"quotations":rows}})
    with httpx.Client(base_url="https://peak.test",transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(exception):
            provider(client).create(payload())


def test_error_credentials_are_redacted():
    def handle(request):
        return httpx.Response(200,json={"PeakClientToken":{"resCode":"600","resDesc":"demo-connect-key demo-user-token"}})
    with httpx.Client(base_url="https://peak.test",transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PeakError) as caught:
            provider(client).create(payload())
    assert "demo-connect-key" not in str(caught.value)
    assert "demo-user-token" not in str(caught.value)


def test_reference_lookup_accepts_documented_response_without_reference():
    def handle(request):
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200,json={"PeakClientToken":{"resCode":"200","token":"token"}})
        return httpx.Response(200,json={"PeakQuotations":{"resCode":"200","quotations":[{"resCode":"200","id":"external-guid","status":"Draft"}]}})
    with httpx.Client(base_url="https://peak.test",transport=httpx.MockTransport(handle)) as client:
        assert provider(client).find_by_key("QT-TEST:V1")["external_id"] == "external-guid"


def test_simulator_discount_amount_and_percentage(simulator):
    body = payload(tax_status=0, vat_type=3)
    quote = body["peakQuotations"]["quotations"][0]
    quote["products"][0]["discount"] = "10%"
    quote["discountTotal"] = "100"
    response = provider(simulator).create(body)["provider_response"]
    assert response["preTaxAmount"] == 1700
    assert response["vatAmount"] == 119
    assert response["netAmount"] == 1819


def test_environment_tax_settings_are_parsed_and_invalid_combinations_rejected(monkeypatch):
    monkeypatch.setenv("PEAK_TAX_STATUS", "0")
    monkeypatch.setenv("PEAK_VAT_TYPE", "3")
    config = Settings(_env_file=None, database_url="postgresql://test")
    assert (config.peak_tax_status, config.peak_vat_type) == (0, 3)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url="postgresql://test", peak_tax_status=2, peak_vat_type=3)


def test_signature_matches_standard_hmac_sha1_vector():
    assert peak_signature("Jefe", "what do ya want for nothing?") == "effcdf6ae5eb2fa2d27416d5f184df9c259a7c79"


def test_wire_payload_does_not_silently_round_a_large_price():
    body = payload()
    body["peakQuotations"]["quotations"][0]["products"][0]["price"] = "1234567890123456.78"
    with pytest.raises(ValueError, match="precision"):
        PeakQuotationRequest.model_validate(body).wire_payload()


def test_description_line_can_be_sent_without_a_peak_product(simulator):
    body = payload()
    del body["peakQuotations"]["quotations"][0]["products"][0]["productId"]
    response = provider(simulator).create(body)["provider_response"]
    line = response["products"][0]
    assert "productId" not in line
    assert (line["description"], line["quantity"], line["price"]) == ("Notebook", 2, 1000)
    assert response["netAmount"] == 2000


@pytest.mark.parametrize("description", ["", " \n\t"])
def test_description_line_requires_nonblank_description(description):
    body = payload()
    line = body["peakQuotations"]["quotations"][0]["products"][0]
    del line["productId"]
    line["description"] = description
    with pytest.raises(ValidationError) as caught:
        PeakQuotationRequest.model_validate(body)
    assert any(error["loc"][-1] == "description" for error in caught.value.errors())
