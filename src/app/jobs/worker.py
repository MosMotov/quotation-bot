from __future__ import annotations

import logging
import argparse
import signal
import socket
import time
from collections.abc import Callable
from threading import Event, Thread
from uuid import uuid4

import httpx

from app.clock import SystemBangkokClock
from app.config import Settings, get_settings
from app.persistence.db import create_engine_from_settings, create_session_factory
from app.services.external_quotations import (
    ExternalQuotationService,
)
from app.services.jobs import DurableJobQueue, ExternalQuotationJobHandlers, JobWorker
from app.services.peak import PeakQuotationProvider
from app.services.peak_payload import PeakPayloadBuilder, peak_account_key
from app.services.worker_monitoring import WorkerMonitor

logger = logging.getLogger(__name__)


def build_worker(settings: Settings | None = None, *, lane="all") -> JobWorker:
    config = settings or get_settings()
    clock = SystemBangkokClock()
    factory = create_session_factory(create_engine_from_settings(config))
    queue = DurableJobQueue(factory, clock, lease_seconds=config.job_lease_seconds)
    mock = config.quotation_provider == "PEAK_MOCK"
    provider = PeakQuotationProvider(
        httpx.Client(base_url=config.quotation_provider_url if mock else config.peak_api_base_url, timeout=15),
        connect_id="demo-connect-id" if mock else config.peak_connect_id,
        connect_key="demo-connect-key" if mock else (config.peak_connect_key or config.peak_password),
        user_token="demo-user-token" if mock else config.peak_user_token,
        name=config.quotation_provider if mock else f"PEAK:{peak_account_key(config)}",
        token_credential_field=config.peak_token_credential_field,
        strict_reference=not mock and config.peak_environment == "UAT",
    )
    builder = PeakPayloadBuilder(config, provider=provider)
    handlers = ExternalQuotationJobHandlers(
        ExternalQuotationService(factory, clock, provider, payload_builder=builder)
    )
    worker_id = f"{socket.gethostname()}-{uuid4().hex[:8]}"
    service_name = {'background': 'research-worker', 'catalogue': 'catalogue-worker'}.get(lane, 'job-worker')
    monitor = WorkerMonitor(factory, service_name, clock=clock,
        interval_seconds=config.worker_heartbeat_interval_seconds,
        stall_seconds=config.job_worker_stall_seconds)
    job_handlers = {
        "CALL_QUOTE_PROVIDER": handlers.call_provider,
        "RECONCILE_EXTERNAL_QUOTE": handlers.reconcile,
    }
    from app.jobs.product_research import ProductDocumentJobHandler, ProductResearchJobs
    from app.parsers.codex_datasheets import CodexDatasheetAnalyser
    from app.parsers.codex_datasheet_verifier import CodexDatasheetVerifier
    from app.services.product_knowledge import ProductKnowledgeService
    from app.services.document_ocr import TesseractOCR
    from app.services.serper_search import SerperSearch

    research = ProductResearchJobs(factory, clock, queue,
        SerperSearch(config.serper_api_key, key_file=config.serper_api_key_file,
                     timeout_seconds=config.serper_timeout_seconds),
        ProductKnowledgeService(factory, clock, ocr=TesseractOCR(config.tesseract_cli_path, config.tesseract_languages,
            data_dir=config.tesseract_data_dir)),
        CodexDatasheetAnalyser(config.codex_cli_path),
        CodexDatasheetVerifier(config.codex_cli_path))
    job_handlers["DISCOVER_PRODUCT_DOCUMENTS"] = research.discover
    job_handlers["ANALYSE_PRODUCT_DOCUMENT"] = ProductDocumentJobHandler(research)
    from app.parsers.codex_products import CodexProductAnalyser
    from app.services.supplier_enrichment import CATALOGUE_FIELDS, SupplierCatalogueEnrichment
    enrichment = SupplierCatalogueEnrichment(factory, clock,
        CodexProductAnalyser(config.codex_cli_path, attribute_keys=CATALOGUE_FIELDS), queue)
    job_handlers['ENRICH_SUPPLIER_CATALOGUE'] = enrichment
    workflow = None
    if all(
        (
            config.telegram_bot_token,
            config.telegram_allowed_user_id,
            config.telegram_allowed_chat_id,
        )
    ):
        from app.jobs.supplier_uploads import SupplierUploadJobHandler
        from app.jobs.telegram_text import TelegramTextJobHandler
        from app.jobs.quotation_notifications import QuotationCreatedNotification
        from app.telegram.worker import build_worker as build_telegram_worker

        workflow = build_telegram_worker(config).workflow
        handlers.notification_queue = queue
        job_handlers["NOTIFY_QUOTE_CREATED"] = QuotationCreatedNotification(
            factory, clock, workflow.gateway, chat_id=lambda: workflow.allowed_chat_id)
        workflow.supplier_search.metrics = monitor
        if config.email_intake_enabled:
            from app.jobs.email_classification import EmailClassificationJobHandler
            from app.jobs.enquiries import EnquiryJobHandler
            from app.parsers.codex_email_classifier import CodexEnquiryClassifier
            job_handlers["CLASSIFY_EMAIL"] = EmailClassificationJobHandler(
                factory=factory, clock=clock,
                classifier=CodexEnquiryClassifier(config.codex_cli_path, config.codex_timeout_seconds),
                workflow=workflow)
            job_handlers["PROCESS_ENQUIRY"] = EnquiryJobHandler(workflow)
        job_handlers["TELEGRAM_SUPPLIER_UPLOAD"] = SupplierUploadJobHandler(workflow.supplier_uploads)
        job_handlers["PROCESS_TELEGRAM_TEXT"] = TelegramTextJobHandler(workflow.text_requests)
    from app.jobs.reevaluate_enquiry import ReevaluateEnquiryJobHandler
    job_handlers["REEVALUATE_ENQUIRY"] = ReevaluateEnquiryJobHandler(factory, clock, queue, workflow)
    background_types = {"DISCOVER_PRODUCT_DOCUMENTS", "ANALYSE_PRODUCT_DOCUMENT", "REEVALUATE_ENQUIRY"}
    if lane != "all":
        lanes = {**dict.fromkeys(background_types, 'background'), 'ENRICH_SUPPLIER_CATALOGUE': 'catalogue'}
        job_handlers = {key: handler for key, handler in job_handlers.items()
                        if lanes.get(key, 'interactive') == lane}
    queue.job_types = tuple(job_handlers)
    return JobWorker(
        queue,
        worker_id,
        job_handlers,
        monitor=monitor,
    )


