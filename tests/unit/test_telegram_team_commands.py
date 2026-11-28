from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.clock import FixedTrialClock
from app.telegram.fake import FakeTelegramGateway
from app.services.telegram_workflow import TelegramWorkflowService


def message(text, user=11, chat=-100, reply_user=None):
    result = {"message_id": 1, "text": text, "from": {"id": user},
              "chat": {"id": chat, "type": "supergroup" if chat < 0 else "private"}}
    if reply_user is not None:
        result["reply_to_message"] = {"message_id": 2, "from": {"id": reply_user}}
    return result


@pytest.fixture
def team_factory():
    from app.persistence.models import TelegramTeamGroup, TelegramTeamMember
    engine = create_engine("sqlite://")
    TelegramTeamGroup.__table__.create(engine)
    TelegramTeamMember.__table__.create(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def make_team(factory):
    from app.services.telegram_team import TelegramTeam
    return TelegramTeam(factory, FixedTrialClock(), owner_id=11, default_chat_id=11)


def test_owner_binds_durable_group_and_grants_revokes_reply_member(team_factory):
    team = make_team(team_factory)
    assert not team.is_allowed(22, -100)
    assert "-100" in team.handle_command(message("/setgroup@quote_bot"))
    assert team.active_chat_id == -100
    assert "22" in team.handle_command(message("/allow", reply_user=22))
    assert make_team(team_factory).is_allowed(22, -100)
    assert not team.is_allowed(22, 22)
    assert not team.is_allowed(22, -200)
    assert "22" in team.handle_command(message("/team", chat=11))
    team.handle_command(message("/revoke", chat=11, reply_user=22))
    assert not make_team(team_factory).is_allowed(22, -100)


def test_only_owner_manages_and_only_groups_can_bind(team_factory):
    team = make_team(team_factory)
    for text in ("/setgroup", "/allow", "/revoke", "/team"):
        assert "เจ้าของ" in team.handle_command(message(text, user=22, reply_user=33))
    assert "กลุ่ม" in team.handle_command(message("/setgroup", chat=11))
    assert "Reply" in team.handle_command(message("/allow", chat=11))
    assert team.active_chat_id == 11


def test_whoami_exposes_only_own_identifiers(team_factory):
    result = make_team(team_factory).handle_command(message("/whoami@quote_bot", user=44, chat=-200))
    assert "44" in result and "-200" in result
    assert "11" not in result


def workflow(factory, **extra):
    return TelegramWorkflowService(factory=factory, clock=FixedTrialClock(), gateway=FakeTelegramGateway(),
        allowed_user_id=11, allowed_chat_id=11, template_path=Path("template.xlsx"), output_dir=Path("output"),
        app_base_url="http://localhost", **extra)


def test_coworker_callback_uses_actual_actor_and_resets_context(team_factory, monkeypatch):
    service = workflow(team_factory)
    service.team.handle_command(message("/setgroup"))
    service.team.handle_command(message("/allow", reply_user=22))
    monkeypatch.setattr(service, "_receipt_status", lambda _: None)
    receipts, actors = [], []
    monkeypatch.setattr(service, "_record_receipt", lambda *args: receipts.append(args))
    monkeypatch.setattr(service, "_dispatch", lambda _: actors.append(service.actor_user_id))
    service.handle_update({"update_id": 1, "callback_query": {"id": "x", "from": {"id": 22},
        "message": {"chat": {"id": -100}}, "data": "c:1:u"}})
    assert actors == [22]
    assert receipts[-1][2] == 22 and receipts[-1][5] == "COMPLETED"
    assert service.actor_user_id is None
    assert service.allowed_user_id == 11


def test_menu_checks_team_and_uses_current_mobile_origin(team_factory, monkeypatch, tmp_path):
    service = workflow(team_factory)
    monkeypatch.setattr(service, "_receipt_status", lambda _: None)
    monkeypatch.setattr(service, "_record_receipt", lambda *args: None)
    log = tmp_path / "logs" / "mobile.log"
    log.parent.mkdir()
    (tmp_path / "mobile-enabled").touch()
    monkeypatch.setenv("QUOTATION_TUNNEL_LOG", str(log))
    for index, host in enumerate(("first", "second")):
        origin = f"https://{host}.trycloudflare.com"
        log.write_text("INF |  " + origin + "  |")
        service.handle_update({"update_id": index + 1, "message": message("/menu@quote_bot", chat=11)})
        links = [url for row in service.gateway.messages[-1][2] for _, url in row]
        assert len(links) == 11 and all(url.startswith(origin + "/") for url in links)
    service.handle_update({"update_id": 3, "message": message("/menu", user=12, chat=11)})
    assert len(service.gateway.messages) == 2
    log.write_text("ERR Post https://api.trycloudflare.com/tunnel failed")
    service.handle_update({"update_id": 4, "message": message("/start", chat=11)})
    assert service.gateway.messages[-1][2] is None and "/menu" in service.gateway.messages[-1][1]


def test_revoked_user_cannot_replay_completed_callback_or_edit_message(team_factory, monkeypatch):
    service = workflow(team_factory)
    monkeypatch.setattr(service, "_receipt_status", lambda _: "COMPLETED")
    monkeypatch.setattr(service, "_record_receipt", lambda *args: None)
    service.handle_update({"update_id": 1, "callback_query": {"id": "x", "from": {"id": 22},
        "message": {"message_id": 1, "chat": {"id": 11}, "text": "secret"}, "data": "e:1:n"}})
    assert service.gateway.answers[-1][1] == "Not authorized"
    assert service.gateway.edits == []


def test_rejected_selection_explains_failure_in_chat(team_factory, monkeypatch):
    service = workflow(team_factory)
    monkeypatch.setattr(service, "_receipt_status", lambda _: None)
    receipts = []
    monkeypatch.setattr(service, "_record_receipt", lambda *args: receipts.append(args))
    def reject(_):
        raise ValueError("ราคาจำลอง (MOCK) ใช้กับ PEAK Production ไม่ได้ กรุณานำเข้าต้นทุนจริงก่อน")
    monkeypatch.setattr(service, "_dispatch", reject)
    service.handle_update({"update_id": 1, "callback_query": {"id": "x", "from": {"id": 11},
        "message": {"chat": {"id": 11}}, "data": "c:35:u"}})
    assert receipts[-1][5] == "REJECTED"
    assert "MOCK" in service.gateway.messages[-1][1]
    assert "ต้นทุนจริง" in service.gateway.messages[-1][1]


def test_reconnect_message_consumed_before_receipts(team_factory, monkeypatch):
    class Reconnect:
        def handle_message(self, value):
            return True
    service = workflow(team_factory, gmail_reconnect=Reconnect())
    def unexpected(*args):
        pytest.fail("OAuth message entered normal receipt processing")
    monkeypatch.setattr(service, "_receipt_status", unexpected)
    service.handle_update({"update_id": 1, "message": message("https://developers.google.com/oauthplayground?code=secret", chat=11)})
