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

## BookingOS account types

Owner onboarding supports three account types:
- **Business** — service businesses using the existing services, staff, and appointment-booking workflows.
- **Creator** — independent experts and bloggers (photographers, tutors, consultants, private specialists) using the same service-booking flow in a separately branded `/creator-dashboard` workspace.
- **Seller** — legacy account type retained for existing records; the removed product-catalog cabinet is not reintroduced.

The selected `account_type` is stored on the license application and copied to the business during activation. Renewals retain the existing account type. Existing businesses default to `business` for backward compatibility.

The creator workspace reuses the existing customer booking Mini App, Telegram bot, booking links, and service/availability model. The existing business dashboard and customer booking Mini App remain unchanged.
