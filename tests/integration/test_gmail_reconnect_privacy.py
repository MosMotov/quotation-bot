from sqlalchemy import func, select

from app.config import Settings
from app.persistence.models import TelegramTextRequest, TelegramUpdateReceipt
from app.services.gmail_reconnect import GmailReconnect
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_telegram_workflow import _service


def test_reply_to_oauth_callback_never_reaches_work_receipts_or_ai(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow.handle_update({"update_id": 1, "message": {"message_id": 1,
        "from": {"id": 101}, "chat": {"id": -100, "type": "supergroup"}, "text": "/setgroup"}})
    workflow.gmail_reconnect = GmailReconnect(Settings(_env_file=None,
        database_url="postgresql://unused", telegram_allowed_user_id=101,
        gmail_managed_token_file=str(tmp_path / "token.json")), gateway)
    with factory() as session:
        receipt_count = session.scalar(select(func.count()).select_from(TelegramUpdateReceipt))
    private_url = "https://developers.google.com/oauthplayground?code=private-code&state=private-state"
    workflow.handle_update({"update_id": 2, "message": {"message_id": 2,
        "from": {"id": 101}, "chat": {"id": -100, "type": "supergroup"},
        "text": "Did that work?", "reply_to_message": {"message_id": 3,
            "from": {"id": 101}, "text": private_url}}})
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(TelegramTextRequest)) == 0
        assert session.scalar(select(func.count()).select_from(TelegramUpdateReceipt)) == receipt_count
    assert gateway.deleted_messages == [(-100, 2)]
    assert all(private_url not in text and "private-code" not in text for _, text, _ in gateway.messages)
