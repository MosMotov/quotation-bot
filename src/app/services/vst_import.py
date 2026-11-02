"""Reject legacy imports without accessing files, models, or the database."""

DISABLED_MESSAGE = (
    "Legacy VST importer is disabled. "
    "Upload supplier XLSX/CSV files through Telegram and confirm the import there."
)


class VstImportService:
    def __init__(self, factory, clock):
        pass

    def stage(self, path):
        raise RuntimeError(DISABLED_MESSAGE)

    def publish(self, import_id, source, analysis):
        raise RuntimeError(DISABLED_MESSAGE)
