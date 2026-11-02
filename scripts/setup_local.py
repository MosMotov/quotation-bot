"""Create fresh, ignored Windows configuration without printing credentials."""
from pathlib import Path
import secrets


def create_config(root):
    root = Path(root).resolve()
    targets = [root / ".env", root / ".env.local"]
    if any(path.exists() for path in targets):
        raise FileExistsError("Existing .env or .env.local found; edit it locally instead of overwriting.")
    values = {}
    for name in (".env.example", ".env.local.example"):
        for line in (root / name).read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    password = secrets.token_hex(24)
    values.update(
        POSTGRES_DB="quotation", POSTGRES_USER="quotation", POSTGRES_PASSWORD=password,
        DATABASE_URL=f"postgresql+psycopg://quotation:{password}@127.0.0.1:5432/quotation",
        APP_BASE_URL="http://127.0.0.1:8000",
        QUOTATION_PROVIDER="PEAK_MOCK", QUOTATION_PROVIDER_URL="http://127.0.0.1:8010",
        PEAK_TOKEN_CREDENTIAL_FIELD="connectKey", TELEGRAM_DATA_DIR="./data/telegram",
        GMAIL_ATTACHMENT_DIR="./data/gmail/attachments",
    )
    # Create exclusively even if another installer races the initial existence check.
    with targets[0].open("x", encoding="utf-8") as handle:
        handle.write("".join(f"{key}={values[key]}\n" for key in ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD")))
    with targets[1].open("x", encoding="utf-8") as handle:
        handle.write("# Private machine configuration. Never commit this file.\n")
        handle.write("".join(f"{key}={value}\n" for key, value in values.items()))
    (root / "secrets").mkdir(exist_ok=True)


if __name__ == "__main__":
    try:
        create_config(Path(__file__).resolve().parents[1])
    except (OSError, ValueError) as error:
        raise SystemExit(f"Configuration not created: {type(error).__name__}. Existing files are preserved.")
    print("Created .env and .env.local with a new database password. Complete integrations using README.md.")
