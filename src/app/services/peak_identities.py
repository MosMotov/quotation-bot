from hashlib import sha256

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.persistence.models import PeakIdentityMapping
from app.services.peak import PeakError


class PeakCustomerLookup:
    def __init__(self, factory, account_key, provider):
        self.factory, self.account_key, self.provider = factory, account_key, provider

    def __call__(self, email):
        key = (email or "").strip().casefold()
        with self.factory() as session:
            identity = session.scalar(select(PeakIdentityMapping.peak_id).where(
                PeakIdentityMapping.provider == "PEAK",
                PeakIdentityMapping.account_key == self.account_key,
                PeakIdentityMapping.kind == "CONTACT",
                PeakIdentityMapping.internal_key == key,
            ))
        if not identity:
            raise PeakError("Configure the customer's PEAK contact mapping before preparing a quotation")
        contact = self.provider._contact_by_id(identity)
        name = contact.get("name")
        if not isinstance(name, str) or not name.strip():
            raise PeakError("The mapped PEAK contact has no customer name")
        return name.strip()


class PeakIdentityResolver:
    def __init__(self, provider, account_key):
        self.provider, self.account_key = provider, account_key

    def resolve(self, session, kind, key, values, now):
        lock = int.from_bytes(sha256(f"PEAK:{self.account_key}:{kind}:{key}".encode()).digest()[:8], signed=True)
        session.execute(select(func.pg_advisory_xact_lock(lock)))
        conditions = (PeakIdentityMapping.provider == "PEAK", PeakIdentityMapping.account_key == self.account_key,
                      PeakIdentityMapping.kind == kind, PeakIdentityMapping.internal_key == key)
        existing = session.scalar(select(PeakIdentityMapping).where(*conditions))
        if existing:
            return existing.peak_id
        code = (key if kind == "PRODUCT" and len(key) <= 16 else
                kind[0] + sha256(f"{kind}:{key}".encode()).hexdigest()[:15].upper())
        if kind == "CONTACT":
            row = self.provider.find_contact(key, code)
        else:
            row = self.provider.find_identity_by_code(kind, key)
            if row is None and code != key:
                row = self.provider.find_identity_by_code(kind, code)
        if row is None:
            row = self.provider.create_identity(kind, {**values, "code": code})
        if not row.get("id") or not row.get("code"):
            raise PeakError("PEAK contact/product identity is incomplete")
        session.execute(insert(PeakIdentityMapping).values(
            provider="PEAK", account_key=self.account_key, kind=kind, internal_key=key,
            peak_id=row["id"], peak_code=row["code"], created_at=now, updated_at=now))
        return row["id"]
