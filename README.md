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

Owner onboarding supports two account types:
- **Seller** — sellers of goods through marketplaces, flea markets, physical markets, and small shops.
- **Business** — larger businesses using the existing services, staff, and appointment-booking workflows.

The selected `account_type` is stored on the license application and copied to the business during activation. Renewals retain the existing account type. Existing businesses default to `business` for backward compatibility.

The seller-specific storefront, product catalog, inventory, and order-management workspace are a separate implementation phase. The existing customer booking Mini App remains unchanged.
