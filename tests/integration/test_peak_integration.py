import json
import os
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
import httpx
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.config import Settings
from app.domain.peak import tax_totals
from app.peak_mappings import import_mappings
from app.persistence.models import Enquiry, ExternalAttempt, ExternalDocument, PeakIdentityMapping, Quotation, QuotationLine, QuotationVersion
from app.services.documents import QuotationDocumentService
from app.services.external_quotations import ExternalQuotationService
from app.services.peak import PeakError, PeakQuotationProvider, PeakUnknownOutcome
from app.services.peak_payload import PeakPayloadBuilder
from app.services.quotations import QuotationService
from mock_quotation.main import app, store
from tests.integration.test_quotations import SAMPLE_ROOT, _selected_comparison


def settings(**kwargs):
    kwargs.setdefault("peak_tax_status", 2)
    kwargs.setdefault("peak_vat_type", 1)
    return Settings(_env_file=None, database_url=os.environ["DATABASE_URL"], **kwargs)


def approved(factory):
    service = QuotationService(factory, FixedTrialClock())
    created = service.confirm_offer(_selected_comparison(factory))
    service.approve(created.version_id, created.content_hash, "test")
    return created


def integration(factory, client, config=None):
    config = config or settings()
    name = config.quotation_provider if config.quotation_provider == "PEAK_MOCK" else "PEAK:" + config.peak_account_key
    api = PeakQuotationProvider(client, connect_id="demo-connect-id", connect_key="demo-connect-key",
        user_token="demo-user-token", name=name)
    return ExternalQuotationService(factory, FixedTrialClock(), api, PeakPayloadBuilder(config))


@pytest.fixture
def simulator(tmp_path):
    store.configure(tmp_path / "peak.sqlite3")
    with TestClient(app) as client:
        yield client
    store.failure_mode = "NORMAL"


def test_approved_quote_uses_peak_wire_contract_and_persists_metadata(postgres_session_factory, simulator):
    factory = postgres_session_factory
    quote = approved(factory)
    service = integration(factory, simulator)
    document = service.create_or_reconcile(quote.version_id)
    assert service.create_or_reconcile(quote.version_id).id == document.id
    with factory() as session:
        attempts = session.scalars(select(ExternalAttempt).order_by(ExternalAttempt.id)).all()
        identities = session.scalars(select(PeakIdentityMapping)).all()
        version = session.get(QuotationVersion, quote.version_id)
    assert [a.result for a in attempts] == ["NOT_FOUND", "SUCCESS"]
    body = attempts[-1].request_summary_json
    item = body["peakQuotations"]["quotations"][0]
    assert set(body) == {"peakQuotations"}
    assert item["status"] == "Draft"
    assert item["products"][0]["price"] == float(version.unit_selling_price)
    assert "unit_supplier_cost_internal" not in json.dumps(body)
    assert len(identities) == 2
    assert document.external_code.startswith("DEMO-QT-")
    assert document.document_link.endswith(f"/{document.external_id}/document")
    assert document.provider_response_json["onlineViewLink"].endswith(f"/{document.external_id}/view")
    assert Decimal(str(document.provider_response_json["netAmount"])) == version.grand_total


def test_peak_requires_current_local_approval(postgres_session_factory, simulator):
    factory = postgres_session_factory
    quote = QuotationService(factory, FixedTrialClock()).confirm_offer(_selected_comparison(factory))
    with pytest.raises(PeakError, match="approved"):
        integration(factory, simulator).create_or_reconcile(quote.version_id)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(ExternalAttempt)) == 0


def test_saved_then_timeout_reconciles_without_duplicate_post(postgres_session_factory, simulator):
    factory = postgres_session_factory
    quote = approved(factory)
    store.failure_mode = "SAVE_THEN_TIMEOUT"
    service = integration(factory, simulator)
    document = service.create_or_reconcile(quote.version_id)
    assert service.create_or_reconcile(quote.version_id).external_id == document.external_id
    with factory() as session:
        results = session.scalars(select(ExternalAttempt.result).order_by(ExternalAttempt.id)).all()
    assert results == ["NOT_FOUND", "TIMEOUT", "RECONCILED"]


