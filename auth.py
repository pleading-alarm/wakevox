import hmac
import os

from fastapi import Header, HTTPException

APP_API_KEY = os.environ.get("WAKEVOX_API_KEY", "").strip()


async def verify_app_key(x_wakevox_key: str | None = Header(default=None)):
    """Пропускает только запросы с верным заголовком X-WakeVox-Key."""
    if not APP_API_KEY:
        # Без ключа сервер закрыт: иначе любой мог бы тратить деньги владельца.
        print("ERROR: WAKEVOX_API_KEY is not set on the server, request rejected")
        raise HTTPException(status_code=401, detail="Server key is not configured")

    received = (x_wakevox_key or "").strip()
    if not hmac.compare_digest(received.encode("utf-8"), APP_API_KEY.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Unauthorized")
