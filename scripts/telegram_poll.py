"""Run the Telegram bot locally using long polling (for testing before or alongside Vercel)."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

load_dotenv(ROOT / ".env")

from app.storage import init_storage  # noqa: E402
from app.telegram_bot import handle_telegram_update  # noqa: E402


def main() -> None:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        print("Error: set TELEGRAM_BOT_TOKEN in .env first.")
        sys.exit(1)

    init_storage()
    base = f"https://api.telegram.org/bot{token}"
    # Remove any active webhook while running local polling
    requests.post(f"{base}/deleteWebhook", timeout=15)

    offset = 0
    print("Telegram bot polling started. Send a PDF resume to your bot on Telegram...")
    while True:
        try:
            resp = requests.get(
                f"{base}/getUpdates",
                params={"offset": offset, "timeout": 25},
                timeout=35,
            )
            data = resp.json()
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    handle_telegram_update(upd)
                except Exception as exc:
                    print("Update error:", exc)
        except KeyboardInterrupt:
            print("\nStopped.")
            break
        except Exception as exc:
            print("Polling error:", exc)
            time.sleep(3)


if __name__ == "__main__":
    main()
