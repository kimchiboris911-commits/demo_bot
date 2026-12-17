import os
import json
import hmac
import html
import hashlib
import logging
from datetime import date, datetime, time, timedelta, timezone
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("booking-bot")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BUSINESS_ID = os.getenv("BUSINESS_ID", "demo").strip()
BOOKING_API_URL = os.getenv("BOOKING_API_URL", "").strip().rstrip("/")
BOOKING_API_KEY = os.getenv("BOOKING_API_KEY", "").strip()
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "https://telegram-business-assistant.onrender.com").rstrip("/")
WEBAPP_URL = PUBLIC_URL + "/app"
HTTP: httpx.AsyncClient | None = None
STATIC_DIR = Path(__file__).parent / "static"


class ApiError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def get_timezone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "Europe/Berlin")
    except ZoneInfoNotFoundError:
        logger.warning("Unknown business timezone %r; falling back to Europe/Berlin", name)
        return ZoneInfo("Europe/Berlin")


async def telegram_call(method: str, payload: dict) -> dict:
    if not BOT_TOKEN:
        raise ApiError("Telegram bot token is not configured", 503)
    if HTTP is None:
        raise ApiError("HTTP client is not ready", 503)
    response = await HTTP.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
        json=payload,
    )
    try:
        result = response.json()
    except ValueError:
        raise ApiError("Telegram returned an invalid response", 502)
    if response.is_error or not result.get("ok"):
        logger.error("Telegram API %s failed: HTTP %s", method, response.status_code)
        raise ApiError(f"Telegram API error: {method}", 502)
    return result.get("result", {})


async def booking_api(payload: dict):
    if not BOOKING_API_URL or not BOOKING_API_KEY:
        raise ApiError("Booking API configuration is missing", 503)
    if HTTP is None:
        raise ApiError("HTTP client is not ready", 503)
    response = await HTTP.post(
        BOOKING_API_URL,
        json=payload,
        headers={
            "x-booking-api-key": BOOKING_API_KEY,
            "content-type": "application/json",
        },
    )
    try:
        result = response.json()
    except ValueError:
        raise ApiError("Booking API returned an invalid response", 502)
    if response.status_code == 409:
        raise ApiError(str(result.get("error", "booking_conflict")), 409)
    if response.is_error or not result.get("ok"):
        logger.error("Booking API action %s failed with HTTP %s", payload.get("action"), response.status_code)
        raise ApiError(str(result.get("error", "booking_api_error")), 502)
    return result.get("data")


def validate_init_data(raw: str) -> dict:
    if not raw or not BOT_TOKEN:
        raise HTTPException(status_code=401, detail="Откройте запись через Telegram-бота.")
    values = dict(parse_qsl(raw, keep_blank_values=True))
    received_hash = values.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Не удалось проверить запуск Telegram.")
    check_string = "\n".join(f"{key}={values[key]}" for key in sorted(values))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(status_code=401, detail="Проверка Telegram не пройдена.")
    try:
        auth_date = int(values.get("auth_date", "0"))
        user = json.loads(values.get("user", "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Некорректные данные Telegram.")
    if auth_date <= 0 or datetime.now(timezone.utc).timestamp() - auth_date > 3600:
        raise HTTPException(status_code=401, detail="Сессия устарела. Закройте окно и откройте запись заново.")
    if not isinstance(user, dict) or not user.get("id"):
        raise HTTPException(status_code=401, detail="Не удалось определить пользователя Telegram.")
    return user


async def get_business_and_services():
    business = await booking_api({"action": "get_business", "business_id": BUSINESS_ID})
    if not business:
        raise ApiError("Business configuration was not found", 503)
    services = await booking_api({"action": "services", "business_id": BUSINESS_ID})
    return business, services or []


def telegram_markup() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "📅 Записаться онлайн", "style": "primary", "web_app": {"url": WEBAPP_URL}}],
            [
                {"text": "✂️ Услуги", "callback_data": "services"},
                {"text": "ℹ️ О студии", "callback_data": "about"},
            ],
        ]
    }