def test_unknown_create_outcome_never_automatically_posts_again(postgres_session_factory, simulator):
    factory = postgres_session_factory
    quote = approved(factory)
    service = integration(factory, simulator)
    store.failure_mode = "TIMEOUT_BEFORE_SAVE"
    with pytest.raises(PeakUnknownOutcome):
        service.create_or_reconcile(quote.version_id)
    store.failure_mode = "NORMAL"
    with pytest.raises(PeakUnknownOutcome, match="lookup only"):
        service.create_or_reconcile(quote.version_id)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(ExternalAttempt).where(ExternalAttempt.action == "CREATE")) == 1
        assert session.scalar(select(func.count()).select_from(ExternalDocument)) == 0


def test_concurrent_workers_post_one_peak_quotation(postgres_session_factory, simulator):
    factory = postgres_session_factory
    quote = approved(factory)
    service = integration(factory, simulator)
    with ThreadPoolExecutor(max_workers=2) as pool:
        documents = list(pool.map(lambda _: service.create_or_reconcile(quote.version_id), range(2)))
    assert documents[0].id == documents[1].id
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(ExternalAttempt).where(ExternalAttempt.action == "CREATE")) == 1


def test_real_mode_requires_account_mappings_and_uses_imported_ids(postgres_session_factory, simulator):
    factory = postgres_session_factory
    quote = approved(factory)
    config = settings(quotation_provider="PEAK", peak_account_key="business-a")
    service = integration(factory, simulator, config)
    with pytest.raises(PeakError, match="Missing PEAK CONTACT"):
        service.create_or_reconcile(quote.version_id)
    with factory() as session:
        version = session.get(QuotationVersion, quote.version_id)
        enquiry = session.get(Enquiry, session.get(Quotation, version.quotation_id).enquiry_id)
    mappings = {"contacts":[{"email":enquiry.customer_email.upper(),"id":"00000000-0000-0000-0000-000000000011"}],
        "products":[{"sku":version.selected_sku.lower(),"id":"00000000-0000-0000-0000-000000000012"}]}
    assert import_mappings(factory, config, mappings, FixedTrialClock().now()) == 2
    result = service.create_or_reconcile(quote.version_id).provider_response_json
    assert result["contactId"] == mappings["contacts"][0]["id"]
    assert result["products"][0]["productId"] == mappings["products"][0]["id"]
    other = settings(quotation_provider="PEAK", peak_account_key="business-b")
    with pytest.raises(PeakError, match="Missing PEAK CONTACT"):
        integration(factory, simulator, other).create_or_reconcile(quote.version_id)


def test_mapping_import_is_atomic_for_invalid_file(postgres_session_factory):
    factory = postgres_session_factory
    config = settings(quotation_provider="PEAK", peak_account_key="business-a")
    payload = {"contacts":[{"email":"valid@example.com","id":"00000000-0000-0000-0000-000000000011"}],
        "products":[{"sku":"   ","id":"00000000-0000-0000-0000-000000000012"}]}
    with pytest.raises(ValueError):
        import_mappings(factory, config, payload, FixedTrialClock().now())
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(PeakIdentityMapping)) == 0


