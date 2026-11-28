from datetime import timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.persistence.models import PeakIdentityMapping
from app.services.peak import PeakError
from app.services.peak_identities import PeakIdentityResolver
from app.domain.peak import PeakQuotationRequest, tax_totals
from app.clock import BANGKOK


def peak_account_key(settings):
    if settings.quotation_provider == "PEAK_MOCK":
        return "demo"
    if not settings.peak_account_key or not settings.peak_account_key.strip():
        raise PeakError("PEAK_ACCOUNT_KEY is required; use a stable, unique business identifier")
    account = settings.peak_account_key.strip()
    return f"UAT:{account}" if settings.peak_environment == "UAT" else account


class PeakPayloadBuilder:
    def __init__(self, settings, provider=None):
        self.settings = settings
        self.account_key = peak_account_key(settings)
        self.resolver = (PeakIdentityResolver(provider, self.account_key)
                         if provider is not None and settings.quotation_provider == "PEAK"
                         and settings.peak_environment == "UAT" and settings.peak_auto_create_identities else None)

    def _identity(self, session, kind, key, now, values=None):
        if not key:
            raise PeakError(f"PEAK {kind} has no internal identity; complete customer/product data")
        provider = self.settings.quotation_provider
        conditions = (PeakIdentityMapping.provider == provider,
                      PeakIdentityMapping.account_key == self.account_key,
                      PeakIdentityMapping.kind == kind, PeakIdentityMapping.internal_key == key)
        row = session.scalar(select(PeakIdentityMapping).where(*conditions))
        if row:
            return row.peak_id
        if self.resolver is not None:
            return self.resolver.resolve(session, kind, key, values, now)
        if provider != "PEAK_MOCK":
            if kind == "PRODUCT":
                return None
            raise PeakError(f"Missing PEAK {kind} mapping for {key}; configure it before creating a quotation")
        peak_id = str(uuid5(NAMESPACE_URL, f"quotation-demo:{kind}:{key}"))
        session.execute(insert(PeakIdentityMapping).values(provider=provider, account_key=self.account_key,
            kind=kind, internal_key=key, peak_id=peak_id, created_at=now, updated_at=now)
            .on_conflict_do_nothing(index_elements=["provider", "account_key", "kind", "internal_key"]))
        return session.scalar(select(PeakIdentityMapping.peak_id).where(*conditions))

    def build(self, session, version, enquiry, lines, reference):
        settings = self.settings
        from app.services.production_prices import production_prices_required, validate_quotation_prices
        if production_prices_required(settings):
            validate_quotation_prices(session, version.id, settings)
        for line in lines:
            if line.quantity <= 0 or line.unit_selling_price <= 0:
                raise PeakError("PEAK quantity and selling price must be positive")
            if line.line_total != line.unit_selling_price * line.quantity:
                raise PeakError("Quotation line total does not match its selling price and quantity")
        subtotal = sum((line.line_total for line in lines), Decimal("0"))
        vat, total = tax_totals(subtotal, version.tax_status, version.vat_type)
        if (subtotal != version.line_total or version.grand_total is None
                or total != version.grand_total or vat != version.vat_amount):
            raise PeakError("PEAK amounts do not match the quotation version shown for approval")
        contact_key = (enquiry.customer_email or "").strip().casefold()
        if not contact_key and settings.quotation_provider == "PEAK_MOCK":
            contact_key = "demo:" + (version.customer_name or enquiry.request_id)
        contact = None
        if self.resolver is not None:
            name = (version.customer_name or enquiry.customer_name or "").strip()
            if not name or len(name) > 256 or "@" not in contact_key or len(contact_key) > 64 or any(c.isspace() for c in contact_key):
                raise PeakError("Complete the customer's name and valid email before sending to PEAK UAT")
            if any(not line.sku.strip() or not line.description or len(line.description) > 256 for line in lines):
                raise PeakError("PEAK requires a product SKU and description of at most 256 characters")
            contact = {"name": name, "type": 7, "contactEmail": contact_key}
            if len(contact_key) <= 32:
                contact["email"] = contact_key
        contact_id = self._identity(session, "CONTACT", contact_key, version.created_at, contact)
        identities = {}
        # Transaction-scoped identity locks must be acquired in the same order across quotations.
        for line in sorted(lines, key=lambda row: row.sku.strip().upper()):
            if getattr(line, "manual_item_id", None) is not None:
                continue
            sku = line.sku.strip().upper()
            if sku in identities:
                continue
            values = {"name": line.description[:256], "description": line.description[:256], "sellVatType": version.vat_type}
            identities[sku] = self._identity(session, "PRODUCT", sku, version.created_at, values)
        products = []
        for line in lines:
            products.append({"productId": None if getattr(line, "manual_item_id", None) is not None else identities[line.sku.strip().upper()],
                "description": line.description, "quantity": line.quantity,
                "price": line.unit_selling_price, "discount": "0", "vatType": version.vat_type})
        issued = version.created_at.astimezone(BANGKOK).date()
        payload = {"peakQuotations": {"quotations": [{
            "issuedDate": issued.strftime("%Y%m%d"),
            "dueDate": (issued + timedelta(days=settings.peak_quotation_valid_days)).strftime("%Y%m%d"),
            "contactId": contact_id, "reference": reference,
            "remark": "Quotation generated by MOS", "taxStatus": version.tax_status,
            "discountTotal": "0", "tags": ["MOS", "API"], "status": "Draft", "products": products,
        }]}}
        return PeakQuotationRequest.model_validate(payload).wire_payload()
