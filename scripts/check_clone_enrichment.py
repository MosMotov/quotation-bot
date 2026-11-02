"""Exercise real discovery/capture/Codex handlers for one product in a verified clone.

Only explicitly selected research jobs are invoked. Copied notification, email and
quotation jobs are never claimed. This is a bounded handler smoke, not a worker.
"""
import argparse
import json
import os
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url

from app.clock import SystemBangkokClock
from app.config import get_settings
from app.jobs.product_research import ProductResearchJobs
from app.parsers.codex_datasheets import CodexDatasheetAnalyser
from app.parsers.codex_datasheet_verifier import CodexDatasheetVerifier
from app.persistence.db import create_session_factory
from app.persistence.models import Job, KnowledgeProduct, WorkflowEvent
from app.services.document_ocr import TesseractOCR
from app.services.jobs import DurableJobQueue, InfrastructureJobError
from app.services.product_knowledge import ProductKnowledgeService
from app.services.serper_search import SerperSearch


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("report", type=Path)
    parser.add_argument("--brand", required=True)
    parser.add_argument("--model", required=True)
    args = parser.parse_args()
    report = json.loads(args.report.read_text(encoding="utf-8"))
    settings = get_settings()
    source_url = make_url(settings.database_url)
    name = report["clone_database"]
    if not name.startswith("quotation_knowledge_rehearsal_") or name == source_url.database or not report.get("restore_verified"):
        raise ValueError("A verified separate clone is required")
    os.environ["SUPPLIER_KNOWLEDGE_MODE"] = "shadow"
    os.environ["SUPPLIER_KNOWLEDGE_CATEGORIES"] = ""
    get_settings.cache_clear()
    tessdata = Path("data/ocr/tessdata").resolve()
    if (tessdata / "tha.traineddata").is_file():
        os.environ["TESSDATA_PREFIX"] = str(tessdata)
    engine = create_engine(source_url.set(database=name))
    factory, clock = create_session_factory(engine), SystemBangkokClock()
    with factory() as session:
        products = session.scalars(select(KnowledgeProduct).where(
            KnowledgeProduct.brand == args.brand, KnowledgeProduct.model == args.model)).all()
        if len(products) != 1:
            raise ValueError("Select one unambiguous product identity")
        product_id = products[0].id
    directory = args.report.parent / f"enrichment-{uuid4().hex[:12]}"
    directory.mkdir()
    queue = DurableJobQueue(factory, clock)
    knowledge = ProductKnowledgeService(factory, clock, directory / "documents",
        ocr=TesseractOCR(settings.tesseract_cli_path, "eng+tha" if os.environ.get("TESSDATA_PREFIX") else settings.tesseract_languages))
    research = ProductResearchJobs(factory, clock, queue,
        SerperSearch(settings.serper_api_key, key_file=settings.serper_api_key_file, timeout_seconds=settings.serper_timeout_seconds),
        knowledge, CodexDatasheetAnalyser(settings.codex_cli_path), CodexDatasheetVerifier(settings.codex_cli_path))
    discovery_id = research.schedule(product_id, requested_keys=["recommended_monthly_volume"], revision=directory.name)
    outcomes = []

    def run(job_id, handler):
        with factory() as session:
            job = session.get(Job, job_id)
            payload, kind = job.payload_json, job.job_type
        print(f"Start {kind} #{job_id}: {payload.get('url', args.model)}", flush=True)
        try:
            handler(payload)
        except Exception as exc:
            queue.fail(job_id, exc, retryable=isinstance(exc, InfrastructureJobError))
        else:
            queue.succeed(job_id)
        with factory() as session:
            job = session.get(Job, job_id)
            outcomes.append({"id": job.id, "type": kind, "url": payload.get("url"), "status": job.status,
                             "error": job.last_error})
        (directory / "progress.json").write_text(json.dumps(outcomes, indent=2), encoding="utf-8")
        print(f"Finished #{job_id}: {outcomes[-1]['status']}", flush=True)
        return payload

    payload = run(discovery_id, research.discover)
    with factory() as session:
        jobs = session.scalars(select(Job.id).where(Job.job_type == "ANALYSE_PRODUCT_DOCUMENT",
            Job.entity_id == product_id, Job.payload_json["run_key"].astext == payload["run_key"]).order_by(Job.id)).all()
    if len(jobs) > 8:
        raise ValueError("Discovery exceeded the bounded eight-document smoke")
    for job_id in jobs:
        run(job_id, research.analyse)
    with factory() as session:
        facts = knowledge.facts(session, product_id)
        events = [{"type": event.event_type, "details": event.payload_json} for event in session.scalars(
            select(WorkflowEvent).where(WorkflowEvent.entity_type == "KNOWLEDGE_PRODUCT",
                WorkflowEvent.entity_id == product_id, WorkflowEvent.payload_json["run_key"].astext == payload["run_key"]))]
    (directory / "report.json").write_text(json.dumps({"clone_database": name, "product_id": product_id,
        "outcomes": outcomes, "facts": facts, "events": events, "worker_lease_exercised": False}, indent=2), encoding="utf-8")
    print(f"Report: {directory / 'report.json'}; verified/conflicted attributes: {len(facts)}", flush=True)
    engine.dispose()


if __name__ == "__main__":
    main()
