# Booking Telegram Bot

Telegram booking bot with a styled Telegram Mini App.

## Features
- Telegram webhook (no long polling)
- Mini App with a responsive service/date/time/phone booking flow
- Telegram Web App initData verification on the backend
- Booking API proxy to Supabase Edge Function
- Owner and customer Telegram notifications
- Health endpoint at `/healthz`

## Render
Build command:
```bash
pip install -r requirements.txt
```

Start command:
```bash
uvicorn app:app --host 0.0.0.0 --port $PORT --workers 1
```

Required environment variables:
- `BOT_TOKEN`
- `BUSINESS_ID`
- `BOOKING_API_URL`
- `BOOKING_API_KEY`
- `TELEGRAM_WEBHOOK_SECRET`

Optional:
- `BUSINESS_NAME`
- `LOG_LEVEL`
- `RENDER_EXTERNAL_URL` (provided by Render for web services)

Secrets must only be stored in Render environment variables, never committed to Git.
