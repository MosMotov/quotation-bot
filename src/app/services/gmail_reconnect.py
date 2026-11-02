"""Owner-only OAuth recovery without an inbound public callback endpoint."""

import base64
import csv
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx


REDIRECT_URI = "https://developers.google.com/oauthplayground"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
TOKEN_URL = "https://oauth2.googleapis.com/token"
PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"


def _oauth_text(text):
    fields = set(re.findall(r"(?:^|[?&#\s])(code|state|error|access_token|refresh_token)=",
        text.lower()))
    return ("oauthplayground" in text.lower() or bool(fields & {"access_token", "refresh_token"})
        or "state" in fields and bool(fields & {"code", "error"}))


_MESSAGE_CONTEXT_KEYS = ("reply_to_message", "quote", "external_reply", "content", "message")


def _oauth_content(message):
    pending = [message]
    seen = set()
    while pending:
        node = pending.pop()
        if not isinstance(node, dict) or id(node) in seen:
            continue
        seen.add(id(node))
        if len(seen) > 64:
            return True
        if any(isinstance(node.get(key), str) and _oauth_text(node[key]) for key in ("text", "caption")):
            return True
        pending.extend(node.get(key) for key in _MESSAGE_CONTEXT_KEYS)
    return False


def _email(value):
    if not isinstance(value, str) or len(value) > 254 or not re.fullmatch(
        r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,63}", value
    ):
        raise ValueError("A valid expected mailbox is required") from None
    return value.lower()


def _protect(path):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        # ACL the directory before creating any file containing credentials.
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW, "timeout": 10}
        account = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"],
            text=True, **flags)
        sid = next(csv.reader([account.strip()]))[1]
        security = ctypes.WinDLL("advapi32", use_last_error=True)
        convert = security.ConvertStringSecurityDescriptorToSecurityDescriptorW
        convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
        convert.restype = wintypes.BOOL
        set_security = security.SetFileSecurityW
        set_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
        set_security.restype = wintypes.BOOL
        descriptor = ctypes.c_void_p()
        inheritance = "OICI" if path.is_dir() else ""
        if not convert(f"D:P(A;{inheritance};FA;;;{sid})", 1, ctypes.byref(descriptor), None):
            raise OSError("Could not protect credential storage") from None
        try:
            if not set_security(str(path), 0x80000004, descriptor):
                raise OSError("Could not protect credential storage") from None
        finally:
            free = ctypes.WinDLL("kernel32").LocalFree
            free.argtypes = [ctypes.c_void_p]
            free.restype = ctypes.c_void_p
            free(descriptor)
    else:
        path.chmod(0o700 if path.is_dir() else 0o600)