@pytest.mark.parametrize("map_catalogue_product", [False, True])
def test_production_sends_catalogue_and_web_lines_without_product_setup(
    postgres_session_factory, simulator, map_catalogue_product
):
    from tests.integration.test_web_quotations import confirmed, mixed

    factory = postgres_session_factory
    results = mixed(factory)
    web = confirmed(factory, results[2].enquiry_item_id)
    with factory.begin() as session:
        session.get(Enquiry, results[0].enquiry_id).customer_email = "customer@example.com"
    quotes = QuotationService(factory, FixedTrialClock())
    quote = quotes.confirm_offers([r.comparison_id for r in results[:2]], web_offer_ids=[web.id])
    config = settings(quotation_provider="PEAK", peak_account_key="business-a")
    with factory() as session:
        lines = session.scalars(select(QuotationLine).where(
            QuotationLine.quotation_version_id == quote.version_id).order_by(QuotationLine.line_no)).all()
        version = session.get(QuotationVersion, quote.version_id)
    mappings = {"contacts": [{"email": "customer@example.com", "id": str(uuid4())}],
                "products": [{"sku": lines[0].sku, "id": str(uuid4())}] if map_catalogue_product else []}
    import_mappings(factory, config, mappings, FixedTrialClock().now())
    # A web product belonging to another business must never be reused.
    other = settings(quotation_provider="PEAK", peak_account_key="business-b")
    import_mappings(factory, other, {"products": [{"sku": lines[2].sku, "id": str(uuid4())}]}, FixedTrialClock().now())
    external = integration(factory, simulator, config)
    with pytest.raises(PeakError, match="approved"):
        external.create_or_reconcile(quote.version_id)
    quotes.approve(quote.version_id, quote.content_hash, "test")
    document = external.create_or_reconcile(quote.version_id)
    assert external.create_or_reconcile(quote.version_id).id == document.id
    response = document.provider_response_json
    assert response["status"] == "Draft"
    assert Decimal(str(response["netAmount"])) == version.grand_total
    for source, sent in zip(lines, response["products"], strict=True):
        assert sent["description"] == source.description
        assert sent["quantity"] == source.quantity
        assert Decimal(str(sent["price"])) == source.unit_selling_price
        assert sent["vatType"] == version.vat_type
        if map_catalogue_product and source.web_offer_id is None:
            assert sent["productId"] == mappings["products"][0]["id"]
        else:
            assert "productId" not in sent
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(PeakIdentityMapping).where(
            PeakIdentityMapping.account_key == "business-a")) == 1 + int(map_catalogue_product)
        assert session.scalar(select(func.count()).select_from(ExternalAttempt).where(
            ExternalAttempt.action == "CREATE")) == 1


@pytest.mark.parametrize("tax_status,vat_type", [(0,3),(1,3),(2,1)])
def test_tax_snapshot_preview_and_peak_amounts_agree(postgres_session_factory, simulator, monkeypatch, tmp_path, tax_status, vat_type):
    factory = postgres_session_factory
    config = settings(peak_tax_status=tax_status, peak_vat_type=vat_type)
    monkeypatch.setattr("app.services.quotations.get_settings", lambda: config)
    quote = approved(factory)
    with factory() as session:
        version = session.get(QuotationVersion, quote.version_id)
    vat, grand = tax_totals(version.line_total, tax_status, vat_type)
    assert (version.vat_amount, version.grand_total) == (vat, grand)
    monkeypatch.setattr("app.services.quotations.get_settings", lambda: settings())
    def export(workbook, pdf):
        from reportlab.pdfgen.canvas import Canvas
        canvas = Canvas(str(pdf))
        canvas.drawString(40, 800, "Tax snapshot preview")
        canvas.save()
    documents = QuotationDocumentService(factory, pdf_exporter=export).generate(
        quote.version_id, SAMPLE_ROOT / "04_Quotation_Template/Draft_Quotation_Template.xlsx", tmp_path)
    sheet = load_workbook(documents.xlsx, data_only=False)["Draft Quote"]
    assert sheet["E8"].value == {0:"7% VAT added",1:"7% VAT included",2:"No VAT"}[tax_status]
    assert Decimal(str(sheet["F20"].value)) == vat
    assert Decimal(str(sheet["F22"].value)) == grand
    response = integration(factory, simulator).create_or_reconcile(quote.version_id).provider_response_json
    assert response["taxStatus"] == tax_status
    assert Decimal(str(response["vatAmount"])) == vat
    assert Decimal(str(response["netAmount"])) == grand