async def send_start_message(chat_id: int, first_name: str | None = None):
    try:
        business, _ = await get_business_and_services()
        name = business.get("name") or os.getenv("BUSINESS_NAME", "Наша студия")
        welcome = business.get("welcome_text") or "Выберите услугу, дату и удобное время — мы бережно сохраним вашу запись."
    except Exception:
        name = os.getenv("BUSINESS_NAME", "Наша студия")
        welcome = "Выберите услугу, дату и удобное время — мы бережно сохраним вашу запись."
    greeting = f"Здравствуйте, {html.escape(first_name)}! 👋\n\n" if first_name else "Здравствуйте! 👋\n\n"
    text = (
        f"<b>{html.escape(name)}</b>\n"
        f"{greeting}"
        f"{html.escape(welcome)}\n\n"
        "Нажмите кнопку ниже, чтобы открыть красивую форму записи."
    )
    await telegram_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "reply_markup": telegram_markup(),
        },
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    global HTTP
    HTTP = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=8.0))
    if BOT_TOKEN:
        webhook_payload = {
            "url": PUBLIC_URL + "/telegram/webhook",
            "allowed_updates": ["message", "callback_query"],
            "drop_pending_updates": False,
        }
        if WEBHOOK_SECRET:
            webhook_payload["secret_token"] = WEBHOOK_SECRET
        try:
            await telegram_call("setWebhook", webhook_payload)
            await telegram_call(
                "setChatMenuButton",
                {
                    "menu_button": {
                        "type": "web_app",
                        "text": "Записаться",
                        "web_app": {"url": WEBAPP_URL},
                    }
                },
            )
            logger.info("Telegram webhook registered; Mini App URL is configured")
        except Exception as exc:
            logger.exception("Telegram setup failed: %s", exc)
    else:
        logger.error("BOT_TOKEN is missing; Telegram integration is disabled")
    yield
    await HTTP.aclose()
    HTTP = None


app = FastAPI(title="Booking Telegram Bot", version="1.0.0", lifespan=lifespan)


@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    return JSONResponse({
        "service": "booking-telegram-bot",
        "status": "ok",
        "mini_app": "/app",
        "health": "/healthz",
    })


@app.api_route("/healthz", methods=["GET", "HEAD"])
async def health():
    return {
        "status": "ok",
        "telegram_configured": bool(BOT_TOKEN),
        "booking_api_configured": bool(BOOKING_API_URL and BOOKING_API_KEY),
    }


