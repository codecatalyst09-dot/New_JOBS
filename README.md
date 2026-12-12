# Reach — Resume & Telegram Job Bot

Clean web app & Telegram bot using **SQLite** and the ingested [`Panniantong/Agent-Reach`](https://github.com/Panniantong/Agent-Reach) repository (`vendor/Agent-Reach`).

## Features
- **Web App (`/`) & Telegram Bot**: Upload a resume in `.pdf` format only; extracts skills, parses work date ranges (merging overlapping periods), and totals years of experience.
- **Active Jobs Only (Past 1 Week — 6 Platforms)**: Searches **LinkedIn**, **Indeed**, **Workday**, **Glassdoor**, **X (Twitter)**, and **Reddit** for active job openings posted within the past **7 days** (up to 500 results), ranked by skill & experience match.
- **SQLite Storage**: Stores scrape jobs, saved Telegram resumes, and sent-job history in SQLite (`data/jobs.db` locally).
- **Telegram Delivery**: Replies with your extracted profile summary, **Top 10 matching active jobs**, and a **full CSV attachment**, plus **10:00 AM & 10:00 PM IST** scheduled digests.

## 1. Run Locally (Web + Telegram Polling)

```powershell
copy .env.example .env
# Fill TELEGRAM_BOT_TOKEN and ALLOWED_TELEGRAM_USER_IDS in .env

# Start web server:
.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# In another terminal, start Telegram polling locally:
.venv\Scripts\python.exe scripts\telegram_poll.py
```

## 2. Deploy to Vercel (SQLite Note)

> **Important Vercel SQLite caveat:** Vercel serverless functions have a read-only deployment filesystem and an ephemeral `/tmp` directory (`/tmp/lead_agent_jobs.db`). Because `/tmp` does not persist across cold starts or separate serverless instances, saved resumes for **10 AM & 10 PM IST** cron alerts are **not durable** on Vercel with local SQLite alone. For permanent SQLite persistence across 10 AM / 10 PM IST alerts, run on a persistent server/VPS (`data/jobs.db`), or use a persistent volume (e.g., Railway/Render/Hetzner).

To deploy on Vercel anyway:
1. Push this repo to GitHub and import into **Vercel**, or run `vercel --prod`.
2. Add Environment Variables in Vercel: `TELEGRAM_BOT_TOKEN`, `ALLOWED_TELEGRAM_USER_IDS`, `TELEGRAM_WEBHOOK_SECRET`, `CRON_SECRET`.
3. Register your Vercel webhook URL:
   ```powershell
   .venv\Scripts\python.exe scripts\set_webhook.py https://your-app.vercel.app
   ```
