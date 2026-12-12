"""Register your deployed Vercel URL as the Telegram Bot webhook."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: .venv\\Scripts\\python.exe scripts/set_webhook.py https://your-app.vercel.app")
        sys.exit(1)

    base_url = sys.argv[1].rstrip("/")
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    secret = (os.environ.get("TELEGRAM_WEBHOOK_SECRET") or "").strip()
    if not token:
        print("Error: TELEGRAM_BOT_TOKEN is not set in .env")
        sys.exit(1)

    webhook_url = f"{base_url}/api/telegram/webhook"
    payload = {"url": webhook_url, "allowed_updates": ["message", "edited_message"]}
    if secret:
        payload["secret_token"] = secret

    resp = requests.post(
        f"https://api.telegram.org/bot{token}/setWebhook",
        json=payload,
        timeout=20,
    )
    print(resp.status_code, resp.text)


if __name__ == "__main__":
    main()