@app.get("/app")
async def mini_app():
    file_path = STATIC_DIR / "index.html"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Mini App not found")
    return FileResponse(file_path, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    if WEBHOOK_SECRET:
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(supplied, WEBHOOK_SECRET):
            raise HTTPException(status_code=403, detail="Forbidden")
    try:
        update = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    message = update.get("message") or {}
    if message:
        chat_id = (message.get("chat") or {}).get("id")
        text = (message.get("text") or "").strip()
        first_name = (message.get("from") or {}).get("first_name")
        if chat_id and (text.startswith("/start") or text.startswith("/help")):
            await send_start_message(chat_id, first_name)
        elif chat_id and text:
            await send_start_message(chat_id, first_name)
        return {"ok": True}

    callback = update.get("callback_query") or {}
    if callback:
        data = callback.get("data", "")
        chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id")
        callback_id = callback.get("id")
        if callback_id:
            try:
                await telegram_call("answerCallbackQuery", {"callback_query_id": callback_id})
            except Exception:
                logger.warning("Could not acknowledge callback query")
        if chat_id and data == "services":
            try:
                _, services = await get_business_and_services()
                lines = ["<b>Наши услуги</b>\n"]
                for service in services:
                    duration = service.get("duration_minutes")
                    suffix = f" · {int(duration)} мин." if duration else ""
                    lines.append(f"• {html.escape(str(service.get('name', 'Услуга')))}{suffix}")
                lines.append("\nНажмите «Записаться онлайн», чтобы выбрать удобное время.")
                await telegram_call(
                    "sendMessage",
                    {"chat_id": chat_id, "text": "\n".join(lines), "parse_mode": "HTML", "reply_markup": telegram_markup()},
                )
            except Exception:
                await telegram_call("sendMessage", {"chat_id": chat_id, "text": "Сейчас не удалось загрузить список услуг. Попробуйте ещё раз."})
        elif chat_id and data == "about":
            try:
                business = await booking_api({"action": "get_business", "business_id": BUSINESS_ID})
                text = (
                    f"<b>{html.escape(str(business.get('name') or 'Наша студия'))}</b>\n\n"
                    f"{html.escape(str(business.get('welcome_text') or 'Будем рады видеть вас!'))}"
                )
            except Exception:
                text = "Будем рады видеть вас! Нажмите «Записаться онлайн», чтобы выбрать время."
            await telegram_call(
                "sendMessage",
                {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "reply_markup": telegram_markup()},
            )
        return {"ok": True}

    return {"ok": True}


def require_webapp_user(request: Request) -> dict:
    raw = request.headers.get("X-Telegram-Init-Data", "")
    return validate_init_data(raw)


@app.get("/api/meta")
async def api_meta(request: Request):
    require_webapp_user(request)
    business, services = await get_business_and_services()
    return {
        "business": {
            "name": business.get("name") or "Наша студия",
            "welcome_text": business.get("welcome_text") or "",
            "timezone": business.get("timezone") or "Europe/Berlin",
            "open_days": business.get("open_days") or [0, 1, 2, 3, 4, 5, 6],
            "time_slots": business.get("time_slots") or [],
            "days_ahead": int(business.get("days_ahead") or 14),
            "today": datetime.now(get_timezone(business.get("timezone"))).date().isoformat(),
        },
        "services": services,
    }


@app.get("/api/availability")
async def api_availability(request: Request, booking_date: str):
    require_webapp_user(request)
    try:
        selected_date = date.fromisoformat(booking_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Некорректная дата.")
    business = await booking_api({"action": "get_business", "business_id": BUSINESS_ID})
    if not business:
        raise HTTPException(status_code=404, detail="Бизнес не найден.")
    tz = get_timezone(business.get("timezone"))
    today = datetime.now(tz).date()
    max_date = today + timedelta(days=int(business.get("days_ahead") or 14))
    if selected_date < today or selected_date > max_date:
        raise HTTPException(status_code=400, detail="Эта дата недоступна.")
    open_days = business.get("open_days") or [0, 1, 2, 3, 4, 5, 6]
    if (selected_date.weekday() + 1) % 7 not in open_days:
        return {"times": [], "booked": [], "closed": True}
    booked = await booking_api({
        "action": "booked_times",
        "business_id": BUSINESS_ID,
        "booking_date": selected_date.isoformat(),
    })
    return {
        "times": business.get("time_slots") or [],
        "booked": booked or [],
        "closed": False,
    }


@app.post("/api/book")
async def api_book(request: Request):
    user = require_webapp_user(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Некорректные данные формы.")

    customer_name = str(body.get("customer_name", "")).strip()
    customer_phone = str(body.get("customer_phone", "")).strip()
    service_id = body.get("service_id")
    booking_date = str(body.get("booking_date", ""))
    booking_time = str(body.get("booking_time", ""))

    if not customer_name or len(customer_name) > 120:
        raise HTTPException(status_code=400, detail="Введите имя (до 120 символов).")
    if len(customer_phone) < 6 or len(customer_phone) > 40:
        raise HTTPException(status_code=400, detail="Введите корректный номер телефона.")
    try:
        selected_date = date.fromisoformat(booking_date)
        selected_time = time.fromisoformat(booking_time)
        service_id = int(service_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Проверьте выбранные дату и время.")

    business, services = await get_business_and_services()
    service = next((item for item in services if int(item["id"]) == service_id), None)
    if not service:
        raise HTTPException(status_code=400, detail="Выбранная услуга больше недоступна.")

    tz = get_timezone(business.get("timezone"))
    now = datetime.now(tz)
    today = now.date()
    if selected_date < today or selected_date > today + timedelta(days=int(business.get("days_ahead") or 14)):
        raise HTTPException(status_code=400, detail="Выбранная дата недоступна.")
    open_days = business.get("open_days") or [0, 1, 2, 3, 4, 5, 6]
    if (selected_date.weekday() + 1) % 7 not in open_days:
        raise HTTPException(status_code=400, detail="В этот день студия не работает.")
    slots = [str(value)[:5] for value in (business.get("time_slots") or [])]
    if selected_time.strftime("%H:%M") not in slots:
        raise HTTPException(status_code=400, detail="Это время недоступно.")
    if selected_date == today and selected_time <= now.time().replace(tzinfo=None):
        raise HTTPException(status_code=400, detail="Это время уже прошло.")

    chat_id = int(user["id"])
    username = user.get("username")
    await booking_api({
        "action": "save_session",
        "business_id": BUSINESS_ID,
        "chat_id": chat_id,
        "service_id": service_id,
        "service_name": str(service.get("name", "")),
    })
    created = await booking_api({
        "action": "create_booking",
        "business_id": BUSINESS_ID,
        "chat_id": chat_id,
        "customer_name": customer_name,
        "customer_phone": customer_phone,
        "username": username,
        "booking_date": selected_date.isoformat(),
        "booking_time": selected_time.strftime("%H:%M"),
    })

    booking_id = created.get("booking_id") if isinstance(created, dict) else None
    service_name = str(service.get("name", "Услуга"))
    business_name = str(business.get("name") or "Студия")
    date_label = selected_date.strftime("%d.%m.%Y")
    time_label = selected_time.strftime("%H:%M")
    owner_chat_id = business.get("owner_chat_id")
    owner_text = (
        "🆕 <b>Новая запись</b>\n\n"
        f"Номер: <b>#{html.escape(str(booking_id or '—'))}</b>\n"
        f"Клиент: <b>{html.escape(customer_name)}</b>\n"
        f"Телефон: {html.escape(customer_phone)}\n"
        f"Услуга: {html.escape(service_name)}\n"
        f"Дата: {date_label}\n"
        f"Время: {time_label}\n"
        f"Telegram: {('@' + html.escape(username)) if username else 'без username'}"
    )
    if owner_chat_id:
        try:
            await telegram_call(
                "sendMessage",
                {"chat_id": int(owner_chat_id), "text": owner_text, "parse_mode": "HTML"},
            )
        except Exception:
            logger.exception("Booking saved but owner notification failed; booking_id=%s", booking_id)

    try:
        await telegram_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": (
                    "✅ <b>Вы записаны!</b>\n\n"
                    f"Студия: {html.escape(business_name)}\n"
                    f"Услуга: {html.escape(service_name)}\n"
                    f"Дата: {date_label}\n"
                    f"Время: {time_label}\n"
                    f"Номер заявки: <b>#{html.escape(str(booking_id or '—'))}</b>"
                ),
                "parse_mode": "HTML",
            },
        )
    except Exception:
        logger.warning("Booking saved; could not send confirmation to customer")

    logger.info("Booking created: id=%s business=%s date=%s time=%s", booking_id, BUSINESS_ID, booking_date, booking_time)
    return {
        "ok": True,
        "booking_id": booking_id,
        "business_name": business_name,
        "service_name": service_name,
        "booking_date": date_label,
        "booking_time": time_label,
    }


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})
