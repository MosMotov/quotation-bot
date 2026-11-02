"""Check, activate, or send an already approved quotation to PEAK UAT."""
import argparse
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import tempfile

import httpx
from pydantic import ValidationError

from app.clock import SystemBangkokClock
from app.config import Settings
from app.persistence.db import create_engine_from_settings, create_session_factory
from app.services.external_quotations import ExternalQuotationService
from app.services.peak import PeakError, PeakQuotationProvider
from app.services.peak_payload import PeakPayloadBuilder, peak_account_key


def load_uat_settings(credentials_file=None, *, env_file=(".env", ".env.local"), **overrides):
    base = Settings(_env_file=env_file, **overrides)
    if not base.peak_account_key or not base.peak_account_key.strip():
        raise PeakError("PEAK_ACCOUNT_KEY is required; set a unique UAT business key or pass --account-key")
    values = {**base.model_dump(), "quotation_provider": "PEAK", "peak_environment": "UAT",
              "peak_api_base_url": "https://peakengineapidev.azurewebsites.net",
              "peak_account_key": base.peak_account_key.strip(), "peak_auto_create_identities": True}
    if credentials_file:
        aliases = {"connectid": "peak_connect_id", "connectionid": "peak_connect_id",
                   "connectkey": "peak_connect_key", "password": "peak_connect_key",
                   "usertoken": "peak_user_token", "token": "peak_user_token"}
        found = {}
        for line in Path(credentials_file).read_text(encoding="utf-8-sig").splitlines():
            pair = re.split(r"\s*(?:=>|:|=)\s*", line.strip(), maxsplit=1)
            if len(pair) != 2:
                continue
            key = aliases.get(re.sub("[^a-z]", "", pair[0].lower()))
            if not key:
                continue
            value = pair[1].strip()
            if not value or any(c.isspace() for c in value):
                raise PeakError(f"Invalid credential value for {key}; check the credential file")
            if key in found and found[key] != value:
                raise PeakError(f"Conflicting credential values for {key}")
            found[key] = value
        values.update(found)
    return Settings(_env_file=None, **values)


def _provider(config, client):
    return PeakQuotationProvider(client, connect_id=config.peak_connect_id,
        connect_key=config.peak_connect_key or config.peak_password, user_token=config.peak_user_token,
        name=f"PEAK:{peak_account_key(config)}", token_credential_field=config.peak_token_credential_field,
        strict_reference=True)


def preflight(config, *, client=None):
    context = nullcontext(client) if client is not None else httpx.Client(base_url=config.peak_api_base_url, timeout=20)
    with context as connection:
        _provider(config, connection).check_access()
    return {"status": "ready", "environment": "UAT", "api_base_url": config.peak_api_base_url,
            "account_key": peak_account_key(config), "authentication": "ok", "read_access": "ok"}


def activate(config, target=Path(".env.local"), *, client=None):
    if any("${" in str(value) for value in (config.peak_connect_id, config.peak_connect_key,
                                           config.peak_password, config.peak_user_token)):
        raise PeakError("Credential interpolation syntax cannot be stored in dotenv; use literal credential values")
    report = preflight(config, client=client)
    target = Path(target)
    original = target.read_bytes() if target.exists() else b""
    updates = {"QUOTATION_PROVIDER": "PEAK", "PEAK_ENVIRONMENT": "UAT",
               "PEAK_API_BASE_URL": config.peak_api_base_url, "PEAK_ACCOUNT_KEY": config.peak_account_key,
               "PEAK_CONNECT_ID": config.peak_connect_id, "PEAK_CONNECT_KEY": config.peak_connect_key or config.peak_password,
               "PEAK_USER_TOKEN": config.peak_user_token, "PEAK_AUTO_CREATE_IDENTITIES": "true",
               "PEAK_TOKEN_CREDENTIAL_FIELD": config.peak_token_credential_field}
    lines = original.decode("utf-8-sig").splitlines()
    result = []
    for line in lines:
        match = re.match(r"^\s*(?:export\s+)?([A-Z_]+)\s*=", line)
        if match and match[1] in updates:
            continue
        result.append(line)
    result.extend(f"{key}={json.dumps(str(value), ensure_ascii=False)}" for key, value in updates.items())
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                         prefix=".peak-uat-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write("\n".join(result) + "\n")
        if (target.read_bytes() if target.exists() else b"") != original:
            raise PeakError("Local configuration changed during activation; run the command again")
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return report


def send_approved(config, version_id):
    engine = create_engine_from_settings(config)
    try:
        with httpx.Client(base_url=config.peak_api_base_url, timeout=20) as client:
            provider = _provider(config, client)
            service = ExternalQuotationService(create_session_factory(engine), SystemBangkokClock(), provider,
                                               PeakPayloadBuilder(config, provider=provider))
            document = service.create_or_reconcile(version_id)
            return {"status": "created_or_reconciled", "external_id": document.external_id,
                    "external_code": document.external_code, "external_status": document.external_status}
    finally:
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "activate", "send"))
    parser.add_argument("version_id", type=int, nargs="?")
    parser.add_argument("--credentials-file", type=Path)
    parser.add_argument("--account-key", help="Stable, unique key for this UAT business")
    parser.add_argument("--legacy", action="store_true", help="Use the supplied PDF's password token contract")
    args = parser.parse_args()
    if args.command == "send" and args.version_id is None:
        parser.error("send requires an approved quotation version ID")
    try:
        overrides = {"peak_token_credential_field": "password"} if args.legacy else {}
        if args.account_key:
            overrides["peak_account_key"] = args.account_key
        config = load_uat_settings(args.credentials_file, **overrides)
        if args.command == "activate":
            report = activate(config)
        elif args.command == "send":
            report = send_approved(config, args.version_id)
        else:
            report = preflight(config)
        print(json.dumps(report, ensure_ascii=False))
        return 0
    except ValidationError:
        print(json.dumps({"status": "failed", "error": "Invalid UAT configuration; check PEAK settings"}))
    except (PeakError, httpx.HTTPError, OSError, TimeoutError) as error:
        print(json.dumps({"status": "failed", "error": str(error)}, ensure_ascii=False))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
