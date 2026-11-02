"""Import PEAK contact/product identities without making external API requests."""
import argparse
import json
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.dialects.postgresql import insert

from app.clock import SystemBangkokClock
from app.config import get_settings
from app.persistence.db import create_engine_from_settings, create_session_factory
from app.persistence.models import PeakIdentityMapping
from app.services.peak_payload import peak_account_key


class ContactMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=1)
    id: UUID
    code: str | None = None


class ProductMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku: str = Field(min_length=1)
    id: UUID
    code: str | None = None


class MappingFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    contacts: list[ContactMapping] = Field(default_factory=list)
    products: list[ProductMapping] = Field(default_factory=list)


def import_mappings(factory, settings, payload, now):
    mappings = MappingFile.model_validate(payload)
    account_key = peak_account_key(settings)
    rows = []
    seen = set()
    for kind, entries in (("CONTACT", mappings.contacts), ("PRODUCT", mappings.products)):
        for entry in entries:
            key = entry.email.strip().casefold() if kind == "CONTACT" else entry.sku.strip().upper()
            if not key or (kind == "CONTACT" and ("@" not in key or " " in key)):
                raise ValueError(f"Invalid {kind} identity")
            if (kind, key) in seen:
                raise ValueError(f"Duplicate {kind} mapping for {key}")
            seen.add((kind, key))
            rows.append(dict(provider=settings.quotation_provider, account_key=account_key,
                kind=kind, internal_key=key, peak_id=str(entry.id), peak_code=entry.code,
                created_at=now, updated_at=now))
    with factory.begin() as session:
        for row in rows:
            statement = insert(PeakIdentityMapping).values(**row)
            session.execute(statement.on_conflict_do_update(
                index_elements=["provider", "account_key", "kind", "internal_key"],
                set_={"peak_id": statement.excluded.peak_id, "peak_code": statement.excluded.peak_code,
                      "updated_at": now}))
    return len(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", help="JSON file containing contacts and products")
    args = parser.parse_args()
    settings = get_settings()
    with open(args.file, encoding="utf-8-sig") as source:
        payload = json.load(source)
    engine = create_engine_from_settings(settings)
    try:
        count = import_mappings(create_session_factory(engine), settings, payload, SystemBangkokClock().now())
        print(f"Imported {count} mappings for {settings.quotation_provider}:{peak_account_key(settings)}")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
