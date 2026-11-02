import importlib.util
from pathlib import Path

import pytest


def load_setup():
    path = Path(__file__).parents[2] / "scripts/setup_local.py"
    spec = importlib.util.spec_from_file_location("setup_local", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_setup_creates_matching_private_database_configuration(tmp_path):
    (tmp_path / ".env.example").write_text("POSTGRES_USER=quotation\nPOSTGRES_DB=quotation\nPOSTGRES_PASSWORD=\nDATABASE_URL=\n")
    (tmp_path / ".env.local.example").write_text("QUOTATION_PROVIDER=PEAK_MOCK\nTELEGRAM_BOT_TOKEN=\n")
    load_setup().create_config(tmp_path)
    values = dict(line.split("=", 1) for line in (tmp_path / ".env").read_text().splitlines())
    local = (tmp_path / ".env.local").read_text()
    password = values["POSTGRES_PASSWORD"]
    assert len(password) >= 32 and password != "quotation"
    assert f"quotation:{password}@127.0.0.1:5432/quotation" in local
    assert "TELEGRAM_BOT_TOKEN=\n" in local
    assert "PEAK_TOKEN_CREDENTIAL_FIELD=connectKey" in local
    assert "GMAIL_ATTACHMENT_DIR=./data/gmail/attachments" in local
    assert "QUOTATION_PROVIDER_URL=http://127.0.0.1:8010" in local


@pytest.mark.parametrize("existing", [".env", ".env.local"])
def test_setup_never_overwrites_existing_configuration(tmp_path, existing):
    (tmp_path / existing).write_text("keep me")
    with pytest.raises(FileExistsError):
        load_setup().create_config(tmp_path)
    assert (tmp_path / existing).read_text() == "keep me"
    assert not (tmp_path / ({".env", ".env.local"} - {existing}).pop()).exists()
