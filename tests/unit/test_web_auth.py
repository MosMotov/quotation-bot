from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.web_auth import WebPasswordGate
import pytest


def test_public_deployment_cannot_silently_skip_enabled_password(monkeypatch):
    from app.main import create_app
    from app.config import get_settings
    settings = get_settings().model_copy(update={"web_login_enabled": True, "web_login_password": None,
                                                 "app_base_url": "https://quotation.example"})
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    with pytest.raises(RuntimeError, match="Web login requires a password"):
        create_app()


def client():
    app = FastAPI()
    app.add_middleware(WebPasswordGate, username='quotation', password='test-password')
    @app.get('/private')
    def private():
        return {'private': True}
    @app.post('/change')
    def change():
        return {'changed': True}
    return TestClient(app)


def test_gate_covers_data_docs_and_unknown_paths():
    web = client()
    for path in ['/private', '/docs', '/openapi.json', '/health', '/metrics', '/files/1']:
        response = web.get(path)
        assert response.status_code == 401
        assert 'Basic' in response.headers['www-authenticate']
    assert web.get('/private', auth=('quotation', 'wrong')).status_code == 401
    assert web.get('/private', headers={'Authorization': 'Basic !!!'}).status_code == 401
    response = web.get('/private', auth=('quotation', 'test-password'))
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'


def test_cross_site_or_missing_origin_cannot_change_data():
    web = client()
    auth = ('quotation', 'test-password')
    for origin in ['', 'https://evil.example', 'null']:
        assert web.post('/change', auth=auth, headers={'Origin': origin}).status_code == 403
    assert web.post('/change', auth=auth, headers={'Origin': 'http://testserver'}).status_code == 200
