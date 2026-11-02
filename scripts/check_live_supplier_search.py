"""Read-only evaluation of live supplier inventory and verified knowledge."""
import json
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select, text

from app.clock import SystemBangkokClock
from app.config import get_settings
from app.domain.matching import select_offer
from app.domain.schemas import RequirementSet
from app.persistence.db import create_engine_from_settings, create_session_factory
from app.persistence.models import CatalogueVersion
from app.services.decisions import EnquiryDecisionService
from app.services.knowledge_rollout import selection_snapshot
from app.services.supplier_catalogue import supplier_offers


def main():
    settings = get_settings()
    factory = create_session_factory(create_engine_from_settings(settings))
    scenarios = {
        "monthly_3000_two": {"category": "Printer", "quantity": 2,
            "extra_constraints": {"monthly_print_volume": 3000}},
        "monthly_5000_two": {"category": "Printer", "quantity": 2,
            "extra_constraints": {"monthly_print_volume": 5000}},
        "mouse_two": {"category": "Mouse", "quantity": 2},
    }
    report = {"checked_at": datetime.now(timezone.utc).isoformat(),
        "read_only": True, "normalized_requirements_only": True,
        "quotation_provider": settings.quotation_provider, "scenarios": {}}
    with factory() as session:
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        version = session.scalar(select(CatalogueVersion).where(CatalogueVersion.is_current.is_(True)))
        report["catalogue_version_id"] = version.id
        for label, values in scenarios.items():
            requirement = RequirementSet(request_type="SPECIFICATION", **values)
            products = EnquiryDecisionService._query_catalogue(session, version.id, requirement)
            results = {}
            for enabled in (False, True):
                result = select_offer(requirement,
                    EnquiryDecisionService._catalogue_offers(session, products, use_knowledge=enabled),
                    supplier_offers(session, products, include_unmapped=True, use_knowledge=enabled),
                    SystemBangkokClock().now())
                results["enhanced" if enabled else "baseline"] = {
                    **selection_snapshot(result),
                    "candidates": [row.model_dump(mode="json") for row in result.candidates],
                }
            report["scenarios"][label] = {"requirements": values, "results": results}
    output = Path(".tmp/live-supplier-search.json")
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({name: {mode: {key: result[key] for key in
        ("status", "selected_product_id", "eligible_product_ids")}
        for mode, result in scenario["results"].items()}
        for name, scenario in report["scenarios"].items()}))
    print(f"Report: {output}")


if __name__ == "__main__":
    main()
