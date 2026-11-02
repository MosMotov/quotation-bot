import hashlib
import importlib.util
import json
from pathlib import Path
import zipfile

import pytest
from openpyxl import load_workbook


def preparation():
    path = Path(__file__).parents[2] / "scripts/prepare_github.py"
    assert path.is_file(), "The curated-copy preparation script is missing"
    spec = importlib.util.spec_from_file_location("prepare_github", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write(root, name, content="public fixture"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_copy_allows_project_files_and_replaces_private_assets(tmp_path):
    source = tmp_path / "source"
    write(source, "src/app/main.py", "print('hello')\n")
    write(source, "tests/unit/test_public.py", "def test_public(): assert True\n")
    write(source, "migrations/env.py")
    write(source, "scripts/import-vst.ps1")
    write(source, "runtime-lock.json", '{"python":"3.14.5"}')
    write(source, "docs/TELEGRAM_TEAM_AND_GMAIL.md")
    private = [".env", ".env.local", "data/client.json", "secrets/token.txt",
               "docs/NewSample/customer.xlsx", "docs/Sample/02_Input_Data/Product_Catalogue.xlsx",
               "docs/PROJECT_PRICING_PROPOSAL_TH.md", "src/app/__pycache__/main.pyc",
               "src/app/private.xlsx", "src/app/seller-profile.json", "src/app/unknown.png",
               "tests/fixtures/enquiry_images/customer_dell.jpg", "build/package.py"]
    for name in private:
        write(source, name, "private customer information")
    before = {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    destination = tmp_path / "public"

    manifest = preparation().prepare(source, destination)

    assert (destination / "src/app/main.py").read_text() == "print('hello')\n"
    assert (destination / "docs/TELEGRAM_TEAM_AND_GMAIL.md").is_file()
    for name in private:
        if name != "docs/Sample/02_Input_Data/Product_Catalogue.xlsx":
            assert not (destination / name).exists(), name
    assert before == {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    assert "private customer information" not in json.dumps(manifest)
    assert manifest == json.loads((destination / "STAGING_MANIFEST.json").read_text())
    for name, digest in manifest["sha256"].items():
        assert hashlib.sha256((destination / name).read_bytes()).hexdigest() == digest
    catalogue = load_workbook(destination / "docs/Sample/02_Input_Data/Product_Catalogue.xlsx")
    assert catalogue["Products"]["A1"].value.startswith("SYNTHETIC")
    template = load_workbook(destination / "docs/Sample/04_Quotation_Template/Draft_Quotation_Template.xlsx")
    assert "Draft Quote" in template.sheetnames
    assert "external_assets" in manifest and "excluded_categories" in manifest


@pytest.mark.parametrize("destination_name", ["source", "source/nested", "existing"])
def test_copy_refuses_existing_or_overlapping_destination(tmp_path, destination_name):
    source = tmp_path / "source"
    write(source, "src/app/main.py")
    (tmp_path / "existing").mkdir()
    with pytest.raises(ValueError):
        preparation().prepare(source, tmp_path / destination_name)
    assert not (source / "nested").exists()


def test_copy_sanitizes_config_examples_instead_of_copying_values(tmp_path):
    source = tmp_path / "source"
    write(source, ".env.local.example", "TELEGRAM_BOT_TOKEN=private\nTELEGRAM_ALLOWED_USER_ID=123456789\nPEAK_ACCOUNT_KEY=client-id\nCODEX_TIMEOUT_SECONDS=120\n")
    write(source, ".env.uat.example", "PEAK_ACCOUNT_KEY=client-id\nPEAK_CONNECT_KEY=private\n")

    preparation().prepare(source, tmp_path / "public")

    text = (tmp_path / "public/.env.local.example").read_text()
    assert "private" not in text and "123456789" not in text and "client-id" not in text
    assert "TELEGRAM_ALLOWED_USER_ID=0" in text
    assert "CODEX_TIMEOUT_SECONDS=120" in text


def test_managed_credential_path_remains_usable_in_public_example(tmp_path):
    source = tmp_path / "source"
    write(source, ".env.local.example", "GMAIL_MANAGED_TOKEN_FILE=./secrets/gmail-managed-token.json\nGMAIL_REFRESH_TOKEN=private\n")
    preparation().prepare(source, tmp_path / "public")
    result = (tmp_path / "public/.env.local.example").read_text()
    assert "GMAIL_MANAGED_TOKEN_FILE=./secrets/gmail-managed-token.json" in result
    assert "private" not in result


def test_public_database_config_requires_a_fresh_local_password(tmp_path):
    source = tmp_path / "source"
    write(source, ".env.example", "POSTGRES_PASSWORD=original-password\nDATABASE_URL=postgresql://original-user:original-password@db/app\nPEAK_TOKEN_CREDENTIAL_FIELD=\n")
    write(source, "docker-compose.yml", 'services:\n  postgres:\n    environment:\n      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-quotation}\n')
    write(source, "alembic.ini", "[alembic]\nsqlalchemy.url = postgresql://original-user:original-password@db/app\n")
    destination = tmp_path / "public"
    preparation().prepare(source, destination)
    example = (destination / ".env.example").read_text()
    assert "POSTGRES_PASSWORD=\n" in example and "DATABASE_URL=\n" in example
    assert "PEAK_TOKEN_CREDENTIAL_FIELD=connectKey" in example
    assert "original-password" not in (destination / "alembic.ini").read_text()
    assert "POSTGRES_PASSWORD:?" in (destination / "docker-compose.yml").read_text()


def test_copy_rejects_linked_source_files_without_creating_destination(tmp_path):
    source = tmp_path / "source"
    write(source, "src/app/main.py")
    external = write(tmp_path, "external.py", "private")
    link = source / "src/app/linked.py"
    try:
        link.symlink_to(external)
    except OSError:
        pytest.skip("Creating symlinks requires developer mode on this Windows installation")
    with pytest.raises(ValueError, match="link|junction"):
        preparation().prepare(source, tmp_path / "public")
    assert not (tmp_path / "public").exists()


def test_copy_preserves_generic_vst_tests_and_omits_only_private_case(tmp_path):
    source = tmp_path / "source"
    write(source, "tests/unit/test_vst_source.py", "def test_actual_workbook_manifest_covers_every_sheet_and_row():\n    assert False\n\ndef test_generic():\n    assert True\n")
    manifest = preparation().prepare(source, tmp_path / "public")
    text = (tmp_path / "public/tests/unit/test_vst_source.py").read_text()
    assert "def test_generic" in text and "def test_actual_workbook" not in text
    assert any("test_actual_workbook" in entry for entry in manifest["omitted_tests"])


def test_generated_workbooks_have_fixed_timestamps_for_reproducibility(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    preparation().prepare(source, tmp_path / "public")
    workbook = tmp_path / "public/docs/Sample/02_Input_Data/Product_Catalogue.xlsx"
    with zipfile.ZipFile(workbook) as archive:
        properties = archive.read("docProps/core.xml").decode()
        assert "2026-01-01T00:00:00Z" in properties
        assert properties.count("2026-01-01T00:00:00Z") == 2
        assert all(info.date_time == (2026, 1, 1, 0, 0, 0) for info in archive.infolist())


def test_nonexample_contact_addresses_are_replaced_only_in_copy(tmp_path):
    source = tmp_path / "source"
    original = write(source, "tests/unit/test_email.py", 'lower = "fixture-71966dd59294@example.invalid"\nupper = "FIXTURE-71966DD59294@EXAMPLE.INVALID"\n')
    preparation().prepare(source, tmp_path / "public")
    text = (tmp_path / "public/tests/unit/test_email.py").read_text()
    assert "private-company" not in text and "person@" not in text
    values = {}
    exec(text, values)
    assert values["lower"] == values["upper"].lower()
    assert "fixture-71966dd59294@example.invalid" in original.read_text()
