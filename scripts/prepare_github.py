"""Create a new, curated public copy; never modify or delete the source."""
import argparse
import ast
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import zipfile


ROOT_FILES = {
    "AGENTS.md", ".dockerignore", "alembic.ini", "docker-compose.yml", "Dockerfile",
    "pyproject.toml", "requirements-build.lock", "requirements-windows.lock", "runtime-lock.json",
    "activate-restore.ps1", "backup-local.ps1", "check-system.ps1", "install-local.ps1",
    "local-process-helpers.ps1", "restore-local.ps1", "start-demo.bat", "start-local.ps1",
    "stop-demo.bat", "stop-local.ps1", "reset-demo.bat", "supervise-local.ps1",
    "start-mobile.ps1", "stop-mobile.ps1", "install.ps1",
}
DOCS = {
    "ARCHITECTURE_AND_LIMITATIONS.md", "LOCAL_MAINTENANCE.md", "RUNTIME_MONITORING.md",
    "TELEGRAM_TEXT_REQUESTS.md", "TELEGRAM_SUPPLIER_UPLOADS.md", "WEB_QUOTATION_OFFERS.md",
    "RETAILER_SEARCH.md", "TELEGRAM_TEAM_AND_GMAIL.md",
    "MOBILE_ACCESS.md", "DOCUMENT_SEARCH.md", "DATASHEET_OCR.md", "KNOWLEDGE_ROLLOUT.md",
    "PRODUCT_IDENTITY_SCOPE.md", "SUPPLIER_SEARCH_BENCHMARK.md",
}
OMITTED_TESTS = {
    "tests/acceptance/test_m3_baselines.py": "Assertions on the excluded original sample pack",
    "tests/unit/importers/test_sample_pack.py": "Assertions on the excluded original sample pack",
    "tests/unit/test_fixture_parser.py": "Reads the excluded original customer enquiry pack",
    "tests/unit/test_enquiry_eval.py": "Uses excluded customer image regression fixtures",
}
OMITTED_FUNCTIONS = {
    "tests/unit/test_vst_source.py": {"test_actual_workbook_manifest_covers_every_sheet_and_row"},
    "tests/integration/test_import_pipeline.py": {"test_supplied_baselines_import_twice_without_duplicate_records"},
}
EXTERNAL_ASSETS = [
    "Real supplier catalogues, mappings and customer enquiries: import privately after installation.",
    "Seller profile JSON: set QUOTATION_SELLER_PROFILE_FILE to a private file when needed.",
    "Gmail OAuth client credentials and tokens, Telegram bot token/owner ID, PEAK and Serper credentials: configure privately.",
    "Original VST workbook and customer image regression suite: intentionally excluded; their dependent tests are recorded below.",
    "Decorative web hero image strength-hero.jpg: excluded because public distribution provenance is unverified; the UI uses its CSS background fallback.",
]
EXCLUDED_CATEGORIES = [
    "Live .env files, credentials, secrets, tokens and account-specific configuration",
    "Business catalogues, supplier mappings, customer emails/images and original sample workbooks",
    "Historical plans/specifications, milestone documents, pricing proposals and recovery logs",
    "Virtual environments, package metadata, caches, builds, logs, backups and generated output",
    "Screenshots, private documents, seller profiles and unapproved binary assets",
]
GITIGNORE = """.env
.env.*
!.env.example
!.env.local.example
!.env.uat.example
secrets/
data/
output/
tmp/
build/
dist/
backups/
restores/
.venv*/
__pycache__/
*.py[cod]
*.egg-info/
.pytest_cache/
.ruff_cache/
.tmp*/
.coverage*
htmlcov/
*.log
docs/NewSample/
docs/peakapi/
"""

# Release templates live beside this script so installation docs survive regeneration.
README = Path(__file__).with_name("public_readme.md").read_text(encoding="utf-8")
PUBLIC_AGENTS = Path(__file__).with_name("public_agents.md").read_text(encoding="utf-8")


