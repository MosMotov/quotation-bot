"""Retired VST importer entry point."""

from app.services.vst_import import DISABLED_MESSAGE


def main():
    raise SystemExit(DISABLED_MESSAGE)


if __name__ == "__main__":
    main()
