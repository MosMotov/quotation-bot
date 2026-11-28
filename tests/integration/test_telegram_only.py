import pytest
from sqlalchemy import func, select

from app.persistence.models import Job
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_telegram_workflow import _service, _email, _callback


def test_disabled_email_rejects_old_buttons_without_queueing_or_notifying(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow.email_intake_enabled = False
    email_id = _email(factory, {'request_id': 'DISABLED-EMAIL', 'body': 'M185 x2'})
    with pytest.raises(ValueError, match='Telegram'):
        workflow.notify_email(email_id)
    assert gateway.messages == []
    workflow.handle_update(_callback(901, f'e:{email_id}:y'))
    with pytest.raises(ValueError, match='Telegram'):
        workflow.process_enquiry_email(email_id)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == 0
    assert all('Analyzing email' not in text for _, text, _ in gateway.messages)
