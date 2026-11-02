from __future__ import annotations

from typing import Any, Protocol
from hashlib import sha256

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock
from app.services.peak import PeakError, PeakRetryableError, PeakUnknownOutcome
from app.persistence.models import (
    Enquiry,
    ExternalAttempt,
    ExternalDocument,
    Quotation,
    QuotationLine,
    QuotationVersion,
)


ProviderTimeout = PeakUnknownOutcome


class QuotationProvider(Protocol):
    name: str

    def create(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    def find_by_key(self, key: str) -> dict[str, Any] | None: ...


class HttpQuotationProvider:
    name = "MOCK"

    def __init__(self, client: Any) -> None:
        self.client = client

    def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self.client.post("/v1/quotations", json=payload)
        if response.status_code == 504:
            raise ProviderTimeout(response.text)
        response.raise_for_status()
        return response.json()

    def find_by_key(self, key: str) -> dict[str, Any] | None:
        response = self.client.get(f"/v1/quotations/by-key/{key}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()


class ExternalQuotationService:
    def __init__(
        self, factory: sessionmaker[Session], clock: Clock, provider: QuotationProvider,
        payload_builder=None,
    ) -> None:
        self.factory, self.clock, self.provider = factory, clock, provider
        self.payload_builder = payload_builder

    def create_or_reconcile(self, version_id: int) -> ExternalDocument:
        if self.payload_builder is not None:
            lock_key = int.from_bytes(sha256(f"{self.provider.name}:{version_id}".encode()).digest()[:8], signed=True)
            with self.factory.begin() as guard:
                guard.execute(select(func.pg_advisory_xact_lock(lock_key)))
                return self._create_peak(version_id)
        key, payload = self._payload(version_id)
        with self.factory.begin() as session:
            existing = session.scalar(
                select(ExternalDocument).where(
                    ExternalDocument.provider == self.provider.name,
                    ExternalDocument.idempotency_key == key,
                )
            )
            if existing:
                return existing
        attempt_id = self._start_attempt(version_id, key, payload, "CREATE")
        try:
            response = self.provider.create(payload)
        except ProviderTimeout as exc:
            self._finish_attempt(attempt_id, "TIMEOUT", error=exc)
            reconcile_id = self._start_attempt(version_id, key, payload, "LOOKUP")
            try:
                reconciled = self.provider.find_by_key(key)
            except Exception as lookup_error:
                self._finish_attempt(reconcile_id, "HTTP_ERROR", error=lookup_error)
                raise
            if reconciled is None:
                self._finish_attempt(reconcile_id, "NOT_FOUND", error=exc)
                raise
            self._finish_attempt(reconcile_id, "RECONCILED", response=reconciled)
            return self._save_document(version_id, key, reconciled)
        except Exception as exc:
            self._finish_attempt(attempt_id, "HTTP_ERROR", error=exc)
            raise
        self._finish_attempt(attempt_id, "SUCCESS", response=response)
        return self._save_document(version_id, key, response)

    def _payload(self, version_id: int) -> tuple[str, dict[str, Any]]:
        with self.factory.begin() as session:
            version = session.get(QuotationVersion, version_id)
            quote = session.get(Quotation, version.quotation_id) if version else None
            enquiry = session.get(Enquiry, quote.enquiry_id) if quote else None
            lines = session.scalars(
                select(QuotationLine).where(
                    QuotationLine.quotation_version_id == version_id
                ).order_by(QuotationLine.line_no)
            ).all()
            if not version or not quote or not enquiry or not lines:
                raise ValueError("quotation version is incomplete")
            key = f"{quote.quote_number}:V{version.version_no}"
            if self.payload_builder is not None:
                if version.status != "APPROVED" or quote.current_version_id != version.id:
                    raise PeakError("Only the current approved quotation version can be sent to PEAK")
                from app.services.production_prices import validate_quotation_prices
                validate_quotation_prices(session, version_id, self.payload_builder.settings)
                frozen = session.scalar(select(ExternalAttempt).where(
                    ExternalAttempt.quotation_version_id == version_id,
                    ExternalAttempt.provider == self.provider.name,
                    ExternalAttempt.action == "CREATE",
                    ExternalAttempt.result.in_(["STARTED", "TIMEOUT", "UNKNOWN", "SUCCESS"]),
                ).order_by(ExternalAttempt.id))
                if frozen:
                    return key, frozen.request_summary_json
                return key, self.payload_builder.build(session, version, enquiry, lines, key)
            return key, {
                "idempotency_key": key,
                "request_id": enquiry.request_id,
                "version": version.version_no,
                "customer": {"name": version.customer_name},
                "items": [
                    {
                        "sku": line.sku,
                        "description": line.description,
                        "quantity": line.quantity,
                        "unit_price": f"{line.unit_selling_price:.2f}",
                        "line_total": f"{line.line_total:.2f}",
                    }
                    for line in lines
                ],
            }

    def _create_peak(self, version_id):
        with self.factory() as session:
            existing = session.scalar(select(ExternalDocument).where(
                ExternalDocument.provider == self.provider.name,
                ExternalDocument.quotation_version_id == version_id))
            if existing:
                return existing
            uncertain = session.scalar(select(ExternalAttempt.id).where(
                ExternalAttempt.provider == self.provider.name,
                ExternalAttempt.quotation_version_id == version_id,
                ExternalAttempt.action == "CREATE",
                ExternalAttempt.result.in_(["STARTED", "TIMEOUT", "UNKNOWN", "SUCCESS"])))
        key, payload = self._payload(version_id)
        lookup_id = self._start_attempt(version_id, key, payload, "LOOKUP")
        try:
            response = self.provider.find_by_key(key)
        except Exception as exc:
            self._finish_attempt(lookup_id, "HTTP_ERROR", error=exc)
            raise
        if response is not None:
            self._finish_attempt(lookup_id, "RECONCILED", response=response)
            return self._save_document(version_id, key, response)
        self._finish_attempt(lookup_id, "NOT_FOUND")
        if uncertain:
            raise ProviderTimeout("Previous PEAK create has an unknown outcome; lookup only, manual review before resending")
        attempt_id = self._start_attempt(version_id, key, payload, "CREATE")
        try:
            response = self.provider.create(payload)
        except PeakError as exc:
            self._finish_attempt(attempt_id, "REJECTED", error=exc)
            raise
        except PeakRetryableError as exc:
            self._finish_attempt(attempt_id, "NOT_SENT", error=exc)
            raise
        except Exception as exc:
            self._finish_attempt(attempt_id, "TIMEOUT", error=exc)
            reconcile_id = self._start_attempt(version_id, key, payload, "LOOKUP")
            try:
                reconciled = self.provider.find_by_key(key)
            except Exception as lookup_error:
                self._finish_attempt(reconcile_id, "HTTP_ERROR", error=lookup_error)
                raise
            if reconciled is None:
                self._finish_attempt(reconcile_id, "NOT_FOUND")
                raise ProviderTimeout("PEAK create outcome is unknown; manual review or reference reconciliation required") from None
            self._finish_attempt(reconcile_id, "RECONCILED", response=reconciled)
            return self._save_document(version_id, key, reconciled)
        self._finish_attempt(attempt_id, "SUCCESS", response=response)
        return self._save_document(version_id, key, response)

    def _start_attempt(
        self, version_id: int, key: str, payload: dict[str, Any], action: str
    ) -> int:
        with self.factory.begin() as session:
            number = (
                session.scalar(
                    select(func.count())
                    .select_from(ExternalAttempt)
                    .where(
                        ExternalAttempt.quotation_version_id == version_id,
                        ExternalAttempt.provider == self.provider.name,
                    )
                )
                + 1
            )
            attempt = ExternalAttempt(
                quotation_version_id=version_id,
                provider=self.provider.name,
                action=action,
                idempotency_key=key,
                attempt_no=number,
                request_summary_json=payload,
                result="STARTED",
                started_at=self.clock.now(),
            )
            session.add(attempt)
            session.flush()
            return attempt.id

    def _finish_attempt(
        self, attempt_id: int, result: str, response=None, error=None
    ) -> None:
        with self.factory.begin() as session:
            attempt = session.get(ExternalAttempt, attempt_id)
            attempt.result = result
            attempt.response_summary_json = response
            attempt.error_type = type(error).__name__ if error else None
            attempt.error_message = str(error) if error else None
            attempt.finished_at = self.clock.now()

    def _save_document(
        self, version_id: int, key: str, response: dict[str, Any]
    ) -> ExternalDocument:
        with self.factory.begin() as session:
            document_id = session.scalar(
                pg_insert(ExternalDocument)
                .values(
                    quotation_version_id=version_id,
                    provider=self.provider.name,
                    idempotency_key=key,
                    external_id=response["external_id"],
                    external_status=response["status"],
                    external_code=response.get("external_code"),
                    document_link=response.get("document_link"),
                    provider_response_json=response.get("provider_response"),
                    created_at=self.clock.now(),
                    last_reconciled_at=self.clock.now(),
                )
                .on_conflict_do_nothing(index_elements=["provider", "idempotency_key"])
                .returning(ExternalDocument.id)
            )
            if document_id is None:
                document = session.scalar(
                    select(ExternalDocument).where(
                        ExternalDocument.provider == self.provider.name,
                        ExternalDocument.idempotency_key == key,
                    )
                )
            else:
                document = session.get(ExternalDocument, document_id)
            if document is None:
                raise RuntimeError("external document upsert failed")
            return document
