import atexit
from app.clock import utc_now
import io
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
from threading import RLock
import time

SERVICES = ("app", "mock-quotation", "job-worker", "research-worker", "catalogue-worker", "telegram-worker", "gmail-worker", "supervisor")
_installed = False


class StrictRotatingFileHandler(RotatingFileHandler):
    def shouldRollover(self, record):
        if self.stream is None:
            self.stream = self._open()
        message = self.format(record) + self.terminator
        return self.stream.tell() + len(message.encode("utf-8")) >= self.maxBytes

    def handleError(self, record):
        # Logging errors must not recursively write into the same failing stderr stream.
        raise OSError("Cannot write service log; check disk space and directory permissions") from None


def prune_sessions(directory, *, keep=5, days=14):
    cutoff = time.time() - days * 86400
    for service in SERVICES:
        for stream in ("out", "err"):
            for suffix in ("log", "bootstrap.log"):
                base = f"{service}.{stream}.{suffix}"
                files = sorted((p for p in directory.glob(base + ".*.previous") if p.is_file()),
                               key=lambda p: p.stat().st_mtime, reverse=True)
                for index, path in enumerate(files):
                    if index >= keep or path.stat().st_mtime < cutoff:
                        path.unlink()


class RotatingTextStream(io.TextIOBase):
    def __init__(self, path, *, max_bytes=10 * 1024 * 1024, backups=5, secrets=()):
        self.lock = RLock()
        self.secrets = tuple(value for value in secrets if value)
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size:
            stamp = utc_now().strftime("%Y%m%dT%H%M%S.%fZ")
            path.replace(path.with_name(path.name + f".{stamp}.{os.getpid()}.previous"))
        self.handler = StrictRotatingFileHandler(path, maxBytes=max_bytes, backupCount=backups,
                                           encoding="utf-8", delay=True)
        self.handler.terminator = ""
        self.chunk_size = max(1, max_bytes // 8)

    @property
    def encoding(self):
        return "utf-8"

    def writable(self):
        return True

    def isatty(self):
        return False

    def write(self, value):
        if self.closed:
            return 0
        length = len(value)
        for secret in self.secrets:
            value = value.replace(secret, "[REDACTED]")
        value = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot[REDACTED]", value)
        value = re.sub(r"(https?://[^\s/@:]+:)[^\s/@]+@", r"\1[REDACTED]@", value)
        with self.lock:
            # Bound a single huge write too, while retaining complete Unicode characters.
            for offset in range(0, len(value), self.chunk_size):
                record = logging.LogRecord("", logging.INFO, "", 0, value[offset:offset + self.chunk_size], (), None)
                self.handler.emit(record)
        return length

    def flush(self):
        if not self.closed:
            with self.lock:
                self.handler.flush()

    def close(self):
        if not self.closed:
            self.flush()
            self.handler.close()
            super().close()


def configure_service_logging(service):
    global _installed
    if _installed or os.environ.get("QUOTATION_MANAGED_LOGGING") != "1":
        return
    if service not in SERVICES:
        raise ValueError("Unknown local service")
    from app.config import get_settings

    try:
        settings = get_settings()
    except Exception:
        raise RuntimeError("Invalid runtime/log configuration; run check-system.ps1") from None
    directory = Path("data/logs").resolve()
    directory.mkdir(parents=True, exist_ok=True)
    originals = (sys.stdout, sys.stderr)
    secrets = [getattr(settings, name) for name in ("telegram_bot_token", "gmail_client_secret", "gmail_refresh_token",
        "peak_connect_key", "peak_password", "peak_user_token")]
    if settings.serper_api_key:
        secrets.append(settings.serper_api_key.get_secret_value())
    streams = tuple(RotatingTextStream(directory / f"{service}.{name}.log",
        max_bytes=settings.quotation_log_max_bytes, backups=settings.quotation_log_backup_count, secrets=secrets)
        for name in ("out", "err"))
    sys.stdout, sys.stderr = streams
    # Uvicorn configures its stream handlers before importing the ASGI application.
    for logger in [logging.getLogger(), *logging.Logger.manager.loggerDict.values()]:
        if not isinstance(logger, logging.Logger):
            continue
        for handler in logger.handlers:
            if isinstance(handler, logging.StreamHandler):
                for original, replacement in zip(originals, streams):
                    if handler.stream is original:
                        handler.setStream(replacement)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("app").setLevel(logging.INFO)
    prune_sessions(directory, keep=settings.quotation_log_backup_count, days=settings.quotation_log_retention_days)
    for stream in streams:
        atexit.register(stream.flush)
    _installed = True
    logging.getLogger(__name__).info("Started %s session, PID %s", service, os.getpid())
