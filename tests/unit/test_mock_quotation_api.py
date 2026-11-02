from fastapi.testclient import TestClient

from app.services.external_quotations import HttpQuotationProvider, ProviderTimeout
from mock_quotation.main import app, store

PAYLOAD = {
    "idempotency_key": "QT-2026-000001:V1",
    "request_id": "ENQ-001",
    "version": 1,
    "customer": {"name": "Trial Customer 01"},
    "items": [
        {
            "sku": "SKU-1",
            "description": "config",
            "quantity": 2,
            "unit_price": "10.00",
            "line_total": "20.00",
        }
    ],
}


def test_repeated_create_returns_one_external_document(tmp_path) -> None:
    store.configure(tmp_path / "mock.sqlite3")
    client = TestClient(app)

    first = client.post("/v1/quotations", json=PAYLOAD)
    second = client.post("/v1/quotations", json=PAYLOAD)
    lookup = client.get("/v1/quotations/by-key/QT-2026-000001:V1")

    assert first.status_code == second.status_code == lookup.status_code == 200
    assert (
        first.json()["external_id"]
        == second.json()["external_id"]
        == lookup.json()["external_id"]
    )


def test_save_then_timeout_persists_before_failure(tmp_path) -> None:
    store.configure(tmp_path / "mock.sqlite3")
    client = TestClient(app, raise_server_exceptions=False)
    client.post("/admin/failure-mode", json={"mode": "SAVE_THEN_TIMEOUT"})

    response = client.post("/v1/quotations", json=PAYLOAD)
    lookup = client.get("/v1/quotations/by-key/QT-2026-000001:V1")

    assert response.status_code == 504
    assert lookup.status_code == 200
    assert lookup.json()["external_id"] == "MQ-000001"


def test_http_provider_maps_timeout_response_and_can_reconcile(tmp_path) -> None:
    store.configure(tmp_path / "mock.sqlite3")
    client = TestClient(app)
    provider = HttpQuotationProvider(client)
    client.post("/admin/failure-mode", json={"mode": "SAVE_THEN_TIMEOUT"})

    try:
        provider.create(PAYLOAD)
    except ProviderTimeout:
        pass
    else:
        raise AssertionError("504 must map to ProviderTimeout")

    assert (
        provider.find_by_key(PAYLOAD["idempotency_key"])["external_id"] == "MQ-000001"
    )


def test_create_rejects_malformed_payload(tmp_path) -> None:
    store.configure(tmp_path / "mock.sqlite3")
    response = TestClient(app).post(
        "/v1/quotations", json={"idempotency_key": "only-key"}
    )

    assert response.status_code == 422
