from pathlib import Path
import logging
import time
import json
from urllib.request import urlopen

import httpx

from app.clock import SystemBangkokClock
from app.config import Settings, get_settings
from app.parsers.codex_enquiries import CodexEnquiryParser
from app.parsers.codex_telegram import CodexTelegramParser
from app.persistence.db import create_engine_from_settings, create_session_factory
from app.services.jobs import DurableJobQueue
from app.services.retailer_keyword_search import RetailerKeywordSearch
from app.services.telegram_workflow import TelegramWorkflowService
from app.services.worker_monitoring import WorkerMonitor
from app.telegram.gateway import TelegramGateway
from app.telegram.http_gateway import HttpTelegramGateway, TelegramAPIError

logger = logging.getLogger(__name__)


def yield_to_new_installation():
    identity = Path("data/telegram-installation-id")
    if not identity.is_file():
        return
    try:
        url = "https://api.github.com/repos/MosMotov/quotation-bot/deployments?environment=telegram-polling&per_page=1"
        with urlopen(url, timeout=8) as response:
            deployments = json.load(response)
        owner = deployments[0]["payload"]["installation"] if deployments else None
        if owner and owner != identity.read_text().strip():
            Path("data/telegram-standby").touch()
            logger.info("Telegram polling moved to another installation")
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("Could not verify active Telegram installation")


class TelegramWorker:
    def __init__(
        self, gateway: TelegramGateway, workflow: TelegramWorkflowService, timeout: int,
        *, sleep=time.sleep, retry_seconds=2, max_backoff_seconds=60, monitor=None, standby_file=None,
    ) -> None:
        self.gateway = gateway
        self.workflow = workflow
        self.timeout = timeout
        self.offset: int | None = None
        self.sleep = sleep
        self.retry_seconds = retry_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.monitor = monitor
        self.standby_file = standby_file
        self._cycle_error = None

    def poll_once(self) -> int:
        self._cycle_error = None
        if self.standby_file is not None and self.standby_file.is_file():
            self.sleep(3)
            return 0
        updates = self.gateway.get_updates(self.offset, self.timeout)
        for update in updates:
            try:
                self.workflow.handle_update(update)
            except Exception as exc:
                self._cycle_error = exc
                if self.monitor:
                    self.monitor.increment('telegram_update_errors_total')
                logger.warning(
                    "Telegram update %s failed; advancing offset: %s",
                    update.get("update_id"),
                    type(exc).__name__,
                )
            self.offset = int(update["update_id"]) + 1
        return len(updates)

    def run(self, max_cycles: int | None = None) -> None:
        if self.monitor:
            self.monitor.start()
        try:
            self._run(max_cycles)
        finally:
            if self.monitor:
                self.monitor.close()

    def _run(self, max_cycles):
        cycles = 0
        failures = 0
        while max_cycles is None or cycles < max_cycles:
            if self.monitor:
                self.monitor.begin_cycle('polling Telegram')
            try:
                count = self.poll_once()
                if self.monitor:
                    self.monitor.finish_cycle(units=count, error=self._cycle_error)
                failures = 0
            except (httpx.HTTPError, TelegramAPIError) as exc:
                if self.standby_file is not None and getattr(exc, "status", None) == 409:
                    yield_to_new_installation()
                if self.monitor:
                    self.monitor.finish_cycle(error=exc)
                failures = min(failures + 1, 30)
                delay = max(min(self.retry_seconds * 2 ** (failures - 1),
                                self.max_backoff_seconds), getattr(exc, "retry_after", 0))
                # HTTP exceptions contain the bot-token URL; log only their type.
                logger.warning("Telegram polling failed (%s); retrying in %s seconds",
                               type(exc).__name__, delay)
                self.sleep(delay)
            cycles += 1


def build_worker(settings: Settings | None = None) -> TelegramWorker:
    config = settings or get_settings()
    if not all(
        (
            config.telegram_bot_token,
            config.telegram_allowed_user_id,
            config.telegram_allowed_chat_id,
        )
    ):
        raise RuntimeError(
            "Telegram token, allowed user ID, and allowed chat ID are required"
        )
    factory = create_session_factory(create_engine_from_settings(config))
    gateway = HttpTelegramGateway(config.telegram_bot_token)
    customer_lookup = None
    if config.quotation_provider == "PEAK" and config.peak_environment == "PRODUCTION":
        from app.services.peak import PeakQuotationProvider
        from app.services.peak_identities import PeakCustomerLookup
        from app.services.peak_payload import peak_account_key

        provider = PeakQuotationProvider(
            httpx.Client(base_url=config.peak_api_base_url, timeout=15),
            connect_id=config.peak_connect_id,
            connect_key=config.peak_connect_key or config.peak_password,
            user_token=config.peak_user_token,
            token_credential_field=config.peak_token_credential_field,
        )
        customer_lookup = PeakCustomerLookup(factory, peak_account_key(config), provider)
    workflow = TelegramWorkflowService(
        factory=factory,
        clock=SystemBangkokClock(),
        gateway=gateway,
        allowed_user_id=config.telegram_allowed_user_id,
        allowed_chat_id=config.telegram_allowed_chat_id,
        template_path=Path(
            "docs/Sample/04_Quotation_Template/Draft_Quotation_Template.xlsx"
        ),
        output_dir=Path(config.telegram_data_dir),
        app_base_url=config.app_base_url,
        job_queue=DurableJobQueue(factory, SystemBangkokClock()),
        enquiry_parser=CodexEnquiryParser(
            config.codex_cli_path, config.codex_timeout_seconds,
            model=config.codex_enquiry_model,
            reasoning_effort=config.codex_enquiry_reasoning_effort,
        ),
        supplier_search=RetailerKeywordSearch(config=config),
        customer_lookup=customer_lookup,
        email_intake_enabled=config.email_intake_enabled,
    )
    monitor = WorkerMonitor(factory, 'telegram-worker',
        interval_seconds=config.worker_heartbeat_interval_seconds,
        stall_seconds=max(config.telegram_worker_stall_seconds, config.telegram_poll_timeout_seconds + 30))
    workflow.supplier_search.metrics = monitor
    workflow.text_requests.interpreter = CodexTelegramParser(config.codex_cli_path, config.codex_timeout_seconds,
        model=config.codex_enquiry_model, reasoning_effort=config.codex_enquiry_reasoning_effort)
    if config.email_intake_enabled:
        from app.services.gmail_reconnect import GmailReconnect
        workflow.gmail_reconnect = GmailReconnect(config, gateway)
    return TelegramWorker(gateway, workflow, config.telegram_poll_timeout_seconds, monitor=monitor,
                          standby_file=Path("data/telegram-standby"))


def main() -> None:
    from app.ops.logging import configure_service_logging
    configure_service_logging("telegram-worker")
    build_worker().run()


if __name__ == "__main__":
    main()
