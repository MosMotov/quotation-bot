import httpx
import pytest

from app.services.peak import PeakError


def test_supplied_credential_file_maps_arrow_fields_and_token_without_logging(tmp_path, capsys):
    from app.peak_uat import load_uat_settings
    credentials = tmp_path / "API Credential.txt"
    credentials.write_text("ConnectId => own-connect\nConnectKey => own-secret\nApplicationCode => app-uat\nToken => own-user-token\n", encoding="utf-8")
    config = load_uat_settings(credentials, env_file=None, database_url="postgresql://test", peak_account_key="test-business")
    assert config.peak_connect_id == "own-connect"
    assert config.peak_connect_key == "own-secret"
    assert config.peak_user_token == "own-user-token"
    assert config.peak_environment == "UAT"
    assert config.peak_api_base_url == "https://peakengineapidev.azurewebsites.net"
    assert not capsys.readouterr().out


def test_preflight_authentication_failure_does_not_activate_or_expose_secrets(tmp_path, capsys):
    from app.peak_uat import activate, load_uat_settings
    local = tmp_path / ".env.local"
    local.write_text("QUOTATION_PROVIDER=PEAK_MOCK\nUNRELATED=keep\n", encoding="utf-8")
    original = local.read_bytes()
    config = load_uat_settings(env_file=None, database_url="postgresql://test", peak_account_key="test-business", peak_connect_id="connect", peak_connect_key="sensitive-key",
                               peak_user_token="sensitive-user")

    def handle(request):
        return httpx.Response(200, json={"PeakClientToken": {"resCode": "600", "resDesc": "sensitive-key sensitive-user"}})

    with httpx.Client(base_url=config.peak_api_base_url, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PeakError) as error:
            activate(config, local, client=client)
    assert local.read_bytes() == original
    assert "sensitive" not in str(error.value)
    assert not capsys.readouterr().out


def test_activation_requires_read_access_then_preserves_existing_settings(tmp_path):
    from app.peak_uat import activate, load_uat_settings
    local = tmp_path / ".env.local"
    local.write_text("# local settings\nQUOTATION_PROVIDER=PEAK_MOCK\nUNRELATED=keep\n", encoding="utf-8")
    config = load_uat_settings(env_file=None, database_url="postgresql://test", peak_account_key="test-business", peak_connect_id="connect", peak_connect_key="key", peak_user_token="user")
    requests = []

    def handle(request):
        requests.append((request.method, request.url.path))
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "client-token"}})
        family = request.url.path.split("/")[3]
        return httpx.Response(200, json={"Peak" + family: {family.lower(): [], "resCode": "200"}})

    with httpx.Client(base_url=config.peak_api_base_url, transport=httpx.MockTransport(handle)) as client:
        report = activate(config, local, client=client)
    assert report["status"] == "ready"
    assert {path for method, path in requests if method == "GET"} == {
        "/api/v1/Contacts", "/api/v1/Products", "/api/v1/Quotations"}
    assert [path for method, path in requests if method == "POST"] == ["/api/v1/ClientToken"]
    from dotenv import dotenv_values
    values = dotenv_values(local)
    assert values["UNRELATED"] == "keep"
    assert values["QUOTATION_PROVIDER"] == "PEAK"
    assert values["PEAK_ENVIRONMENT"] == "UAT"
    assert values["PEAK_USER_TOKEN"] == "user"
    assert "# local settings" in local.read_text(encoding="utf-8")
    assert "client-token" not in local.read_text(encoding="utf-8")


def test_uat_requires_an_explicit_business_namespace(monkeypatch):
    from app.peak_uat import load_uat_settings
    monkeypatch.delenv("PEAK_ACCOUNT_KEY", raising=False)
    with pytest.raises(PeakError, match="PEAK_ACCOUNT_KEY"):
        load_uat_settings(env_file=None, database_url="postgresql://test")


def test_activation_rejects_credentials_that_dotenv_would_interpolate(tmp_path):
    from app.peak_uat import activate, load_uat_settings
    local = tmp_path / ".env.local"
    config = load_uat_settings(env_file=None, database_url="postgresql://test", peak_account_key="test-business",
                               peak_connect_id="connect", peak_connect_key="${SENSITIVE_VARIABLE}", peak_user_token="user")

    def handle(request):
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "client-token"}})
        family = request.url.path.split("/")[3]
        return httpx.Response(200, json={"Peak" + family: {family.lower(): [], "resCode": "200"}})

    with httpx.Client(base_url=config.peak_api_base_url, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PeakError, match="interpolation"):
            activate(config, local, client=client)
    assert not local.exists()
