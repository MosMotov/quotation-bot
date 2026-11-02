"""Evaluate normalized business scenarios only in a verified migration clone."""
import argparse
import json
import os
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url

from app.clock import SystemBangkokClock
from app.config import get_settings
from app.domain.schemas import RequirementSet
from app.persistence.db import create_session_factory
from app.persistence.models import (CatalogueKnowledgeLink, CatalogueProduct, CatalogueVersion,
    EnquiryRequirement, SupplierImport, SupplierObservation, SupplierProduct)
from app.services.decisions import EnquiryDecisionService


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    rehearsal = json.loads(args.report.read_text(encoding="utf-8"))
    name = rehearsal["clone_database"]
    source_url = make_url(get_settings().database_url)
    if (not name.startswith("quotation_knowledge_rehearsal_") or name == source_url.database or
            not rehearsal.get("restore_verified") or not rehearsal.get("backfill_preserves_business_rows")):
        raise ValueError("A verified separate migration clone is required")
    engine = create_engine(source_url.set(database=name))
    factory = create_session_factory(engine)
    # Process-local flags; no live environment files or workers are changed.
    os.environ["SUPPLIER_KNOWLEDGE_MODE"] = "shadow"
    os.environ["SUPPLIER_KNOWLEDGE_CATEGORIES"] = ""
    get_settings.cache_clear()
    with factory() as session:
        products = session.scalars(select(CatalogueProduct).join(CatalogueVersion,
            CatalogueVersion.id == CatalogueProduct.catalogue_version_id).where(CatalogueVersion.is_current.is_(True))).all()
        links = dict(session.execute(select(CatalogueKnowledgeLink.catalogue_product_id,
            CatalogueKnowledgeLink.product_id)).all())
        mappings = {(row.supplier_id, row.sku_normalized): row for row in session.scalars(select(SupplierProduct))}
        observations = session.scalars(select(SupplierObservation).join(SupplierImport,
            SupplierImport.id == SupplierObservation.supplier_import_id).where(
            SupplierImport.is_current.is_(True), SupplierImport.status == "COMPLETED").order_by(
            SupplierObservation.source_timestamp.desc().nulls_last(), SupplierObservation.id.desc())).all()
        latest = {}
        for row in observations:
            latest.setdefault((row.supplier_id, row.sku_normalized), row)
    current_identities = {links[row.id] for row in products}
    scenarios = {
        "printers_two": {"category": "Printer", "quantity": 2},
        "printers_monthly_3000_two": {"category": "Printer", "quantity": 2,
            "extra_constraints": {"monthly_print_volume": 3000}},
        "dell_printers_four": {"category": "Printer", "brand": "Dell", "quantity": 4},
        "razer_mouse_one": {"category": "Mouse", "brand": "Razer", "quantity": 1},
        "mice_two": {"category": "Mouse", "quantity": 2},
        "dell_mice_two": {"category": "Mouse", "brand": "Dell", "quantity": 2},
    }
    represented = {row["category"] for row in scenarios.values() if not row.get("brand") and not row.get("extra_constraints")}
    for category in sorted({row.category for row in products} - represented):
        scenarios[f"category_{category.casefold().replace(' ', '_')}"] = {"category": category, "quantity": 2}
    reports = {}
    norm = lambda value: " ".join((value or "").split()).casefold()
    def possible_category(actual, wanted):
        return (norm(actual) in {"", "unknown", "unclassified", norm(wanted)} or
                (norm(actual) == "accessory" and norm(wanted) == "mouse"))
    for label, values in scenarios.items():
        requirement = RequirementSet(request_type="SPECIFICATION", **values)
        relevant = [row for row in products if row.lifecycle == "Active" and
            possible_category(row.category, requirement.category) and
            (not requirement.brand or row.brand is None or norm(row.brand) == norm(requirement.brand))]
        relevant_skus = {row.sku_normalized for row in relevant}
        relevant_identities = {links[row.id] for row in relevant}
        expected = set()
        for pair, row in latest.items():
            mapping = mappings.get(pair)
            unresolved = (mapping is None or mapping.mapping_status != "MATCHED" or
                          mapping.product_id not in current_identities)
            if row.sku_normalized in relevant_skus or unresolved or mapping.product_id in relevant_identities:
                expected.add(row.id)
        service = EnquiryDecisionService(factory, SystemBangkokClock(), parser=SimpleNamespace(
            parser_type="SHADOW_REHEARSAL", parser_version="1", parse_many=lambda source: [requirement]))
        started = perf_counter()
        result = service.process_enquiry({"request_id": f"SHADOW-REHEARSAL-{label}-{uuid4().hex}", "body": label})
        elapsed = perf_counter() - started
        with factory() as session:
            record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == result.enquiry_item_id))
            rollout = record.raw_extraction_json["supplier_knowledge_rollout"]
        actual = set(rollout["enhanced"]["candidate_observation_ids"])
        reports[label] = {"seconds": round(elapsed, 3), "requirements": values,
            "catalogue_products": len(relevant), "expected_supplier_observations": len(expected),
            "missing_observation_ids": sorted(expected - actual), "unexpected_observation_ids": sorted(actual - expected),
            "rollout": rollout}
    output = args.report.parent / f"shadow-report-{uuid4().hex[:12]}.json"
    output.write_text(json.dumps({"clone_database": name, "normalized_requirements_only": True,
        "manufacturer_enrichment_run": False, "scenarios": reports}, indent=2), encoding="utf-8")
    print(json.dumps({label: {"seconds": row["seconds"], "catalogue": row["catalogue_products"],
        "expected_candidates": row["expected_supplier_observations"], "missing": len(row["missing_observation_ids"]),
        "unexpected": len(row["unexpected_observation_ids"]), "baseline": row["rollout"]["baseline"]["status"],
        "enhanced": row["rollout"]["enhanced"]["status"]} for label, row in reports.items()}))
    if any(row["missing_observation_ids"] or row["unexpected_observation_ids"] for row in reports.values()):
        raise RuntimeError(f"Candidate coverage differs; inspect {output}")
    print(f"Report: {output}")
    engine.dispose()


if __name__ == "__main__":
    main()
