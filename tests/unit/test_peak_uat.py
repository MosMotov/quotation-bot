import json

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services.peak import PeakError, PeakQuotationProvider


UAT_HOST = "https://peakengineapidev.azurewebsites.net"
CONTACT_ID = "00000000-0000-0000-0000-000000000011"
PRODUCT_ID = "00000000-0000-0000-0000-000000000012"


def settings(**values):
    return Settings(_env_file=None, database_url="postgresql://test", **values)


def api(client, **values):
    return PeakQuotationProvider(client, connect_id="uat-connect", connect_key="uat-key",
                                 user_token="uat-user", **values)


def envelope(resource, rows, **values):
    return {"Peak" + resource: {resource.lower(): rows, "resCode": "200", **values}}


def test_uat_selects_https_and_accepts_postman_base_path():
    assert settings(peak_environment="UAT").peak_api_base_url == UAT_HOST
    config = settings(quotation_provider="PEAK", peak_environment="UAT",
                      peak_api_base_url=UAT_HOST + "/api/v1/")
    assert config.peak_api_base_url == UAT_HOST


@pytest.mark.parametrize("url", ["https://api.peakaccount.com", "http://peakengineapidev.azurewebsites.net",
                                  UAT_HOST + "/unexpected", UAT_HOST + "?token=secret"])
def test_uat_rejects_wrong_environment_or_unsafe_base_url(url):
    with pytest.raises(ValidationError):
        settings(quotation_provider="PEAK", peak_environment="UAT", peak_api_base_url=url)


def test_identity_creation_requires_explicit_uat_setting():
    with pytest.raises(ValidationError):
        settings(quotation_provider="PEAK", peak_auto_create_identities=True)


def test_legacy_token_contract_uses_password_and_supplied_envelope():
    def handle(request):
        assert request.url.path == "/api/v1/ClientToken"
        assert json.loads(request.content) == {"PeakClientToken": {"connectId": "uat-connect", "password": "uat-key"}}
        return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "uat-token"}})

    with httpx.Client(base_url=UAT_HOST, transport=httpx.MockTransport(handle)) as client:
        assert api(client, token_credential_field="password").authenticate() is None


def test_documented_not_found_is_absence_but_other_validation_errors_fail():
    def handle(request):
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "uat-token"}})
        message = "Quotation not found" if request.url.params["reference"] == "missing" else "Invalid reference"
        return httpx.Response(200, json={"PeakQuotations": {"resCode": "400", "resDesc": message}})

    with httpx.Client(base_url=UAT_HOST, transport=httpx.MockTransport(handle)) as client:
        provider = api(client)
        assert provider.find_by_key("missing") is None
        with pytest.raises(PeakError):
            provider.find_by_key("invalid")


def test_uat_reference_lookup_checks_exact_reference_when_get_filter_is_ignored():
    def handle(request):
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "uat-token"}})
        if request.url.path.endswith("/list"):
            assert request.url.params["searchText"] == "QT-EXACT:V1"
            return httpx.Response(200, json=envelope("Quotations", [
                {"id": "different", "reference": "QT-EXACT:V10", "resCode": "200"},
                {"id": "correct", "reference": "QT-EXACT:V1", "status": "Draft", "resCode": "200"},
            ], totalQuotation=2))
        return httpx.Response(200, json=envelope("Quotations", [{"id": "unrelated", "resCode": "200"}]))

    with httpx.Client(base_url=UAT_HOST, transport=httpx.MockTransport(handle)) as client:
        assert api(client, strict_reference=True).find_by_key("QT-EXACT:V1")["external_id"] == "correct"


def test_uat_never_accepts_an_unverified_reference_or_duplicate_matches():
    rows = []

    def handle(request):
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "uat-token"}})
        if request.url.path.endswith("/list"):
            return httpx.Response(200, json=envelope("Quotations", rows, totalQuotation=len(rows)))
        return httpx.Response(200, json=envelope("Quotations", [{"id": "unrelated", "resCode": "200"}]))

    with httpx.Client(base_url=UAT_HOST, transport=httpx.MockTransport(handle)) as client:
        provider = api(client, strict_reference=True)
        assert provider.find_by_key("QT-EXACT:V1") is None
        rows.extend({"id": str(i), "reference": "QT-EXACT:V1", "resCode": "200"} for i in range(2))
        with pytest.raises(PeakError, match="ambiguous"):
            provider.find_by_key("QT-EXACT:V1")


def test_contact_lookup_uses_exact_email_across_all_pages():
    def handle(request):
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "uat-token"}})
        if not request.url.path.endswith("/list"):
            if "id" in request.url.params:
                assert request.url.params["id"] == CONTACT_ID
                return httpx.Response(200, json=envelope("Contacts", [
                    {"id": CONTACT_ID, "code": "C00001", "contactEmail": "BUYER@example.com"}]))
            return httpx.Response(200, json=envelope("Contacts", []))
        page = int(request.url.params["page"])
        row = ({"id": "different", "code": "C-OTHER", "email": "prefix-buyer@example.com", "contactEmail": ""} if page == 1 else
               {"id": CONTACT_ID, "email": "BUYER@example.com"})
        return httpx.Response(200, json=envelope("Contacts", [row], totalContact=2))

    with httpx.Client(base_url=UAT_HOST, transport=httpx.MockTransport(handle)) as client:
        assert api(client).find_contact("buyer@example.com", "MOS-CUSTOMER")["id"] == CONTACT_ID