def allowed(name):
    path = Path(name)
    if name in {"deployment/profile.box", ".github/workflows/installation-key.yml"}:
        return True
    if any(part.startswith(".") or part == "__pycache__" or part.endswith(".egg-info") for part in path.parts):
        return name in {".env.example", ".env.local.example", ".env.uat.example", ".dockerignore"}
    if name in ROOT_FILES:
        return True
    if path.parts[0] == "docs":
        return len(path.parts) == 2 and path.name in DOCS
    if name in OMITTED_TESTS or name.startswith("tests/fixtures/enquiry_images/"):
        return False
    if name.startswith(("src/app/", "src/mock_quotation/")):
        if path.suffix in {".py", ".html", ".css", ".ps1"}:
            return True
        return (name.startswith("src/app/prompts/") and path.suffix in {".md", ".json"}
                or path.parent.as_posix() in {"src/app/quotation_assets/fonts", "src/mock_quotation/fonts"}
                and path.name in {"Sarabun-Regular.ttf", "Sarabun-Bold.ttf", "OFL.txt"})
    if path.parts[0] == "tests":
        return path.suffix == ".py" or name in {"tests/fixtures/windows-script-compose.yml", "tests/fixtures/supplier_benchmark_scenarios.json"}
    return (path.parts[0] == "migrations" and (path.suffix == ".py" or path.name == "script.py.mako")
            or name == "docker/postgres/init-test-db.sql"
            or path.parts[0] == "scripts" and (path.suffix in {".py", ".ps1"}
                or path.name in {"public_readme.md", "public_agents.md"}))


