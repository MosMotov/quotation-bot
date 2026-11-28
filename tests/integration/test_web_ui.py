from pathlib import Path
import pytest

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.main import create_app
from app.persistence.models import (
    ExternalDocument,
    CatalogueProduct,
    CatalogueVersion,
    Supplier,
    SupplierImport,
    SupplierObservation,
)
from app.importers.registry import default_registry
from app.services.imports import SupplierImportService
from app.services.quotations import QuotationService
from tests.fixtures.workbooks import catalogue_workbook
from tests.fixtures.workbooks import supplier_a_workbook
from tests.integration.test_quotations import _selected_comparison

SAMPLE_INPUTS = Path(__file__).parents[2] / "docs" / "Sample" / "02_Input_Data"


def test_existing_mock_documents_have_preview_links_without_backfill(postgres_session_factory, monkeypatch):
    from app.config import Settings

    config = Settings(_env_file=None, database_url="postgresql://unused",
                      quotation_provider_url="http://127.0.0.1:8010", quotation_provider="PEAK_MOCK")
    monkeypatch.setattr("app.main.get_settings", lambda: config)
    quote = QuotationService(postgres_session_factory, FixedTrialClock()).confirm_offer(
        _selected_comparison(postgres_session_factory))
    with postgres_session_factory.begin() as session:
        session.add(ExternalDocument(quotation_version_id=quote.version_id, provider="PEAK_MOCK",
                    idempotency_key="existing-mock", external_id="existing-id", external_status="Draft",
                    created_at=FixedTrialClock().now()))
    client = TestClient(create_app(postgres_session_factory, FixedTrialClock()))
    html = client.get(f"/quotations/{quote.quotation_id}").text
    assert "/mock-documents/1/view" in html and "/mock-documents/1/document" in html
    def provider_get(url, **kwargs):
        import httpx
        assert url == "http://127.0.0.1:8010/v1/quotations/existing-id/view"
        return httpx.Response(200, text="mock quotation", request=httpx.Request("GET", url))
    monkeypatch.setattr("app.web.httpx.get", provider_get)
    assert client.get("/mock-documents/1/view").text == "mock quotation"
    config.quotation_provider = "PEAK"
    assert client.get("/mock-documents/1/view").status_code == 404
    assert "Preview mock quotation" not in client.get(f"/quotations/{quote.quotation_id}").text


