"""Run the real Telegram interpreter and read-only matching, without sending messages."""
import json
import argparse
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select, text

from app.clock import SystemBangkokClock
from app.config import get_settings
from app.domain.catalogue_contract import normalize_requirements
from app.domain.matching import select_offer
from app.domain.schemas import RequirementSet
from app.parsers.codex_telegram import CodexTelegramParser
from app.persistence.db import create_engine_from_settings, create_session_factory
from app.persistence.models import CatalogueVersion
from app.services.decisions import EnquiryDecisionService
from app.services.knowledge_rollout import selection_snapshot
from app.services.supplier_catalogue import supplier_offers


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--replay", type=Path, help="Replay saved real-interpreter output without another model call")
    args = cli.parse_args()
    previous = json.loads(args.replay.read_text(encoding="utf-8")) if args.replay else None
    settings = get_settings()
    factory = create_session_factory(create_engine_from_settings(settings))
    parser = CodexTelegramParser(settings.codex_cli_path, settings.codex_timeout_seconds,
        model=settings.codex_enquiry_model, reasoning_effort=settings.codex_enquiry_reasoning_effort)
    with factory() as session:
        session.execute(text("SET TRANSACTION READ ONLY"))
        version = session.scalar(select(CatalogueVersion.id).where(CatalogueVersion.is_current.is_(True)))
        context = EnquiryDecisionService._catalogue_context(session, version)
    cases = {
        "printer_monthly": "ขอราคาปริ้นเตอร์ ที่พิมพ์ได้ 3000 แผ่นต่อเดือนต่อเครื่อง จำนวน 2 เครื่อง",
        "dell_printer": "ขอราคาปริ้นเตอร์ dell 4 เครื่อง",
        "razer_mouse": "ขอราคาเมาส์ razor จำนวน 2 ตัว",
        "mouse_plain": "ขอราคาเมาส์ จำนวน 2 ตัว",
        "razer_correct": "ขอราคาเมาส์ Razer จำนวน 2 ตัว",
    }
    report = {"checked_at": datetime.now(timezone.utc).isoformat(), "messages_sent": False,
        "database_read_only": True, "cases": {}}
    output = Path(".tmp/live-thai-enquiries-replay.json" if previous else ".tmp/live-thai-enquiries.json")
    report["replayed_parser_output"] = str(args.replay) if args.replay else None
    for label, message in cases.items():
        if previous:
            if previous["cases"][label]["message"] != message:
                raise ValueError("Replay message differs from the case being evaluated")
            plan = previous["cases"][label]["plan"]
        else:
            plan = parser.interpret({"message": message, "catalogue_context": context})
        row = {"message": message, "plan": plan, "selections": []}
        with factory() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            for item in plan["requirements"]:
                requirement = normalize_requirements(RequirementSet.model_validate(item), context)
                products = EnquiryDecisionService._query_catalogue(session, version, requirement)
                selection = select_offer(requirement,
                    EnquiryDecisionService._catalogue_offers(session, products, use_knowledge=True),
                    supplier_offers(session, products, exact_sku=requirement.exact_sku,
                        include_unmapped=requirement.request_type.value != "EXACT_SKU", use_knowledge=True),
                    SystemBangkokClock().now())
                row["selections"].append({"requirements": requirement.model_dump(mode="json"),
                    **selection_snapshot(selection)})
        report["cases"][label] = row
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"case": label, "intent": plan["intent"], "selections": [
            {"status": result["status"], "selected_product_id": result["selected_product_id"],
             "eligible_products": len(result["eligible_product_ids"])} for result in row["selections"]]}), flush=True)
    print(f"Report: {output}")


if __name__ == "__main__":
    main()