def sanitized_example(text):
    lines = []
    for line in text.splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            key = key.strip()
            if key in {"TELEGRAM_ALLOWED_USER_ID", "TELEGRAM_ALLOWED_CHAT_ID"}:
                value = "0"
            elif key == "GMAIL_MANAGED_TOKEN_FILE":
                value = "./secrets/gmail-managed-token.json"
            elif key == "PEAK_ACCOUNT_KEY":
                value = "example-uat"
            elif key == "POSTGRES_PASSWORD":
                value = ""
            elif key == "DATABASE_URL":
                value = ""
            elif key == "PEAK_TOKEN_CREDENTIAL_FIELD":
                value = "connectKey"
            elif re.search(r"TOKEN|SECRET|API_KEY|CONNECT_ID|CONNECT_KEY|CLIENT_ID|_FILE$|PASSWORD", key):
                value = ""
            elif ":\\" in value or "@" in value:
                value = ""
            line = f"{key}={value}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def without_private_tests(text, names):
    lines = text.splitlines(keepends=True)
    for node in reversed(ast.parse(text).body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            start = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
            del lines[start - 1:node.end_lineno]
    return "".join(lines)


def sanitized_contacts(text):
    def replace(match):
        address = match.group()
        domain = address.rsplit("@", 1)[1].lower()
        if domain in {"example.com", "example.org", "example.net", "test.com"} or domain.endswith((".invalid", ".test")):
            return address
        replacement = "fixture-" + hashlib.sha256(address.lower().encode()).hexdigest()[:12] + "@example.invalid"
        return replacement.upper() if address == address.upper() else replacement
    return re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", replace, text)


def synthetic_assets(destination):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    generated = []

    def save(workbook, name):
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        workbook.properties.creator = "Synthetic public demonstration"
        workbook.properties.created = workbook.properties.modified = datetime(2026, 1, 1)
        workbook.save(path)
        # ZIP member timestamps otherwise change generated checksums between runs.
        with zipfile.ZipFile(path) as archive:
            members = [(info, archive.read(info.filename)) for info in archive.infolist()]
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for info, data in members:
                info.date_time = (2026, 1, 1, 0, 0, 0)
                if info.filename == "docProps/core.xml":
                    data = re.sub(rb"(<dcterms:modified[^>]*>)[^<]+", rb"\g<1>2026-01-01T00:00:00Z", data)
                archive.writestr(info, data)
        generated.append(name)

    def table(name, sheet_name, headers, rows):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = sheet_name
        sheet["A1"] = "SYNTHETIC PUBLIC DEMO - no real supplier or customer data"
        for column, value in enumerate(headers, 1):
            sheet.cell(6, column, value)
        for row in rows:
            sheet.append(row)
        save(workbook, f"docs/Sample/02_Input_Data/{name}")

    models = [("AT14", "U7", 32), ("BR14", "U7", 32), ("EX14", "U5", 16),
              ("LG14", "U7", 32), ("CE14", "R7", 32)]
    models.extend((f"DEMO{i:02}", "U5", 8) for i in range(6, 17))
    rows, supplier_a, supplier_b = [], [], []
    for index, (model, cpu, ram) in enumerate(models):
        sku = f"TRIAL-{model}-{cpu}-{ram}-512-P3"
        rows.append([sku, "Trial", model, "Business notebook", {"U7": "Core Ultra 7", "U5": "Core Ultra 5", "R7": "Ryzen 7"}[cpu],
                     ram, 64, 512, "Windows 11 Pro", 3, "Discontinued" if model == "LG14" else "Active",
                     "Synthetic demonstration", f"MPN-{model}-001", f"Trial {model} Business Notebook", "piece", 14])
        cost = {"AT14": 28000, "BR14": 27900, "EX14": 18500, "CE14": 24100}.get(model, 30000)
        supplier_a.append([sku, "Synthetic notebook", cost + 500, 12, "THB", datetime(2026, 9, 18, 9), "Demo warehouse"])
        if index < 14:
            supplier_b.append([sku, "Synthetic notebook", cost if index != 10 else 0, 50, "THB", "18/09/2026 09:00:00", "Demo warehouse"])
    table("Product_Catalogue.xlsx", "Products", ["SKU", "Brand", "Model", "Category", "CPU family", "Installed RAM GB", "Max RAM GB", "SSD GB", "OS edition", "Included warranty years", "Lifecycle", "Notes", "Manufacturer part number", "Product name", "Unit of measure", "Screen size inches"], rows)
    table("Supplier_A_Baseline.xlsx", "Stock Price", ["SKU", "Description", "Cost_THB", "Available_Qty", "Currency", "Updated_At", "Warehouse"], supplier_a)
    table("Supplier_B_Baseline.xlsx", "Dealer List", ["Item Code", "Model Description", "Dealer Price", "Qty Ready", "Money", "Checked On", "Ship From"], supplier_b)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Draft Quote"
    sheet["A1"] = "SYNTHETIC DEMONSTRATION QUOTATION TEMPLATE"
    for cell, label in {"A5": "Quote", "D5": "Version", "A6": "Request", "D6": "Status", "A7": "Customer", "D7": "Date", "D8": "Tax"}.items():
        sheet[cell] = label
    for column, label in enumerate(["No.", "SKU", "Description", "Quantity", "Unit price", "Amount"], 1):
        cell = sheet.cell(12, column, label)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="244062")
        sheet.column_dimensions[get_column_letter(column)].width = [6, 31, 42, 12, 16, 19][column - 1]
    for row in range(13, 18):
        sheet.cell(row, 1, row - 12)
        sheet.cell(row, 6, f"=D{row}*E{row}")
    sheet["A19"], sheet["F19"] = "TOTAL (THB)", "=SUM(F13:F17)"
    save(workbook, "docs/Sample/04_Quotation_Template/Draft_Quotation_Template.xlsx")
    enquiries = [{"request_id": f"ENQ-{i:03}", "customer_name": "Synthetic customer", "from": "customer@example.invalid",
                  "subject": "Synthetic demonstration enquiry", "body": "Core Ultra 7 32GB 512GB Windows 11 Pro business notebook"}
                 for i in range(1, 6)]
    name = "docs/Sample/03_Customer_Enquiries/Customer_Enquiries.json"
    (destination / name).parent.mkdir(parents=True, exist_ok=True)
    (destination / name).write_text(json.dumps(enquiries, indent=2) + "\n", encoding="utf-8")
    generated.append(name)
    return generated


