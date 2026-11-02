"""Read initial private-chat IDs without placing the bot token in command history."""
import getpass
import json
import urllib.request


if __name__ == "__main__":
    token = getpass.getpass("New Telegram bot token (hidden): ").strip()
    print("Send /start to your own bot in a private chat now. Keep all other pollers stopped.")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/getUpdates",
        data=b"timeout=45&allowed_updates=%5B%22message%22%5D",
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=55) as response:
            updates = json.load(response)
        if not updates.get("ok"):
            raise ValueError("API rejected request")
        pairs = set()
        for update in updates.get("result", []):
            message = update.get("message", {})
            sender, chat = message.get("from", {}), message.get("chat", {})
            if chat.get("type") == "private" and sender.get("id"):
                pairs.add((sender["id"], chat["id"]))
        for user_id, chat_id in sorted(pairs):
            print(f"TELEGRAM_ALLOWED_USER_ID={user_id}  TELEGRAM_ALLOWED_CHAT_ID={chat_id}")
        if not pairs:
            print("No private message found. Send /start and run again.")
    except Exception:
        raise SystemExit("Telegram lookup failed. Check network/token and ensure no worker or webhook is active.")