def _atomic_json(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    _protect(path.parent)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as target:
            _protect(Path(temporary))
            json.dump(content, target)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _read_json(path):
    if path.stat().st_size > 8192:
        raise ValueError("Invalid credential state") from None
    result = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(result, dict):
        raise ValueError("Invalid credential state") from None
    return result


@contextmanager
def _session_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    _protect(path.parent)
    with path.open("a+b") as lock:
        _protect(path)
        if not path.stat().st_size:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


class GmailReconnect:
    def __init__(self, config, gateway, client=None):
        self.config = config
        self.gateway = gateway
        self.client = client or httpx.Client(timeout=30, follow_redirects=False)
        self.token_path = Path(getattr(config, "gmail_managed_token_file", None)
            or "secrets/gmail-managed-token.json")
        self.session_path = self.token_path.with_name("gmail-reconnect-session.json")
        self.lock_path = self.session_path.with_suffix(".lock")
        self._lock = threading.Lock()

    @staticmethod
    def is_sensitive_message(message):
        text = str(message.get("text") or message.get("caption") or "")
        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.strip() else ""
        return command in {"/gmail_reconnect", "/gmail_cancel"} or _oauth_content(message)

    def handle_message(self, message):
        if not self.is_sensitive_message(message):
            return False
        with self._lock:
            self._handle(message)
        return True

    def _send(self, chat_id, text, buttons=None):
        try:
            self.gateway.send_message(chat_id, text, buttons)
        except Exception:
            # Telegram transport errors can contain the authorization link.
            pass

    def _handle(self, message):
        text = str(message.get("text") or message.get("caption") or "").strip()
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        user_id = (message.get("from") or {}).get("id")
        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""
        nested_oauth = any(_oauth_content(message.get(key)) for key in _MESSAGE_CONTEXT_KEYS)
        if _oauth_content(message):
            command = ""
        is_command = command in {"/gmail_reconnect", "/gmail_cancel"}
        if not is_command:
            try:
                self.gateway.delete_message(chat_id, message["message_id"])
            except Exception:
                self._send(chat_id, "กรุณาลบข้อความ OAuth นี้ด้วยตนเอง ข้อความผ่าน Telegram แล้ว การลบไม่รับประกันว่าจะลบสำเนาทั้งหมดได้")
        if (not self.config.telegram_allowed_user_id
                or user_id != self.config.telegram_allowed_user_id
                or chat_id != user_id or chat.get("type", "private") != "private"):
            self._send(chat_id, "การเชื่อมต่อ Gmail ทำได้เฉพาะเจ้าของในแชตส่วนตัวกับบอต")
            return
        if nested_oauth:
            self._send(chat_id, "ข้อความอ้างอิงมีข้อมูล OAuth กรุณาส่งที่อยู่ตอบกลับโดยตรงในแชตส่วนตัวนี้")
            return
        if command == "/gmail_cancel":
            try:
                with _session_lock(self.lock_path):
                    self.session_path.unlink(missing_ok=True)
                self._send(chat_id, "ยกเลิกการเชื่อมต่อ Gmail แล้ว")
            except OSError:
                self._send(chat_id, "ยกเลิกการเชื่อมต่อ Gmail ไม่สำเร็จ กรุณาลองใหม่")
            return
        if os.environ.get("GMAIL_REFRESH_TOKEN"):
            self._send(chat_id, "ลบตัวแปรสภาพแวดล้อม Windows ชื่อ GMAIL_REFRESH_TOKEN และเริ่ม worker ใหม่ก่อนเชื่อมต่อ Gmail")
            return
        try:
            if command == "/gmail_reconnect":
                self._begin(chat_id, text)
            else:
                self._complete(chat_id, text)
        except Exception:
            self._send(chat_id, "เชื่อมต่อ Gmail ไม่สำเร็จ ข้อมูลรับรองเดิมยังอยู่ เริ่มใหม่ด้วย /gmail_reconnect")

    def _secret(self, name):
        value = getattr(self.config, name, None)
        if hasattr(value, "get_secret_value"):
            value = value.get_secret_value()
        if value:
            return str(value).strip()
        path = getattr(self.config, name + "_file", None)
        return Path(path).read_text(encoding="utf-8").strip() if path else None

    def _token(self, **fields):
        client_id = self._secret("gmail_client_id")
        client_secret = self._secret("gmail_client_secret")
        if not client_id or not client_secret:
            raise ValueError("Configure the Google OAuth client first") from None
        response = self.client.post(TOKEN_URL,
            data={"client_id": client_id, "client_secret": client_secret, **fields},
            follow_redirects=False)
        response.raise_for_status()
        body = response.json()
        if not isinstance(body.get("access_token"), str) or not body["access_token"]:
            raise ValueError("Google credential validation failed") from None
        return body

    def _profile(self, token):
        response = self.client.get(PROFILE_URL,
            headers={"Authorization": "Bearer " + token}, follow_redirects=False)
        response.raise_for_status()
        return _email(response.json()["emailAddress"])

    def _expected(self, explicit):
        expected = None
        if self.token_path.exists():
            expected = _email(_read_json(self.token_path)["email_address"])
        if not expected:
            configured = getattr(self.config, "gmail_expected_email", None)
            configured = _email(configured) if configured else None
            try:
                refresh_token = self._secret("gmail_refresh_token")
                if refresh_token:
                    expected = self._profile(self._token(grant_type="refresh_token",
                        refresh_token=refresh_token)["access_token"])
            except Exception:
                pass
            if expected and configured and expected != configured:
                raise ValueError("Configured mailbox conflicts with the existing Gmail account") from None
            expected = expected or configured
        if explicit:
            explicit = _email(explicit)
            if expected and expected != explicit:
                raise ValueError("The expected mailbox does not match the connected mailbox") from None
            expected = explicit
        return expected

    def _begin(self, chat_id, text):
        arguments = text.split()
        if len(arguments) > 2:
            self._send(chat_id, "ใช้คำสั่ง /gmail_reconnect expected-email@example.com")
            return
        expected = self._expected(arguments[1] if len(arguments) == 2 else None)
        if not expected:
            self._send(chat_id, "ตรวจสอบบัญชี Gmail เดิมไม่ได้ กรุณาระบุอีเมลที่ต้องการเชื่อมต่อ: /gmail_reconnect expected-email@example.com")
            return
        client_id = self._secret("gmail_client_id")
        if not client_id or not self._secret("gmail_client_secret"):
            self._send(chat_id, "ตั้งค่า Google OAuth web client ID และ client secret ก่อนเชื่อมต่อ")
            return
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        with _session_lock(self.lock_path):
            _atomic_json(self.session_path, {"state_hash": hashlib.sha256(state.encode()).hexdigest(),
                "verifier": verifier, "owner_id": self.config.telegram_allowed_user_id,
                "chat_id": chat_id, "expires_at": time.time() + 600, "expected_email": expected})
        url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": client_id, "redirect_uri": REDIRECT_URI, "response_type": "code",
            "scope": GMAIL_SCOPE, "access_type": "offline", "prompt": "consent select_account",
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
            "login_hint": expected})
        self._send(chat_id, "เปิด Google ในเบราว์เซอร์โทรศัพท์และเลือก " + expected
            + " หลังอนุญาตแล้ว คัดลอกที่อยู่เต็มจากแถบที่อยู่ของ OAuth Playground ส่งกลับมาในแชตส่วนตัวนี้ภายใน 10 นาที อย่ากดปุ่มแลกโทเคนของ Playground ยกเลิกด้วย /gmail_cancel",
            [[("เชื่อมต่อ Gmail", url)]])

    def _complete(self, chat_id, text):
        if len(text) > 8192 or any(char.isspace() for char in text):
            raise ValueError("Invalid OAuth callback") from None
        url = urlsplit(text)
        if (url.scheme != "https" or url.netloc != "developers.google.com"
                or url.path != "/oauthplayground" or url.fragment):
            raise ValueError("Invalid OAuth callback") from None
        query = parse_qs(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=30)
        if any(len(values) != 1 for values in query.values()) or not query.get("state", [""])[0]:
            raise ValueError("Invalid OAuth callback") from None
        with _session_lock(self.lock_path):
            session = _read_json(self.session_path)
            if (session["owner_id"] != self.config.telegram_allowed_user_id
                    or session["chat_id"] != chat_id
                    or not hmac.compare_digest(session["state_hash"], hashlib.sha256(query["state"][0].encode()).hexdigest())):
                raise ValueError("Invalid OAuth session") from None
            self.session_path.unlink()
        if time.time() >= session["expires_at"] or "error" in query or not query.get("code", [""])[0]:
            raise ValueError("OAuth session expired or denied") from None
        token = self._token(grant_type="authorization_code", code=query["code"][0],
            redirect_uri=REDIRECT_URI, code_verifier=session["verifier"])
        refresh_token = token.get("refresh_token")
        if (not isinstance(refresh_token, str) or not refresh_token
                or GMAIL_SCOPE not in str(token.get("scope", "")).split()):
            raise ValueError("Google did not grant the required offline Gmail access") from None
        expected = _email(session["expected_email"])
        if self._profile(token["access_token"]) != expected:
            raise ValueError("Google mailbox mismatch") from None
        refreshed = self._token(grant_type="refresh_token", refresh_token=refresh_token)
        if ("scope" in refreshed and GMAIL_SCOPE not in str(refreshed["scope"]).split()
                or self._profile(refreshed["access_token"]) != expected):
            raise ValueError("Google credential validation failed") from None
        if os.environ.get("GMAIL_REFRESH_TOKEN"):
            raise ValueError("Conflicting Gmail environment override") from None
        _atomic_json(self.token_path, {"refresh_token": refresh_token, "email_address": expected,
            "scope": GMAIL_SCOPE, "validated_at": time.time()})
        self._send(chat_id, "เชื่อมต่อ " + expected + " แล้ว ยืนยันและบันทึกข้อมูลรับรอง Gmail แล้ว จะยืนยันว่า worker กลับมาทำงานหลังจากตรวจอีเมลสำเร็จครั้งถัดไป")