def prepare(source, destination):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if not source.is_dir():
        raise ValueError("Source must be an existing project directory")
    if destination.exists() or destination.is_relative_to(source) or source.is_relative_to(destination):
        raise ValueError("Destination must be new and must not overlap the source")
    selected = []
    for directory, folders, files in os.walk(source, followlinks=False):
        root = Path(directory)
        for name in [*folders, *files]:
            path = root / name
            attributes = getattr(path.lstat(), "st_file_attributes", 0)
            if path.is_symlink() or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                # OneDrive placeholders are regular files; directory links/junctions are unsafe.
                if path.is_symlink() or path.is_dir():
                    raise ValueError("Source contains a link or junction; remove it before preparing")
        folders[:] = [name for name in folders if (not name.startswith(".") or name == ".github") and name not in {"__pycache__", "data", "secrets", "output", "tmp", "build", "dist", "backups"} and not name.endswith(".egg-info")]
        for name in files:
            path = root / name
            relative = path.relative_to(source).as_posix()
            if allowed(relative):
                selected.append((relative, path))
    destination.mkdir(parents=True, exist_ok=False)
    sanitized = []
    for relative, path in sorted(selected):
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if relative.startswith(".env."):
            target.write_text(sanitized_example(path.read_text(encoding="utf-8-sig")), encoding="utf-8")
        elif relative in OMITTED_FUNCTIONS:
            target.write_text(without_private_tests(path.read_text(encoding="utf-8-sig"), OMITTED_FUNCTIONS[relative]), encoding="utf-8")
        elif path.suffix in {".py", ".md", ".html", ".css", ".ps1", ".yml", ".json"}:
            original = path.read_text(encoding="utf-8-sig")
            content = sanitized_contacts(original)
            if relative == "docker-compose.yml":
                content = content.replace("${POSTGRES_PASSWORD:-quotation}", "${POSTGRES_PASSWORD:?Run scripts/setup_local.py first}")
            target.write_text(content, encoding="utf-8")
            if content != original:
                sanitized.append(relative)
        elif relative == "alembic.ini":
            content = re.sub(r"(?m)^sqlalchemy.url\s*=.*$", "# Runtime/test launcher must provide DATABASE_URL via its private environment.", path.read_text(encoding="utf-8-sig"))
            target.write_text(content, encoding="utf-8")
        else:
            target.write_bytes(path.read_bytes())
    generated = synthetic_assets(destination)
    for name, content in {"README.md": README, "AGENTS.md": PUBLIC_AGENTS, ".gitignore": GITIGNORE}.items():
        (destination / name).write_text(content, encoding="utf-8")
        generated.append(name)
    manifest = {"format_version": 1, "excluded_categories": EXCLUDED_CATEGORIES,
                "external_assets": EXTERNAL_ASSETS, "generated_files": sorted(generated), "sanitized_contact_files": sanitized,
                "omitted_tests": [f"{name}: {reason}" for name, reason in sorted(OMITTED_TESTS.items())]
                + [f"{name}::{function}: depends on excluded original data" for name, names in sorted(OMITTED_FUNCTIONS.items()) for function in sorted(names)],
                "sha256": {path.relative_to(destination).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                           for path in sorted(destination.rglob("*")) if path.is_file()}}
    (destination / "STAGING_MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    arguments = parser.parse_args()
    try:
        result = prepare(arguments.source, arguments.destination)
    except (ValueError, OSError) as error:
        parser.exit(1, f"Preparation failed: {error}\n")
    print(f"Prepared {len(result['sha256'])} files in {arguments.destination.resolve()}")
