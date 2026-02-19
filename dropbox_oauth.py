#!/usr/bin/env python3
"""
Скрипт однократной OAuth-авторизации Dropbox (App-based).
Получает код в браузере, обменивает на access/refresh токены и сохраняет в dropbox_tokens.json.
После этого dp_info.py будет подхватывать токены автоматически (с автообновлением по refresh_token).
"""
import json
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from dropbox.oauth import DropboxOAuth2FlowNoRedirect

# Загружаем .env из корня проекта
PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(PROJECT_ROOT / ".env")

TOKENS_FILE = PROJECT_ROOT / "dropbox_tokens.json"


def main() -> int:
    app_key = os.getenv("DROPBOX_APP_KEY")
    app_secret = os.getenv("DROPBOX_APP_SECRET")

    if not app_key or not app_secret:
        print("Ошибка: задайте DROPBOX_APP_KEY и DROPBOX_APP_SECRET в .env")
        return 1

    flow = DropboxOAuth2FlowNoRedirect(
        app_key,
        app_secret,
        token_access_type="offline",
    )
    auth_url = flow.start()

    print()
    print("=" * 70)
    print("  DROPBOX OAuth — получение токена для dp_info")
    print("=" * 70)
    print()
    print("1. Откройте в браузере:")
    print()
    print(f"   {auth_url}")
    print()
    print("2. Войдите в Dropbox (если нужно) и нажмите «Разрешить».")
    print("3. Скопируйте выданный код авторизации с страницы Dropbox.")
    print()
    code = input("4. Вставьте сюда код и нажмите Enter: ").strip()
    if not code:
        print("Код не введён. Выход.")
        return 1

    try:
        result = flow.finish(code)
    except Exception as e:
        print(f"Ошибка обмена кода на токен: {e}")
        return 1

    tokens = {}
    if TOKENS_FILE.exists():
        try:
            with open(TOKENS_FILE, "r", encoding="utf-8") as f:
                tokens = json.load(f)
        except Exception:
            pass

    tokens["global_token"] = {
        "access_token": result.access_token,
        "refresh_token": result.refresh_token,
        "shared_link": "GLOBAL_ACCESS",
        "created_at": time.time(),
    }

    with open(TOKENS_FILE, "w", encoding="utf-8") as f:
        json.dump(tokens, f, indent=2)

    print()
    print("Токены сохранены в:", TOKENS_FILE)
    print("Можно запускать: py dp_info.py")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
