"""Owner-scoped Telegram work group and explicit coworker permissions."""
from sqlalchemy import select

from app.persistence.models import TelegramTeamGroup, TelegramTeamMember


class TelegramTeam:
    def __init__(self, factory, clock, owner_id, default_chat_id):
        self.factory, self.clock = factory, clock
        self.owner_id, self.default_chat_id = owner_id, default_chat_id

    @property
    def active_chat_id(self):
        with self.factory() as session:
            row = session.get(TelegramTeamGroup, self.owner_id)
            return row.chat_id if row else self.default_chat_id

    def is_allowed(self, user_id, chat_id):
        if not isinstance(user_id, int) or isinstance(user_id, bool) or chat_id != self.active_chat_id:
            return False
        if user_id == self.owner_id:
            return True
        # Coworkers may work only in a group, never in the owner's private chat.
        if chat_id >= 0:
            return False
        with self.factory() as session:
            row = session.get(TelegramTeamMember, (self.owner_id, user_id))
            return row is not None and row.is_active

    @staticmethod
    def command_name(message):
        text = (message.get("text") or "").strip()
        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""
        return command if command in {"/whoami", "/setgroup", "/allow", "/revoke", "/team"} else None

    def can_manage(self, message):
        if message.get("from", {}).get("id") != self.owner_id or message.get("sender_chat"):
            return False
        chat = message.get("chat", {})
        if self.command_name(message) == "/setgroup":
            return chat.get("type") in {"group", "supergroup"} and isinstance(chat.get("id"), int) and chat["id"] < 0
        return (chat.get("id") == self.owner_id and chat.get("type", "private") == "private") or chat.get("id") == self.active_chat_id

    def handle_command(self, message):
        command = self.command_name(message)
        if command is None:
            return None
        user_id = message.get("from", {}).get("id")
        chat = message.get("chat", {})
        chat_id = chat.get("id")
        if command == "/whoami":
            return f"Telegram ID ของคุณ: {user_id}\nChat ID นี้: {chat_id}"
        if user_id != self.owner_id or message.get("sender_chat"):
            return "เฉพาะเจ้าของระบบเท่านั้นที่จัดการทีมได้"
        private = chat_id == self.owner_id and chat.get("type", "private") == "private"
        if command == "/setgroup":
            if chat.get("type") not in {"group", "supergroup"} or not isinstance(chat_id, int) or chat_id >= 0:
                return "ส่ง /setgroup ในกลุ่มที่ต้องการใช้ทำงาน"
            with self.factory.begin() as session:
                session.merge(TelegramTeamGroup(owner_id=self.owner_id, chat_id=chat_id, updated_at=self.clock.now()))
            return f"ตั้งกลุ่มทำงานเป็น {chat_id} แล้ว"
        if not private and chat_id != self.active_chat_id:
            return "จัดการทีมในแชตส่วนตัวกับบอทหรือในกลุ่มทำงานปัจจุบัน"
        if command == "/team":
            with self.factory() as session:
                rows = session.scalars(select(TelegramTeamMember).where(TelegramTeamMember.owner_id == self.owner_id)).all()
                members = {row.user_id for row in rows if row.is_active}
            members.discard(self.owner_id)
            return f"เจ้าของระบบ: {self.owner_id}\nกลุ่มทำงาน: {self.active_chat_id}\nผู้ร่วมงาน: " + (", ".join(map(str, sorted(members))) or "ยังไม่มี")
        target = message.get("reply_to_message", {}).get("from", {})
        target_id = target.get("id")
        if (not isinstance(target_id, int) or isinstance(target_id, bool) or target_id <= 0
                or target.get("is_bot") or target_id == self.owner_id
                or message.get("reply_to_message", {}).get("sender_chat")):
            return "กด Reply ที่ข้อความของผู้ร่วมงาน แล้วส่ง /allow หรือ /revoke"
        with self.factory.begin() as session:
            session.merge(TelegramTeamMember(owner_id=self.owner_id, user_id=target_id,
                is_active=command == "/allow", updated_at=self.clock.now()))
        return f"{'อนุญาต' if command == '/allow' else 'ยกเลิกสิทธิ์'}ผู้ร่วมงาน {target_id} แล้ว"