@pytest.fixture
def uat_transport(simulator):
    state = {"Contacts": [], "Products": [], "posts": [], "lose_product_response": False}

    def handle(request):
        family = request.url.path.split("/")[3]
        if family not in {"Contacts", "Products"}:
            response = simulator.request(request.method, request.url.path, params=request.url.params,
                                         headers=request.headers, content=request.content)
            return httpx.Response(response.status_code, json=response.json())
        rows = state[family]
        if request.method == "POST":
            values = json.loads(request.content)["peak" + family][family.lower()][0]
            state["posts"].append((family, values))
            rows.append({**values, "id": str(uuid4()), "resCode": "200"})
            if family == "Products" and state["lose_product_response"]:
                state["lose_product_response"] = False
                return httpx.Response(503)
            result = [rows[-1]]
        elif "code" in request.url.params:
            result = [row for row in rows if row["code"] == request.url.params["code"]]
        else:
            result = rows
        total_key = "totalContact" if family == "Contacts" else "totalProduct"
        return httpx.Response(200, json={"Peak" + family: {
            family.lower(): result, "resCode": "200", total_key: len(result)}})

    with httpx.Client(base_url="https://peakengineapidev.azurewebsites.net",
                      transport=httpx.MockTransport(handle)) as client:
        yield client, state


def uat_integration(factory, client):
    config = settings(quotation_provider="PEAK", peak_environment="UAT",
                      peak_account_key="mos-uat", peak_auto_create_identities=True)
    provider = PeakQuotationProvider(client, connect_id="demo-connect-id", connect_key="demo-connect-key",
                                     user_token="demo-user-token", name="PEAK:UAT:mos-uat", strict_reference=True)
    builder = PeakPayloadBuilder(config, provider=provider)
    return ExternalQuotationService(factory, FixedTrialClock(), provider, builder)


def test_uat_approved_quotation_prepares_only_required_identities_and_reuses_them(postgres_session_factory, uat_transport):
    client, state = uat_transport
    factory = postgres_session_factory
    quote = approved(factory)
    service = uat_integration(factory, client)
    document = service.create_or_reconcile(quote.version_id)
    assert service.create_or_reconcile(quote.version_id).id == document.id
    assert document.external_status == "Draft"
    assert [family for family, _ in state["posts"]] == ["Contacts", "Products"]
    assert "purchaseValue" not in json.dumps(state["posts"])
    assert "taxNumber" not in json.dumps(state["posts"])
    with factory() as session:
        rows = session.scalars(select(PeakIdentityMapping)).all()
    assert {row.account_key for row in rows} == {"UAT:mos-uat"}
    assert {row.kind for row in rows} == {"CONTACT", "PRODUCT"}


def test_uat_reuses_existing_contact_email_and_product_code(postgres_session_factory, uat_transport):
    client, state = uat_transport
    factory = postgres_session_factory
    quote = approved(factory)
    with factory() as session:
        version = session.get(QuotationVersion, quote.version_id)
        enquiry = session.get(Enquiry, session.get(Quotation, version.quotation_id).enquiry_id)
        state["Contacts"].append({"id": str(uuid4()), "code": "C-EXISTING", "email": enquiry.customer_email})
        state["Products"].append({"id": str(uuid4()), "code": version.selected_sku})
    document = uat_integration(factory, client).create_or_reconcile(quote.version_id)
    assert not state["posts"]
    assert document.provider_response_json["contactId"] == state["Contacts"][0]["id"]
    assert document.provider_response_json["products"][0]["productId"] == state["Products"][0]["id"]


def test_uat_recovers_lost_master_data_response_without_creating_duplicates(postgres_session_factory, uat_transport):
    client, state = uat_transport
    quote = approved(postgres_session_factory)
    service = uat_integration(postgres_session_factory, client)
    state["lose_product_response"] = True
    with pytest.raises(PeakUnknownOutcome):
        service.create_or_reconcile(quote.version_id)
    document = service.create_or_reconcile(quote.version_id)
    assert document.external_status == "Draft"
    assert [family for family, _ in state["posts"]] == ["Contacts", "Products"]


def test_uat_checks_approved_amounts_before_creating_master_data(postgres_session_factory, uat_transport):
    client, state = uat_transport
    factory = postgres_session_factory
    quote = approved(factory)
    with factory.begin() as session:
        session.get(QuotationVersion, quote.version_id).grand_total += Decimal("1")
    with pytest.raises(PeakError, match="amounts"):
        uat_integration(factory, client).create_or_reconcile(quote.version_id)
    assert not state["posts"]