def run_worker(
    worker: JobWorker,
    *,
    poll_interval_seconds: int,
    sleep: Callable[[float], None] = time.sleep,
    should_stop: Callable[[], bool] = lambda: False,
    max_cycles: int | None = None,
    recovery_interval_seconds=30,
    monitor=None,
) -> None:
    monitor = monitor or getattr(worker, 'monitor', None)
    if monitor:
        monitor.start()
    stop_recovery = Event()
    def recover():
        try:
            recovered = worker.recover_stale_jobs()
            if recovered:
                logger.info("Recovered %s stale jobs", recovered)
        except Exception as exc:
            if monitor:
                monitor.increment('job_recovery_errors_total')
            logger.warning("Job recovery sweep failed (%s); next sweep remains scheduled",
                           type(exc).__name__)
    def sweep():
        while not stop_recovery.wait(recovery_interval_seconds):
            recover()
    recover()
    recovery_thread = Thread(target=sweep, name='job-recovery', daemon=True)
    recovery_thread.start()
    try:
        cycles = 0
        while (max_cycles is None or cycles < max_cycles) and not should_stop():
            if monitor:
                monitor.begin_cycle('processing job queue')
            try:
                worked = worker.run_once()
            except Exception as exc:
                if monitor:
                    monitor.finish_cycle(error=exc)
                raise
            if monitor:
                error = getattr(worker, 'last_error', None)
                monitor.finish_cycle(units=int(worked and error is None), error=error,
                                     reset_errors=worked)
            if not worked:
                sleep(poll_interval_seconds)
            cycles += 1
    finally:
        stop_recovery.set()
        recovery_thread.join(timeout=5)
        if monitor:
            monitor.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lane", choices=("all", "interactive", "background", "catalogue"), default="all")
    lane = parser.parse_args().lane
    from app.ops.logging import configure_service_logging
    configure_service_logging({'background': 'research-worker', 'catalogue': 'catalogue-worker'}.get(lane, 'job-worker'))
    config = get_settings()
    worker = build_worker(config, lane=lane)
    stop_event = Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop_event.set())
    run_worker(
        worker,
        poll_interval_seconds=config.job_poll_interval_seconds,
        should_stop=stop_event.is_set,
        recovery_interval_seconds=config.job_recovery_interval_seconds,
    )


if __name__ == "__main__":
    main()