def test_contact_lookup_rejects_incomplete_pagination_and_ambiguous_email():
    incomplete = [True]

    def handle(request):
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "uat-token"}})
        if not request.url.path.endswith("/list"):
            return httpx.Response(200, json=envelope("Contacts", []))
        rows = [{"id": CONTACT_ID, "email": "buyer@example.com"},
                {"id": PRODUCT_ID, "email": "buyer@example.com"}]
        return httpx.Response(200, json=envelope("Contacts", rows, **({} if incomplete[0] else {"totalContact": 2})))

    with httpx.Client(base_url=UAT_HOST, transport=httpx.MockTransport(handle)) as client:
        from app.services.peak import PeakRetryableError
        provider = api(client)
        with pytest.raises(PeakRetryableError, match="pagination"):
            provider.find_contact("buyer@example.com", "MOS-CUSTOMER")
        incomplete[0] = False
        with pytest.raises(PeakError, match="ambiguous"):
            provider.find_contact("buyer@example.com", "MOS-CUSTOMER")


def test_product_creation_checks_nested_results_and_returned_identity():
    result = {"id": PRODUCT_ID, "code": "SKU-1", "resCode": "200"}

    def handle(request):
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "uat-token"}})
        assert request.url.path == "/api/v1/Products"
        assert json.loads(request.content) == {"peakProducts": {"products": [{"code": "SKU-1", "name": "Notebook"}]}}
        return httpx.Response(200, json=envelope("Products", [result]))

    with httpx.Client(base_url=UAT_HOST, transport=httpx.MockTransport(handle)) as client:
        provider = api(client)
        assert provider.create_identity("PRODUCT", {"code": "SKU-1", "name": "Notebook"})["id"] == PRODUCT_ID
        result["resCode"] = "403"
        with pytest.raises(PeakError):
            provider.create_identity("PRODUCT", {"code": "SKU-1", "name": "Notebook"})


def test_strict_reference_lookup_fails_closed_for_incomplete_search_results():
    def handle(request):
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "uat-token"}})
        return httpx.Response(200, json=envelope("Quotations", [
            {"id": "existing-quotation", "resCode": "200"}], totalQuotation=1))

    from app.services.peak import PeakRetryableError
    with httpx.Client(base_url=UAT_HOST, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PeakRetryableError, match="reference"):
            api(client, strict_reference=True).find_by_key("QT:V1")


def test_contact_lookup_refuses_contradictory_pagination_totals():
    def handle(request):
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "uat-token"}})
        if request.url.path.endswith("/list"):
            return httpx.Response(200, json=envelope("Contacts", [{
                "id": CONTACT_ID, "code": "C1", "email": "other@example.com", "contactEmail": ""}], totalContact=0))
        return httpx.Response(200, json=envelope("Contacts", []))

    from app.services.peak import PeakRetryableError
    with httpx.Client(base_url=UAT_HOST, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PeakRetryableError, match="pagination"):
            api(client).find_contact("buyer@example.com", "CUSTOMER")


@pytest.mark.parametrize("field,prefix", [("resDesc", "x" * 995), ("resCode", "")], ids=["truncation", "result-code"])
def test_error_redaction_precedes_truncation_and_covers_result_codes(field, prefix):
    def handle(request):
        return httpx.Response(200, json={"PeakClientToken": {
            "resCode": "600", field: prefix + "uat-key"}})

    with httpx.Client(base_url=UAT_HOST, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PeakError) as error:
            api(client).authenticate()
    assert "uat-k" not in str(error.value)


def test_identity_locks_use_canonical_sku_order_while_document_keeps_line_order():
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from app.services.peak_payload import PeakPayloadBuilder

    calls = []

    class Resolver:
        def resolve(self, session, kind, key, values, now):
            calls.append((kind, key))
            return CONTACT_ID if kind == "CONTACT" else PRODUCT_ID

    config = settings(quotation_provider="PEAK", peak_environment="UAT", peak_account_key="business",
                      peak_auto_create_identities=True)
    builder = PeakPayloadBuilder(config, provider=object())
    builder.resolver = Resolver()
    lines = [SimpleNamespace(sku=sku, description=sku, quantity=1, unit_selling_price=100, line_total=100)
             for sku in ["B", "A"]]
    version = SimpleNamespace(customer_name="Buyer", created_at=datetime(2026, 10, 20, tzinfo=timezone.utc),
                              line_total=200, tax_status=2, vat_type=1, vat_amount=0, grand_total=200)
    enquiry = SimpleNamespace(customer_email="buyer@example.com", customer_name="Buyer")
    body = builder.build(SimpleNamespace(scalar=lambda query: None), version, enquiry, lines, "QT:V1")
    assert calls == [("CONTACT", "buyer@example.com"), ("PRODUCT", "A"), ("PRODUCT", "B")]
    assert [row["description"] for row in body["peakQuotations"]["quotations"][0]["products"]] == ["B", "A"]