def test_local_pages_are_available_without_authentication(
    postgres_session_factory,
) -> None:
    client = TestClient(create_app(postgres_session_factory, FixedTrialClock()))

    for path in (
        "/dashboard",
        "/suppliers",
        "/imports",
        "/catalogue",
        "/emails",
        "/enquiries",
        "/quotations",
        "/jobs",
        "/audit",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "Quotation Operations" in response.text


def test_supplier_preview_precedes_confirm_and_shows_normalized_rows(
    postgres_session_factory, monkeypatch,
) -> None:
    client = TestClient(create_app(postgres_session_factory, FixedTrialClock()))
    with postgres_session_factory() as session:
        supplier_id = session.scalar(
            select(Supplier.id).where(Supplier.code == "SUPPLIER_A")
        )
    workbook = SAMPLE_INPUTS / "Supplier_A_Baseline.xlsx"

    with workbook.open("rb") as source:
        preview = client.post(
            f"/suppliers/{supplier_id}/imports/preview",
            files={
                "file": (
                    workbook.name,
                    source,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )

    with postgres_session_factory() as session:
        assert (
            session.scalar(select(func.count()).select_from(SupplierObservation)) == 0
        )
    assert preview.status_code == 200
    assert "TRIAL-AT14-U7-32-512-P3" in preview.text
    assert "Confirm import" in preview.text
    token = preview.headers["x-preview-token"]

    def interrupted(*args, **kwargs):
        raise OSError("temporary failure")
    with monkeypatch.context() as patch:
        patch.setattr(SupplierImportService, "import_file", interrupted)
        with pytest.raises(OSError, match="temporary failure"):
            client.post(f"/imports/preview/{token}/confirm")
    confirmed = client.post(f"/imports/preview/{token}/confirm", follow_redirects=False)

    assert confirmed.status_code == 303
    detail = client.get(confirmed.headers["location"])
    assert detail.status_code == 200
    assert workbook.name in detail.text
    assert "Source" in detail.text
    with postgres_session_factory() as session:
        assert (
            session.scalar(select(func.count()).select_from(SupplierObservation)) == 16
        )


def test_supplier_detail_only_shows_current_snapshot_inventory(
    postgres_session_factory, tmp_path: Path
) -> None:
    SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    ).import_file(
        "SUPPLIER_A",
        supplier_a_workbook(tmp_path / "old.xlsx", sku="SKU-ARCHIVED"),
    )
    SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    ).import_file(
        "SUPPLIER_A",
        supplier_a_workbook(tmp_path / "current.xlsx", sku="SKU-CURRENT"),
    )
    with postgres_session_factory() as session:
        supplier_id = session.scalar(
            select(Supplier.id).where(Supplier.code == "SUPPLIER_A")
        )
        imports = session.scalars(select(SupplierImport)).all()
    page = TestClient(create_app(postgres_session_factory, FixedTrialClock())).get(
        f"/suppliers/{supplier_id}"
    )

    assert page.status_code == 200
    assert "SKU-CURRENT" in page.text
    assert "SKU-ARCHIVED" not in page.text
    assert sum(record.is_current for record in imports) == 1


def test_catalogue_can_be_uploaded_from_browser(postgres_session_factory) -> None:
    client = TestClient(create_app(postgres_session_factory, FixedTrialClock()))
    workbook = SAMPLE_INPUTS / "Product_Catalogue.xlsx"

    with workbook.open("rb") as source:
        response = client.post(
            "/catalogue/import",
            files={
                "file": (
                    workbook.name,
                    source,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(CatalogueProduct)) == 16
        version = session.scalar(select(CatalogueVersion))
        assert version.original_filename == workbook.name
    assert "TRIAL-AT14-U7-32-512-P3" in client.get("/catalogue").text
    assert "CATALOGUE_IMPORT" in client.get("/audit").text


def test_catalogue_page_uses_explicit_current_version(postgres_session_factory) -> None:
    clock = FixedTrialClock()
    client = TestClient(create_app(postgres_session_factory, clock))
    workbook = SAMPLE_INPUTS / "Product_Catalogue.xlsx"
    with workbook.open("rb") as source:
        response = client.post(
            "/catalogue/import",
            files={
                "file": (
                    workbook.name,
                    source,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            follow_redirects=False,
        )
    assert response.status_code == 303
    with postgres_session_factory.begin() as session:
        session.add(
            CatalogueVersion(
                original_filename="completed-but-not-current.xlsx",
                file_sha256="f" * 64,
                stored_path="/not-current.xlsx",
                status="COMPLETED",
                published_at=clock.now(),
                effective_from=clock.now(),
                is_current=False,
                created_at=clock.now(),
            )
        )

    page = client.get("/catalogue")

    assert page.status_code == 200
    assert "TRIAL-AT14-U7-32-512-P3" in page.text
    assert "completed-but-not-current.xlsx" not in page.text


def test_catalogue_page_displays_extended_product_fields(
    postgres_session_factory, tmp_path: Path
) -> None:
    client = TestClient(create_app(postgres_session_factory, FixedTrialClock()))
    workbook = catalogue_workbook(
        tmp_path / "extended-catalogue.xlsx",
        extra_columns={
            "Manufacturer part number": "MPN-AT14-001",
            "Product name": "Trial AT14 Business Notebook",
            "Unit of measure": "piece",
            "Screen size inches": "14.0",
            "GPU model": "Integrated G7",
        },
    )
    with workbook.open("rb") as source:
        response = client.post(
            "/catalogue/import",
            files={
                "file": (
                    workbook.name,
                    source,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            follow_redirects=False,
        )
    assert response.status_code == 303

    page = client.get("/catalogue")

    assert page.status_code == 200
    assert "Trial AT14 Business Notebook" in page.text
    assert "MPN-AT14-001" in page.text
    assert "14.0 in" in page.text
    assert "piece" in page.text
    assert "gpu_model: Integrated G7" in page.text


def test_comparison_and_quote_pages_expose_internal_evidence(
    postgres_session_factory,
) -> None:
    comparison_id = _selected_comparison(postgres_session_factory)
    quote = QuotationService(postgres_session_factory, FixedTrialClock()).confirm_offer(
        comparison_id
    )
    client = TestClient(create_app(postgres_session_factory, FixedTrialClock()))

    comparison = client.get(f"/comparisons/{comparison_id}")
    quotation = client.get(f"/quotations/{quote.quotation_id}")

    assert comparison.status_code == quotation.status_code == 200
    assert "Selected" in comparison.text
    assert "INSUFFICIENT_STOCK" in comparison.text
    assert "PENDING_APPROVAL" in quotation.text
    assert quote.content_hash in quotation.text

    approved = client.post(
        f"/quotation-versions/{quote.version_id}/approve",
        data={"content_hash": quote.content_hash, "actor": "local-tester"},
        follow_redirects=False,
    )
    assert approved.status_code == 303
    assert "APPROVED" in client.get(f"/quotations/{quote.quotation_id}").text
    assert "QUOTATION_APPROVED" in client.get("/audit").text
    from app.persistence.models import Job
    with postgres_session_factory() as session:
        provider_jobs = session.scalars(select(Job).where(Job.job_type == "CALL_QUOTE_PROVIDER")).all()
    assert len(provider_jobs) == 1
    assert provider_jobs[0].payload_json == {"quotation_version_id": quote.version_id, "actor": "local-tester"}
    repeated = client.post(f"/quotation-versions/{quote.version_id}/approve",
        data={"content_hash": quote.content_hash}, follow_redirects=False)
    rejected = client.post(f"/quotation-versions/{quote.version_id}/reject",
        data={"content_hash": quote.content_hash, "comment": "Already approved"}, follow_redirects=False)
    assert repeated.status_code == 303
    assert rejected.status_code == 409
    from app.persistence.models import Approval
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Approval)) == 1
        assert session.scalar(select(func.count()).select_from(Job)) == 1
