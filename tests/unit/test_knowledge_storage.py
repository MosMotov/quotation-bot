from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
import hashlib

import pytest

from app.clock import FixedTrialClock
from app.services.product_knowledge import ProductKnowledgeService


def test_low_storage_defers_new_datasheet_before_file_or_database_writes(tmp_path, monkeypatch):
    factory = Mock()
    service = ProductKnowledgeService(factory, FixedTrialClock(), tmp_path)
    monkeypatch.setattr("app.services.product_knowledge.shutil.disk_usage",
        lambda path: SimpleNamespace(free=512 * 1024**2))
    with pytest.raises(ValueError, match="Storage reserve:"):
        service.store_document("https://maker.example/spec", b"spec", "text/html", [{"text": "spec"}])
    factory.begin.assert_not_called()
    assert not list(tmp_path.rglob("*.html"))


def test_low_storage_still_allows_reusing_an_existing_verified_file(tmp_path, monkeypatch):
    content = b"existing datasheet"
    digest = hashlib.sha256(content).hexdigest()
    path = tmp_path / digest[:2] / (digest + ".html")
    path.parent.mkdir()
    path.write_bytes(content)
    factory = MagicMock()
    session = factory.begin.return_value.__enter__.return_value
    session.scalar.side_effect = [SimpleNamespace(id=1), SimpleNamespace(id=2, is_current=False)]
    service = ProductKnowledgeService(factory, FixedTrialClock(), tmp_path)
    monkeypatch.setattr("app.services.product_knowledge.shutil.disk_usage", lambda path: SimpleNamespace(free=0))
    assert service.store_document("https://maker.example/spec", content, "text/html", [{"text": "spec"}]) == 2
    assert path.read_bytes() == content
