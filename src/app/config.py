from functools import lru_cache
from decimal import Decimal
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from app.enquiry_ai import ENQUIRY_MODEL, ENQUIRY_REASONING_EFFORT


class Settings(BaseSettings):
    database_url: str
    app_name: str = "MOS Quotation Automation"
    environment: str = "development"
    telegram_bot_token: str | None = None
    telegram_allowed_user_id: int | None = None
    telegram_allowed_chat_id: int | None = None
    telegram_poll_timeout_seconds: int = 30
    app_base_url: str = "http://localhost:8000"
    app_local_port: int = Field(default=8000, ge=1, le=65535)
    mock_local_port: int = Field(default=8010, ge=1, le=65535)
    web_login_username: str = "quotation"
    web_login_enabled: bool = True
    web_login_password: SecretStr | None = None
    telegram_data_dir: str = "/data/telegram"
    codex_cli_path: str = "codex"
    tesseract_cli_path: str = "tesseract"
    tesseract_languages: str = "eng"
    tesseract_data_dir: str | None = None
    supplier_knowledge_mode: Literal["off", "shadow", "active"] = "off"
    supplier_knowledge_categories: str = ""
    supplier_research_wait_seconds: int = Field(default=90, ge=0, le=3600)
    codex_timeout_seconds: int = Field(default=120, ge=15, le=300)
    codex_enquiry_model: str = Field(default=ENQUIRY_MODEL, min_length=1, pattern=r"^\S+$")
    codex_enquiry_reasoning_effort: Literal["low", "medium", "high", "xhigh"] = ENQUIRY_REASONING_EFFORT
    codex_web_product_model: str = Field(default="gpt-6-luna", min_length=1, pattern=r"^\S+$")
    codex_web_product_reasoning_effort: Literal["low", "medium", "high", "xhigh"] = "medium"
    web_search_timeout_seconds: int = Field(default=65, ge=10, le=300)
    web_search_artifact_dir: str = "data/web-search"
    google_search_session_file: str = "data/google-search-session.json"
    serper_api_key: SecretStr | None = Field(default=None, repr=False)
    serper_api_key_file: str | None = None
    serper_timeout_seconds: int = Field(default=20, ge=5, le=60)
    email_intake_enabled: bool = False
    gmail_client_id: str | None = None
    gmail_client_id_file: str | None = None
    gmail_client_secret: str | None = None
    gmail_client_secret_file: str | None = None
    gmail_refresh_token: str | None = None
    gmail_refresh_token_file: str | None = None
    gmail_managed_token_file: str = "secrets/gmail-managed-token.json"
    gmail_expected_email: str | None = None
    gmail_user_id: str = "me"
    gmail_query: str = "in:inbox"
    gmail_poll_interval_seconds: int = Field(default=5, ge=5, le=10)
    gmail_max_backoff_seconds: int = Field(default=60, ge=5)
    gmail_attachment_dir: str = "/data/gmail/attachments"
    gmail_sync_state_file: str | None = None
    quotation_provider_url: str = "http://mock-quotation:8010"
    mock_quotation_db: str = "/tmp/mock-quotation.sqlite3"
    quotation_provider: Literal["PEAK_MOCK", "PEAK"] = "PEAK_MOCK"
    peak_environment: Literal["PRODUCTION", "UAT"] = "PRODUCTION"
    peak_api_base_url: str | None = None
    peak_token_credential_field: Literal["connectKey", "password"] = "connectKey"
    peak_auto_create_identities: bool = False
    peak_connect_id: str | None = None
    peak_connect_key: str | None = None
    peak_password: str | None = None
    peak_user_token: str | None = None
    peak_account_key: str | None = None
    peak_tax_status: Literal[0, 1, 2] = 0
    peak_vat_type: Literal[1, 2, 3] = 3
    peak_quotation_valid_days: int = Field(default=7, ge=1, le=365)
    quotation_markup_percent: Decimal = Field(default=Decimal("10"), ge=0, le=1000, allow_inf_nan=False)
    quotation_log_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=1024 * 1024 * 1024)
    quotation_log_backup_count: int = Field(default=5, ge=1, le=50)
    quotation_log_retention_days: int = Field(default=14, ge=1, le=365)
    quotation_seller_profile_file: str | None = None
    job_poll_interval_seconds: int = Field(default=2, ge=1, le=30)
    job_lease_seconds: int = Field(default=120, ge=30)
    job_recovery_interval_seconds: int = Field(default=30, ge=1, le=300)
    retailer_cache_dir: str = "data/retailer-cache"
    retailer_cache_ttl_seconds: int = Field(default=300, ge=0, le=3600)
    retailer_cache_max_entries: int = Field(default=100, ge=1, le=1000)
    worker_heartbeat_interval_seconds: int = Field(default=10, ge=1, le=15)
    job_worker_stall_seconds: int = Field(default=1800, ge=60)
    gmail_worker_stall_seconds: int = Field(default=300, ge=60)
    telegram_worker_stall_seconds: int = Field(default=120, ge=60)

    @field_validator("peak_tax_status", "peak_vat_type", mode="before")
    @classmethod
    def parse_peak_tax_settings(cls, value):
        return int(value) if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_peak_configuration(self):
        if self.peak_tax_status == 2 and self.peak_vat_type != 1:
            raise ValueError("PEAK_TAX_STATUS=2 requires PEAK_VAT_TYPE=1")
        uat_host = "peakengineapidev.azurewebsites.net"
        self.peak_api_base_url = self.peak_api_base_url or (
            "https://" + uat_host if self.peak_environment == "UAT" else "https://api.peakaccount.com")
        url = urlsplit(self.peak_api_base_url)
        if self.quotation_provider == "PEAK" or self.peak_environment == "UAT":
            if (url.scheme != "https" or not url.hostname or url.username or url.password
                    or url.query or url.fragment or url.path.rstrip("/").lower() not in {"", "/api/v1"}):
                raise ValueError("Real PEAK API calls require HTTPS and an origin or /api/v1 base URL")
            if (self.peak_environment == "UAT") != (url.hostname == uat_host):
                raise ValueError("PEAK environment and API host do not match")
        self.peak_api_base_url = f"{url.scheme}://{url.netloc}".rstrip("/")
        if self.peak_auto_create_identities and self.peak_environment != "UAT":
            raise ValueError("Automatic PEAK contact/product creation is restricted to UAT")
        return self

    model_config = SettingsConfigDict(
        env_file=(".env", ".env.local"), extra="ignore"
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
