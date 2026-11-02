import hashlib
import hmac
import logging
import re
import time
from datetime import timezone
from threading import Lock
from uuid import UUID

import httpx
from app.domain.peak import PeakQuotationRequest
from app.clock import SystemBangkokClock

logger = logging.getLogger(__name__)


class PeakError(ValueError):
    pass


class PeakRetryableError(httpx.HTTPError):
    pass


class PeakUnknownOutcome(TimeoutError):
    pass


def peak_signature(connect_id, timestamp):
    return hmac.new(connect_id.encode(), timestamp.encode(), hashlib.sha1).hexdigest()


class PeakQuotationProvider:
    def __init__(self, client, *, connect_id, connect_key, user_token, name="PEAK",
                 now=None, monotonic=time.monotonic, token_credential_field="connectKey",
                 strict_reference=False):
        if not all((connect_id, connect_key, user_token)):
            raise PeakError("PEAK Connect ID, Connect Key and User Token are required")
        self.client = client
        self.connect_id, self.connect_key, self.user_token = connect_id, connect_key, user_token
        self.name, self.now, self.monotonic = name, now or SystemBangkokClock().now, monotonic
        self._token, self._expires_at = None, 0
        self._lock = Lock()
        if token_credential_field not in {"connectKey", "password"}:
            raise PeakError("Invalid PEAK token credential field")
        self.token_credential_field, self.strict_reference = token_credential_field, strict_reference

    def authenticate(self):
        self._client_token()

    def check_access(self):
        self.authenticate()
        for family in ("Contacts", "Products"):
            body = self._resource_request("GET", family, params={"page": 1, "limit": 1})
            self._rows(body, family)
        self.find_by_key("MOS-UAT-PREFLIGHT")

    def _headers(self):
        timestamp = self.now().astimezone(timezone.utc).strftime("%Y%m%d%H%M%S")
        return {"Content-Type": "application/json", "Time-Stamp": timestamp,
                "Time-Signature": peak_signature(self.connect_id, timestamp)}

    def _message(self, value):
        message = str(value)
        for secret in (self.connect_id, self.connect_key, self.user_token, self._token):
            if secret:
                message = message.replace(secret, "[redacted]")
        return message[:1000]

    def _decode(self, response, *, creating=False):
        if response.status_code == 429:
            raise PeakRetryableError("PEAK rate limit; retry later")
        if response.status_code >= 500:
            error = PeakUnknownOutcome if creating else PeakRetryableError
            raise error(f"PEAK HTTP {response.status_code}")
        if response.status_code >= 400:
            raise PeakError(f"PEAK HTTP {response.status_code}; check credentials and request")
        try:
            return response.json()
        except ValueError:
            error = PeakUnknownOutcome if creating else PeakRetryableError
            raise error("PEAK returned an invalid JSON response") from None

    def _check_code(self, value, *, creating=False):
        if value.get("resCode") is None:
            error = PeakUnknownOutcome if creating else PeakRetryableError
            raise error("PEAK response has no result code")
        if str(value.get("resCode")) == "200":
            return
        code = self._message(value.get("resCode", "missing"))
        message = self._message(value.get("resDesc", "Invalid PEAK response"))
        if code in {"429", "500", "503"}:
            error = PeakUnknownOutcome if creating and code != "429" else PeakRetryableError
            raise error(f"PEAK result {code}: {message}")
        raise PeakError(f"PEAK result {code}: {message}")

    def _client_token(self):
        with self._lock:
            if self._token and self.monotonic() < self._expires_at:
                return self._token
            try:
                envelope = "PeakClientToken" if self.token_credential_field == "password" else "peakClientToken"
                response = self.client.post("/api/v1/ClientToken", headers=self._headers(),
                    json={envelope: {"connectId": self.connect_id, self.token_credential_field: self.connect_key}})
            except httpx.TransportError:
                raise PeakRetryableError("PEAK token endpoint is unavailable") from None
            body = self._decode(response)
            data = body.get("PeakClientToken", {}) if isinstance(body, dict) else {}
            if not isinstance(data, dict):
                raise PeakRetryableError("PEAK returned an invalid token envelope")
            self._check_code(data)
            token = data.get("token")
            if not isinstance(token, str) or not token:
                raise PeakRetryableError("PEAK did not return a Client Token")
            self._token = token
            self._expires_at = self.monotonic() + 23 * 60 * 60
            return token

    def _resource_request(self, method, resource, *, payload=None, params=None, reference=None):
        token = self._client_token()
        headers = {**self._headers(), "User-Token": self.user_token, "Client-Token": token}
        started = self.monotonic()
        try:
            response = self.client.request(method, f"/api/v1/{resource}", headers=headers,
                params=params, json=payload if method == "POST" else None)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise PeakRetryableError("PEAK connection failed before sending the request") from None
        except httpx.TransportError:
            error = PeakUnknownOutcome if method == "POST" else PeakRetryableError
            raise error("PEAK response was lost; reconcile by reference before creating again") from None
        logger.info("PEAK %s /api/v1/%s reference=%s HTTP=%s duration_ms=%s",
                    method, resource, reference, response.status_code, int((self.monotonic() - started) * 1000))
        data = self._decode(response, creating=method == "POST")
        if not isinstance(data, dict):
            error = PeakUnknownOutcome if method == "POST" else PeakRetryableError
            raise error("PEAK returned an invalid API response")
        family = resource.split("/")[0]
        body = data.get("Peak" + family, data.get("peak" + family, {}))
        if not isinstance(body, dict):
            error = PeakUnknownOutcome if method == "POST" else PeakRetryableError
            raise error("PEAK returned an invalid API envelope")
        singular = {"Quotations": "quotation", "Contacts": "contact", "Products": "product"}.get(family)
        if (method == "GET" and singular and str(body.get("resCode")) in {"400", "404"}
                and re.search(rf"\b{singular}s?\b.*\bnot found\b", str(body.get("resDesc", "")), re.I)
                and not body.get(family.lower())):
            total_field = {"Quotations": "totalQuotation", "Contacts": "totalContact", "Products": "totalProduct"}[family]
            return {family.lower(): [], total_field: 0, "resCode": "200"}
        self._check_code(body, creating=method == "POST")
        return body

    def _rows(self, body, family, *, creating=False):
        error = PeakUnknownOutcome if creating else PeakRetryableError
        rows = body.get(family.lower())
        if not isinstance(rows, list):
            raise error("PEAK returned an invalid API list")
        for row in rows:
            if not isinstance(row, dict):
                raise error("PEAK returned an invalid API row")
            if family == "Quotations" or "resCode" in row:
                self._check_code(row, creating=creating)
        return rows

    def _request(self, method, *, payload=None, reference=None):
        body = self._resource_request(method, "Quotations", payload=payload, reference=reference,
                                      params={"reference": reference} if method == "GET" else None)
        return self._rows(body, "Quotations", creating=method == "POST")

    def _list_rows(self, family, **query):
        seen, rows, expected_total = set(), [], None
        total_field = {"Quotations": "totalQuotation", "Contacts": "totalContact", "Products": "totalProduct"}[family]
        for page in range(1, 1001):
            body = self._resource_request("GET", family + "/list", params={**query, "limit": 100, "page": page})
            batch = self._rows(body, family)
            total = body.get(total_field)
            if type(total) is not int or total < 0:
                raise PeakRetryableError("PEAK pagination has no valid total; cannot verify absence")
            if expected_total is not None and total != expected_total:
                raise PeakRetryableError("PEAK pagination total changed during lookup")
            expected_total = total
            for row in batch:
                identity = row.get("id")
                if not isinstance(identity, str) or not identity or identity in seen:
                    raise PeakRetryableError("PEAK pagination returned a missing or repeated ID")
                seen.add(identity)
            rows.extend(batch)
            if len(rows) > total:
                raise PeakRetryableError("PEAK pagination returned more rows than its total")
            if len(rows) == total:
                return rows
            if not batch:
                raise PeakRetryableError("PEAK pagination ended before its reported total")
        raise PeakRetryableError("PEAK pagination exceeded its page limit")

    @staticmethod
    def _identity_result(row):
        try:
            identity = str(UUID(row.get("id", "")))
        except (ValueError, TypeError, AttributeError):
            raise PeakUnknownOutcome("PEAK returned an invalid contact/product ID") from None
        if not isinstance(row.get("code"), str) or not row["code"].strip():
            raise PeakUnknownOutcome("PEAK returned no contact/product code")
        return {**row, "id": identity}

    def find_identity_by_code(self, kind, code):
        family = {"CONTACT": "Contacts", "PRODUCT": "Products"}[kind]
        body = self._resource_request("GET", family, params={"code": code})
        rows = self._rows(body, family)
        if not rows:
            return None
        if len(rows) != 1 or str(rows[0].get("code", "")).strip().casefold() != code.casefold():
            raise PeakError("PEAK contact/product code lookup is ambiguous or ignored its filter")
        return self._identity_result(rows[0])

    def _contact_by_id(self, identity):
        body = self._resource_request("GET", "Contacts", params={"id": identity})
        rows = self._rows(body, "Contacts")
        if len(rows) != 1 or rows[0].get("id") != identity:
            raise PeakRetryableError("PEAK contact detail could not verify its requested ID")
        return self._identity_result(rows[0])

    @staticmethod
    def _contact_emails(row):
        return {str(row.get(field) or "").strip().casefold() for field in ("email", "contactEmail")}

    def find_contact(self, email, code):
        email = email.strip().casefold()
        row = self.find_identity_by_code("CONTACT", code)
        if row is not None:
            if email not in self._contact_emails(row):
                raise PeakError("PEAK customer code belongs to a different email; verify its mapping")
            return row
        listed = self._list_rows("Contacts", searchText=email, status=0)
        if sum(email in self._contact_emails(row) for row in listed) > 1:
            raise PeakError("PEAK customer email lookup is ambiguous; configure an explicit mapping")
        rows = []
        for row in listed:
            matches = email in self._contact_emails(row)
            if not matches and "email" in row and "contactEmail" in row:
                continue
            # Contact list responses may omit code and the person's contact email.
            if not row.get("code") or not matches:
                row = self._contact_by_id(row["id"])
            if email in self._contact_emails(row):
                rows.append(row)
        if len(rows) > 1:
            raise PeakError("PEAK customer email lookup is ambiguous; configure an explicit mapping")
        return self._identity_result(rows[0]) if rows else None

    def create_identity(self, kind, values):
        family = {"CONTACT": "Contacts", "PRODUCT": "Products"}[kind]
        envelope = ("Peak" if self.token_credential_field == "password" else "peak") + family
        body = self._resource_request("POST", family, payload={envelope: {family.lower(): [values]}})
        rows = self._rows(body, family, creating=True)
        if len(rows) != 1:
            raise PeakUnknownOutcome("PEAK did not return exactly one created contact/product")
        row = self._identity_result(rows[0])
        if row["code"].strip().casefold() != values["code"].casefold():
            raise PeakUnknownOutcome("PEAK returned a different contact/product code; reconcile before retry")
        return row

    @staticmethod
    def _result(row, reference):
        if not isinstance(row.get("id"), str) or not row["id"]:
            raise PeakUnknownOutcome("PEAK response has no quotation ID; reconcile before retry")
        return {"external_id": row["id"], "external_code": row.get("code"),
                "status": row.get("status", "Unknown"), "idempotency_key": reference,
                "document_link": row.get("documentLink"), "online_view_link": row.get("onlineViewLink"),
                "provider_response": row}

    def create(self, payload):
        payload = PeakQuotationRequest.model_validate(payload).wire_payload()
        reference = payload["peakQuotations"]["quotations"][0]["reference"]
        rows = self._request("POST", payload=payload, reference=reference)
        if len(rows) != 1:
            raise PeakUnknownOutcome("PEAK did not return exactly one created quotation")
        return self._result(rows[0], reference)

    def find_by_key(self, key):
        rows = self._request("GET", reference=key)
        if not rows:
            return None
        # Older UAT versions may ignore the reference filter on the detail endpoint.
        if self.strict_reference and (len(rows) != 1 or rows[0].get("reference") != key):
            listed = self._list_rows("Quotations", searchText=key, status=0)
            if any(not isinstance(row.get("reference"), str) for row in listed):
                raise PeakRetryableError("PEAK quotation search omitted a reference; cannot verify absence")
            rows = [row for row in listed if row["reference"] == key]
            if not rows:
                return None
        if len(rows) != 1 or rows[0].get("reference", key) != key:
            raise PeakError("PEAK reference lookup is ambiguous; manual reconciliation required")
        return self._result(rows[0], key)
