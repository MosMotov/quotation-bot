import os

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock, SystemBangkokClock
from app.config import get_settings
from app.persistence.db import create_engine_from_settings, create_session_factory
from app.web import install_web
from app.services.worker_monitoring import worker_health, prometheus_metrics
from app.ops.logging import configure_service_logging

configure_service_logging("app")


def create_app(
    session_factory: sessionmaker[Session] | None = None,
    clock: Clock | None = None,
) -> FastAPI:
    application = FastAPI(title="MOS Quotation Automation")
    settings = get_settings()
    if settings.web_login_enabled and (os.getenv("QUOTATION_TUNNEL_LOG") or settings.app_base_url.startswith("https://")):
        if not settings.web_login_password or not settings.web_login_password.get_secret_value():
            raise RuntimeError("Web login requires a password before exposing the management pages")
    if settings.web_login_enabled and settings.web_login_password and settings.web_login_password.get_secret_value():
        from app.web_auth import WebPasswordGate
        application.add_middleware(WebPasswordGate, username=settings.web_login_username,
            password=settings.web_login_password.get_secret_value())
    factory = session_factory

    def get_factory() -> sessionmaker[Session]:
        nonlocal factory
        if factory is None:
            factory = create_session_factory(
                create_engine_from_settings(get_settings())
            )
        return factory

    @application.get("/health")
    def health() -> dict[str, str]:
        try:
            with get_factory()() as session:
                session.execute(select(1))
        except SQLAlchemyError as exc:
            raise HTTPException(status_code=503, detail="database unavailable") from exc
        return {"status": "ok", "database": "ok"}

    @application.get("/health/workers")
    def workers():
        try:
            return worker_health(get_factory(), (clock or SystemBangkokClock()).now())
        except SQLAlchemyError as exc:
            raise HTTPException(status_code=503, detail="worker monitoring unavailable") from exc

    @application.get("/metrics")
    def metrics():
        try:
            return Response(prometheus_metrics(get_factory(), (clock or SystemBangkokClock()).now()),
                            media_type="text/plain; version=0.0.4")
        except SQLAlchemyError as exc:
            raise HTTPException(status_code=503, detail="metrics unavailable") from exc

    install_web(
        application,
        get_factory,
        clock or SystemBangkokClock(),
        quotation_provider_url=lambda: get_settings().quotation_provider_url,
        quotation_provider_mode=lambda: get_settings().quotation_provider,
    )

    return application


app = create_app()
