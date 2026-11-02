"""Exercise real enriched inventory through quote preview/approval in a new clone."""
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.clock import SystemBangkokClock
from app.config import get_settings
from app.domain.schemas import RequirementSet
from app.persistence.db import create_session_factory
from app.services.decisions import EnquiryDecisionService
from app.services.documents import QuotationDocumentService
from app.services.quotations import QuotationService


def main():
    source = make_url(get_settings().database_url)
    if source.host not in {"localhost", "127.0.0.1"} or source.port != 5432:
        raise ValueError("Local PostgreSQL required")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    name = "quotation_enriched_quote_" + stamp
    output = Path(".tmp") / name
    output.mkdir(parents=True, exist_ok=False)
    state = {"clone_database": name, "phase": "dump", "normalized_requirements_only": True}
    def checkpoint(phase):
        state["phase"] = phase
        (output / "report.json").write_text(json.dumps(state, indent=2, default=str), encoding="utf-8")
        print(phase, flush=True)
    checkpoint("dump")
    with (output / "database.dump").open("wb") as archive:
        subprocess.run(["docker", "compose", "exec", "-T", "postgres", "pg_dump", "-U", source.username,
            "-d", source.database, "-Fc", "--no-owner"], stdout=archive, check=True, timeout=300)
    admin = create_engine(source.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    checkpoint("restore")
    with (output / "database.dump").open("rb") as archive:
        subprocess.run(["docker", "compose", "exec", "-T", "postgres", "pg_restore", "-U", source.username,
            "-d", name, "--no-owner", "--no-acl", "--exit-on-error"], stdin=archive, check=True, timeout=300)
    os.environ["DATABASE_URL"] = source.set(database=name).render_as_string(hide_password=False)
    os.environ["SUPPLIER_KNOWLEDGE_MODE"] = "active"
    os.environ["SUPPLIER_KNOWLEDGE_CATEGORIES"] = ""
    get_settings.cache_clear()
    if get_settings().quotation_provider != "PEAK_MOCK":
        raise ValueError("PEAK_MOCK required")
    engine = create_engine(source.set(database=name))
    factory = create_session_factory(engine)
    checkpoint("evaluate")
    requirement = RequirementSet(request_type="SPECIFICATION", category="Printer", quantity=2,
        extra_constraints={"monthly_print_volume": 3000})
    parser = SimpleNamespace(parser_type="NORMALIZED_LIVE_CLONE", parser_version="1",
        parse_many=lambda body: [requirement])
    decision = EnquiryDecisionService(factory, SystemBangkokClock(), parser=parser).process_enquiry({
        "request_id": "ENRICHED-QUOTE-" + stamp, "body": "Printer 3000 pages/month/device, quantity 2"})
    state["decision"] = decision.model_dump(mode="json")
    if decision.status != "OFFER_SELECTED":
        checkpoint("no_eligible_offer")
        raise ValueError("Real enriched inventory did not produce an eligible offer")
    quotes = QuotationService(factory, SystemBangkokClock())
    created = quotes.confirm_offer(decision.comparison_id)
    state["quotation"] = created.model_dump(mode="json")
    checkpoint("render")
    paths = QuotationDocumentService(factory).generate(created.version_id,
        Path("docs/Sample/04_Quotation_Template/Draft_Quotation_Template.xlsx"), output / "documents")
    state["artifacts"] = {key: str(getattr(paths, key)) for key in ("xlsx", "pdf", "preview")}
    approval = quotes.approve(created.version_id, created.content_hash, "CLONE-VALIDATION")
    state["approval"] = approval.decision
    state["provider_calls"] = False
    state["workers_started"] = False
    engine.dispose()
    with admin.connect() as connection:
        connection.execute(text(f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS false'))
    checkpoint("complete")
    print(f"Report: {output / 'report.json'}", flush=True)


if __name__ == "__main__":
    main()
