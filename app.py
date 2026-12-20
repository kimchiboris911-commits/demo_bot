import os
import json
import hmac
import html
import hashlib
import logging
import re
import secrets
import asyncio
from time import monotonic
from datetime import date, datetime, time, timedelta, timezone
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.trustedhost import TrustedHostMiddleware

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("booking-platform")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BUSINESS_ID = os.getenv("BUSINESS_ID", "demo").strip()
BOOKING_API_URL = os.getenv("BOOKING_API_URL", "").strip().rstrip("/")
BOOKING_API_KEY = os.getenv("BOOKING_API_KEY", "").strip()
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "https://telegram-business-assistant.onrender.com").rstrip("/")
DEMO_URL = os.getenv("BOOKINGOS_DEMO_URL", "https://bookingos-demo.onrender.com/demo").strip()
WEBAPP_URL = PUBLIC_URL + "/app"
OWNER_APP_URL = PUBLIC_URL + "/owner"
ACTIVATION_GUIDE_URL = PUBLIC_URL + "/activation-guide"
MANAGER_TELEGRAM_ID = os.getenv("BOOKINGOS_MANAGER_TELEGRAM_ID", "").strip()
try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:
    Image = ImageDraw = ImageFont = None

OWNER_PLANS = {
    "month_1": {"title": "1 месяц", "amount": 1999},
    "month_3": {"title": "3 месяца", "amount": 2690},
    "year_1": {"title": "1 год", "amount": 5000},
}
OWNER_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
RATE_LIMIT_BUCKETS: dict[str, list[float]] = {}
BOT_USERNAME = os.getenv("BOT_USERNAME", "Zapissss9_bot").strip().lstrip("@")
HTTP: httpx.AsyncClient | None = None
STATIC_DIR = Path(__file__).parent / "static"




def get_client_ip(request: Request) -> str:
    """Use the peer address resolved by Uvicorn's trusted proxy handling."""
    return request.client.host if request.client else "unknown"


def enforce_rate_limit(scope: str, key: str, limit: int, window_seconds: int, detail: str) -> None:
    now = monotonic()
    bucket_key = f"{scope}:{key}"
    attempts = [stamp for stamp in RATE_LIMIT_BUCKETS.get(bucket_key, []) if now - stamp < window_seconds]
    if len(attempts) >= limit:
        retry_after = max(1, int(window_seconds - (now - attempts[0])))
        RATE_LIMIT_BUCKETS[bucket_key] = attempts
        raise HTTPException(
            status_code=429,
            detail=detail,
            headers={"Retry-After": str(retry_after)},
        )
    attempts.append(now)
    RATE_LIMIT_BUCKETS[bucket_key] = attempts

    # Keep the in-process limiter bounded if a large number of IPs rotate through.
    if len(RATE_LIMIT_BUCKETS) > 5000:
        for existing_key, stamps in list(RATE_LIMIT_BUCKETS.items()):
            fresh = [stamp for stamp in stamps if now - stamp < 600]
            if fresh:
                RATE_LIMIT_BUCKETS[existing_key] = fresh
            else:
                RATE_LIMIT_BUCKETS.pop(existing_key, None)
        if len(RATE_LIMIT_BUCKETS) > 5000:
            overflow = len(RATE_LIMIT_BUCKETS) - 4000
            oldest_keys = sorted(
                RATE_LIMIT_BUCKETS,
                key=lambda existing_key: RATE_LIMIT_BUCKETS[existing_key][0] if RATE_LIMIT_BUCKETS[existing_key] else 0,
            )
            for existing_key in oldest_keys[:overflow]:
                RATE_LIMIT_BUCKETS.pop(existing_key, None)


async def read_json_payload(request: Request, max_bytes: int, error_detail: str) -> dict:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type and content_type != "application/json":
        raise HTTPException(status_code=415, detail="Ожидается JSON-запрос.")
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(status_code=413, detail="Слишком большой запрос.")
        except ValueError:
            raise HTTPException(status_code=400, detail=error_detail)
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > max_bytes:
            raise HTTPException(status_code=413, detail="Слишком большой запрос.")
    try:
        payload = json.loads(bytes(chunks))
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail=error_detail)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail=error_detail)
    return payload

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
        logger.error("Telegram API %s failed with HTTP %s", method, response.status_code)
        raise ApiError(f"Telegram API error: {method}", 502)
    return result.get("result", {})


async def telegram_call_with_token(token: str, method: str, payload: dict) -> dict:
    token = str(token or "").strip()
    if not token or len(token) > 256:
        raise ApiError("Telegram bot token is unavailable", 503)
    if HTTP is None:
        raise ApiError("HTTP client is not ready", 503)
    response = await HTTP.post(
        f"https://api.telegram.org/bot{token}/{method}",
        json=payload,
    )
    try:
        result = response.json()
    except ValueError:
        raise ApiError(f"Telegram returned an invalid response: {method}", 502)
    if response.is_error or not result.get("ok"):
        logger.warning("Managed Telegram bot API %s failed: %s", method, result.get("description", "unknown error"))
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


def validate_init_data(raw: str, bot_token: str | None = None) -> dict:
    bot_token = str(bot_token or BOT_TOKEN).strip()
    if not raw or not bot_token or len(raw) > 8192:
        raise HTTPException(status_code=401, detail="Откройте запись через Telegram-бота.")
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=16)
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Некорректные данные Telegram.")
    keys = [key for key, _ in pairs]
    if not pairs or len(keys) != len(set(keys)):
        raise HTTPException(status_code=401, detail="Некорректные данные Telegram.")

    values = dict(pairs)
    received_hash = values.pop("hash", None)
    if not received_hash or not re.fullmatch(r"[0-9a-f]{64}", received_hash, flags=re.IGNORECASE):
        raise HTTPException(status_code=401, detail="Не удалось проверить запуск Telegram.")
    check_string = "\n".join(f"{key}={values[key]}" for key in sorted(values))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash.lower()):
        raise HTTPException(status_code=401, detail="Проверка Telegram не пройдена.")
    try:
        auth_date = int(values.get("auth_date", "0"))
        user = json.loads(values.get("user", "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Некорректные данные Telegram.")
    now_ts = datetime.now(timezone.utc).timestamp()
    age_seconds = now_ts - auth_date
    if auth_date <= 0 or age_seconds > 3600 or age_seconds < -60:
        raise HTTPException(status_code=401, detail="Сессия устарела. Закройте окно и откройте запись заново.")
    if not isinstance(user, dict) or isinstance(user.get("id"), bool) or not isinstance(user.get("id"), int) or user["id"] <= 0:
        raise HTTPException(status_code=401, detail="Не удалось определить пользователя Telegram.")
    return user

async def get_business_by_id(business_id: str):
    return await booking_api({"action": "get_business", "business_id": business_id})


async def get_business_by_slug(public_slug: str):
    return await booking_api({"action": "get_business_by_slug", "public_slug": public_slug})


async def get_business_and_services(business_id: str):
    business = await get_business_by_id(business_id)
    if not business:
        raise ApiError("Business configuration was not found", 404)
    services = await booking_api({"action": "services", "business_id": business_id})
    return business, services or []


async def get_business_for_chat(chat_id: int):
    context = await booking_api({"action": "get_chat_context", "chat_id": int(chat_id)})
    business_id = context.get("business_id") if isinstance(context, dict) else None
    if business_id:
        business = await get_business_by_id(str(business_id))
        if business:
            return business
    return await get_business_by_id(BUSINESS_ID)


def telegram_markup(public_slug: str | None = None) -> dict:
    app_url = WEBAPP_URL
    if public_slug:
        app_url += "?business=" + quote(public_slug, safe="")
    return {
        "inline_keyboard": [
            [{"text": "📅 Записаться онлайн", "style": "primary", "web_app": {"url": app_url}}],
            [
                {"text": "✂️ Услуги", "callback_data": "services:" + str(public_slug or "")},
                {"text": "ℹ️ О бизнесе", "callback_data": "about:" + str(public_slug or "")},
            ],
        ]
    }


async def send_plain_message(chat_id: int, text: str):
    await telegram_call("sendMessage", {"chat_id": int(chat_id), "text": text})


async def connect_telegram(chat_id: int, telegram_user_id: int, username: str | None, code: str):
    if not code or len(code) > 40:
        await send_plain_message(chat_id, "Код подключения выглядит некорректно. Создайте новый код в личном кабинете.")
        return
    try:
        result = await booking_api({
            "action": "connect_telegram",
            "code": code,
            "telegram_user_id": int(telegram_user_id),
            "telegram_username": username,
        })
        row = result[0] if isinstance(result, list) and result else result
        if not isinstance(row, dict) or not row.get("business_id"):
            raise ApiError("Invalid link response")
        business_id = str(row["business_id"])
        await booking_api({
            "action": "set_chat_context",
            "business_id": business_id,
            "chat_id": int(chat_id),
        })
        business_name = html.escape(str(row.get("business_name") or "вашей компании"))
        await telegram_call("sendMessage", {
            "chat_id": int(chat_id),
            "text": (
                "✅ <b>Telegram успешно подключён!</b>\n\n"
                f"Аккаунт связан с бизнесом <b>{business_name}</b>. "
                "Теперь уведомления о новых заявках будут приходить сюда."
            ),
            "parse_mode": "HTML",
            "reply_markup": telegram_markup(),
        })
    except Exception:
        logger.warning("Telegram account linking failed")
        await send_plain_message(chat_id, "Не удалось подключить Telegram. Проверьте срок действия кода или создайте новый в личном кабинете.")



def render_activation_guide_image():
    if not Image or not ImageDraw or not ImageFont:
        return None
    image_path = STATIC_DIR / "activation-guide.png"
    try:
        if image_path.exists():
            return image_path
        image = Image.new("RGB", (1080, 1350), "#E9F0F6")
        draw = ImageDraw.Draw(image)
        regular_candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
        ]
        bold_candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        ]
        regular_path = next((p for p in regular_candidates if Path(p).exists()), None)
        bold_path = next((p for p in bold_candidates if Path(p).exists()), regular_path)
        if not regular_path:
            return None
        font = lambda size: ImageFont.truetype(regular_path, size=size)
        bold = lambda size: ImageFont.truetype(bold_path, size=size)
        draw.rounded_rectangle((55, 45, 1025, 1305), radius=42, fill="#FFFFFF", outline="#DDE7F0", width=4)
        draw.rounded_rectangle((95, 85, 185, 175), radius=28, fill="#3185CE")
        draw.text((124, 101), "B", font=bold(55), fill="#FFFFFF")
        draw.text((215, 91), "BookingOS", font=bold(40), fill="#202D42")
        draw.text((215, 142), "ЛИЧНЫЙ КАБИНЕТ ВЛАДЕЛЬЦА", font=font(19), fill="#7B8DA2")
        draw.text((100, 235), "Как активировать кабинет", font=bold(47), fill="#202D42")
        draw.text((100, 310), "Скопируйте 12-значный код из сообщения бота", font=font(25), fill="#718096")
        draw.rounded_rectangle((90, 405, 990, 1050), radius=36, fill="#F8FBFE", outline="#E0E9F2", width=4)
        draw.text((145, 470), "ДОСТУП К BOOKINGOS", font=bold(18), fill="#7890A8")
        draw.text((145, 535), "Одноразовый код", font=bold(36), fill="#202D42")
        draw.text((145, 620), "ВСТАВЬТЕ СЮДА КОД ИЗ TELEGRAM", font=bold(20), fill="#6F8094")
        draw.rounded_rectangle((130, 685, 950, 815), radius=20, fill="#FFFFFF", outline="#3185CE", width=6)
        draw.text((205, 724), "A B C D E F G H J K L M", font=bold(31), fill="#9AABC0")
        # Pointer to the code field.
        draw.line((540, 940, 540, 840), fill="#E08A32", width=12)
        draw.polygon([(510, 855), (570, 855), (540, 825)], fill="#E08A32")
        draw.text((230, 950), "← ВВЕДИТЕ КОД В ЭТО ПОЛЕ", font=bold(24), fill="#CE7727")
        draw.rounded_rectangle((130, 1110, 950, 1210), radius=22, fill="#3185CE")
        button_text = "Создать и открыть кабинет"
        box = draw.textbbox((0, 0), button_text, font=bold(30))
        text_width = box[2] - box[0]
        draw.text(((1080 - text_width) / 2, 1141), button_text, font=bold(30), fill="#FFFFFF")
        image.save(image_path, format="PNG", optimize=True)
        return image_path
    except Exception:
        logger.exception("Could not render activation guide image")
        return None


async def issue_owner_code(chat_id: int, telegram_user_id: int, username: str | None,
                          business_name: str, payment_order_id: str, plan_code: str):
    clean_name = " ".join(str(business_name).split()).strip()
    if len(clean_name) < 2 or len(clean_name) > 120:
        await send_plain_message(chat_id, "Название компании должно содержать от 2 до 120 символов.")
        return
    code = "".join(secrets.choice(OWNER_CODE_ALPHABET) for _ in range(12))
    code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
    await booking_api({
        "action": "create_owner_code",
        "telegram_user_id": int(telegram_user_id),
        "business_name": clean_name,
        "code_hash": code_hash,
        "payment_order_id": payment_order_id,
        "plan_code": plan_code,
    })
    try:
        guide_image = await asyncio.to_thread(render_activation_guide_image)
        if guide_image:
            await telegram_call("sendPhoto", {
                "chat_id": int(chat_id),
                "photo": PUBLIC_URL + "/static/activation-guide.png",
                "caption": "Куда вставить код на сайте BookingOS: скопируйте код из следующего сообщения и введите его в выделенное поле.",
            })
    except Exception:
        logger.warning("Could not send activation guide image")
    await telegram_call("sendMessage", {
        "chat_id": int(chat_id),
        "text": (
            "✅ <b>Заявка одобрена!</b>\n\n"
            f"Компания: <b>{html.escape(clean_name)}</b>\n"
            f"Тариф: <b>{html.escape(OWNER_PLANS.get(plan_code, {}).get('title', plan_code))}</b>\n\n"
            f"Ваш одноразовый код активации:\n<code>{code}</code>\n\n"
            "Откройте сайт BookingOS, вставьте код в поле «Одноразовый код» и нажмите "
            "«Создать и открыть кабинет».\n\n"
            f"Код действует 10 минут и используется один раз.\n"
            f"📘 <a href=\"{ACTIVATION_GUIDE_URL}\">Посмотреть, куда вводить код</a>\n"
            "Ваш доступ одобрен. Срок тарифа начнётся после активации кода на сайте."
        ),
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": [[{"text": "🌐 Открыть сайт BookingOS", "url": PUBLIC_URL}], [{"text": "📘 Инструкция", "url": ACTIVATION_GUIDE_URL}]]},
    })



async def send_owner_welcome(chat_id: int, first_name: str | None = None):
    greeting = f"Здравствуйте, {html.escape(first_name)}! 👋" if first_name else "Здравствуйте! 👋"
    await telegram_call("sendMessage", {
        "chat_id": int(chat_id),
        "text": (
            f"{greeting}\n\n<b>Добро пожаловать в BookingOS!</b>\n"
            "Это платформа для приёма клиентских записей, заявок и заказов. "
            "Она подходит продавцам товаров и большим компаниям.\n\n"
            "Если вы пришли записаться, откройте ссылку от своего бизнеса. "
            "Чтобы подключить BookingOS для своей компании, нажмите /cabinet."
        ),
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": [[{"text": "🏢 Создать кабинет BookingOS", "callback_data": "cabinet:start"}]]},
    })


async def send_owner_intro(chat_id: int, telegram_user_id: int, username: str | None):
    pending_order = await booking_api({"action": "get_pending_payment_order", "telegram_user_id": int(telegram_user_id)})
    if isinstance(pending_order, dict) and pending_order.get("status") == "pending":
        plan_title = OWNER_PLANS.get(str(pending_order.get("plan_code") or ""), {}).get("title", "выбранный тариф")
        await telegram_call("sendMessage", {
            "chat_id": int(chat_id),
            "text": (
                "✅ <b>Ваша заявка на подключение BookingOS уже принята.</b>\n\n"
                f"Тариф: <b>{html.escape(plan_title)}</b>\n"
                f"Компания: <b>{html.escape(str(pending_order.get('business_name') or 'не указана'))}</b>\n\n"
                "Менеджер рассмотрит заявку и свяжется с вами в течение 24 часов. "
                "Повторно отправлять заявку или чек не нужно."
            ),
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": [[{"text": "🎬 Посмотреть демо", "url": DEMO_URL}]]},
        })
        return
    status = await booking_api({"action": "check_business_for_telegram", "telegram_user_id": int(telegram_user_id)})
    if isinstance(status, dict) and status.get("exists"):
        business=status.get("business") or {}
        expires=business.get("license_expires_at")
        expiry_text=""
        if expires:
            try: expiry_text=datetime.fromisoformat(str(expires).replace("Z","+00:00")).astimezone(timezone.utc).strftime("%d.%m.%Y")
            except Exception: expiry_text=str(expires)
        state_text=("Тариф действует до <b>"+html.escape(expiry_text)+"</b>."
                    if expiry_text and business.get("license_status")=="active"
                    else "Срок тарифа закончился. Подайте заявку на продление, чтобы снова принимать записи.")
        await telegram_call("sendMessage", {
            "chat_id": int(chat_id),
            "text": ("У вас уже есть кабинет BookingOS: <b>"+html.escape(str(business.get("name") or "Ваш бизнес"))+
                     "</b>.\n"+state_text+"\n\nВыберите тариф продления и отправьте заявку. Менеджер свяжется с вами в течение 24 часов."),
            "parse_mode":"HTML",
            "reply_markup":{"inline_keyboard":[
                [{"text":"🔄 Выбрать тариф и подать заявку","web_app":{"url":OWNER_APP_URL}}],
                [{"text":"🎬 Посмотреть демо","url":DEMO_URL}],
            ]},
        })
        return
    await booking_api({"action":"start_owner_draft","telegram_user_id":int(telegram_user_id),
                       "chat_id":int(chat_id),"telegram_username":username})
    await telegram_call("sendMessage", {
        "chat_id":int(chat_id),
        "text":(
            "🏢 <b>Подключение BookingOS для вашего бизнеса</b>\n\n"
            "Выберите формат работы: продавец товаров (Авито, Юла, барахолки, рынок или магазин) "
            "либо большой бизнес. Затем посмотрите демо, выберите тариф и отправьте заявку.\n\n"
            "✅ Заявка будет рассмотрена в течение 24 часов. Менеджер свяжется с вами в этом чате, "
            "согласует детали и сообщит дальнейшие шаги.\n\n"
            "После одобрения вы получите одноразовый код. Его нужно будет ввести на сайте BookingOS. "
            "Чеки и скриншоты отправлять не требуется."
        ),
        "parse_mode":"HTML",
        "reply_markup":{"inline_keyboard":[
            [{"text":"🎬 Посмотреть демо","url":DEMO_URL}],
            [{"text":"📨 Выбрать тариф и подать заявку","web_app":{"url":OWNER_APP_URL}}],
        ]},
    })


async def process_receipt_message(message: dict, chat_id: int, telegram_user_id: int, username: str | None):
    await send_plain_message(
        chat_id,
        "Для подключения BookingOS чеки и фотографии не нужны. Нажмите /cabinet, выберите тариф и отправьте заявку. Менеджер свяжется с вами в течение 24 часов."
    )


async def send_start_message(chat_id: int, first_name: str | None = None, business: dict | None = None):
    if business is None:
        business = await get_business_for_chat(chat_id)
    if not business:
        await send_plain_message(chat_id, "Не удалось найти компанию. Откройте персональную ссылку для записи, которую вам прислал бизнес.")
        return

    business_id = str(business["id"])
    public_slug = str(business.get("public_slug") or "")
    try:
        await booking_api({
            "action": "set_chat_context",
            "business_id": business_id,
            "chat_id": int(chat_id),
        })
    except Exception:
        logger.exception("Could not save Telegram chat context for business=%s", business_id)

    name = str(business.get("name") or "Наш бизнес")
    welcome = str(business.get("welcome_text") or "Выберите услугу, дату и удобное время — мы бережно сохраним вашу запись.")
    greeting = f"Здравствуйте, {html.escape(first_name)}! 👋\n\n" if first_name else "Здравствуйте! 👋\n\n"
    message = (
        f"<b>{html.escape(name)}</b>\n"
        f"{greeting}"
        f"{html.escape(welcome)}\n\n"
        "Нажмите кнопку ниже, чтобы открыть форму записи."
    )
    await telegram_call(
        "sendMessage",
        {
            "chat_id": int(chat_id),
            "text": message,
            "parse_mode": "HTML",
            "reply_markup": telegram_markup(public_slug),
        },
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    global HTTP
    HTTP = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=8.0))
    if BOT_TOKEN and WEBHOOK_SECRET:
        webhook_payload = {
            "url": PUBLIC_URL + "/telegram/webhook",
            "allowed_updates": ["message", "callback_query", "managed_bot"],
            "drop_pending_updates": False,
            "secret_token": WEBHOOK_SECRET,
            "max_connections": 10,
        }
        try:
            try:
                await telegram_call("setMySettings", {"can_manage_bots": True})
                manager_info = await telegram_call("getMe", {})
                if not manager_info.get("can_manage_bots"):
                    logger.warning("Telegram bot-management mode is not active; enable it in @BotFather if creation requests fail")
            except Exception:
                logger.warning("Telegram Bot Management Mode could not be enabled through Bot API; @BotFather may require a manual toggle")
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
            logger.info("Telegram webhook registered; multi-business routing enabled")
        except Exception:
            logger.exception("Telegram setup failed")
    elif BOT_TOKEN:
        logger.error("TELEGRAM_WEBHOOK_SECRET is missing; webhook registration is disabled")
    else:
        logger.error("BOT_TOKEN is missing; Telegram integration is disabled")
    yield
    await HTTP.aclose()
    HTTP = None


PUBLIC_HOST = urlparse(PUBLIC_URL).hostname or "telegram-business-assistant.onrender.com"
ALLOWED_HOSTS = list({PUBLIC_HOST, "localhost", "127.0.0.1"})

app = FastAPI(title="BookingOS Multi-Business Platform", version="2.0.0", lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if request.url.path.startswith("/api/") or request.url.path == "/telegram/webhook":
        response.headers["Cache-Control"] = "no-store"
    if request.url.path in {"/", "/dashboard", "/app", "/demo", "/owner", "/activation-guide"} or request.url.path.startswith("/shop/"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; base-uri 'self'; object-src 'none'; form-action 'self'; "
            "script-src 'self' 'unsafe-inline' https://telegram.org https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; img-src 'self' data: https:; "
            "connect-src 'self' https://gfuqqreypvmwjnzawqai.supabase.co "
            "wss://gfuqqreypvmwjnzawqai.supabase.co; "
            "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
        )
    return response


@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    file_path = STATIC_DIR / "dashboard.html"
    if not file_path.exists():
        return JSONResponse({"service": "booking-platform", "status": "ok", "dashboard": "not_deployed"})
    return FileResponse(file_path, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.api_route("/dashboard", methods=["GET", "HEAD"])
async def dashboard():
    file_path = STATIC_DIR / "dashboard.html"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Dashboard is not deployed")
    return FileResponse(file_path, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.api_route("/demo", methods=["GET", "HEAD"])
async def product_demo():
    file_path = STATIC_DIR / "demo.html"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Demo page is not deployed")
    return FileResponse(file_path, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.api_route("/healthz", methods=["GET", "HEAD"])
async def health():
    return {
        "status": "ok",
        "telegram_configured": bool(BOT_TOKEN),
        "booking_api_configured": bool(BOOKING_API_URL and BOOKING_API_KEY),
        "receipt_photo_activation_enabled": True,
        "multi_business": True,
    }


@app.get("/app")
async def mini_app():
    file_path = STATIC_DIR / "index.html"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Mini App not found")
    return FileResponse(file_path, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/owner")
async def owner_mini_app():
    return FileResponse(STATIC_DIR / "owner.html", media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/activation-guide")
async def activation_guide():
    return FileResponse(STATIC_DIR / "activation-guide.html", media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/shop/{public_slug}")
async def seller_storefront(public_slug: str):
    if len(public_slug) > 80 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", public_slug):
        raise HTTPException(status_code=404, detail="Магазин не найден.")
    file_path = STATIC_DIR / "shop.html"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Страница магазина ещё не опубликована.")
    return FileResponse(file_path, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.post("/api/owner/status")
async def api_owner_status(request: Request):
    user=await require_webapp_user(request)
    try:
        current=await booking_api({"action":"check_business_for_telegram","telegram_user_id":int(user["id"])})
        pending=await booking_api({"action":"get_pending_payment_order","telegram_user_id":int(user["id"])})
    except ApiError:
        raise HTTPException(status_code=503,detail="Не удалось проверить статус кабинета.")
    exists=isinstance(current,dict) and bool(current.get("exists"))
    response={"exists":exists}
    if exists:
        business=current.get("business") or {}
        response["business"]={
            "name":business.get("name"),"account_type":business.get("account_type") or "business",
            "license_status":business.get("license_status"),"license_plan":business.get("license_plan"),
            "license_expires_at":business.get("license_expires_at"),
        }
    if isinstance(pending,dict) and pending.get("status")=="pending":
        response["pending_request"]={
            "id":pending.get("id"),"business_name":pending.get("business_name"),
            "account_type":pending.get("account_type") or "business",
            "plan_code":pending.get("plan_code"),"created_at":pending.get("created_at"),
            "expires_at":pending.get("expires_at"),
        }
    return response


@app.post("/api/owner/order")
async def api_owner_create_order(request: Request):
    user=await require_webapp_user(request)
    enforce_rate_limit("owner-order-ip",get_client_ip(request),6,300,"Слишком много попыток. Попробуйте позже.")
    payload=await read_json_payload(request,8192,"Некорректные данные заявки.")
    plan_code=str(payload.get("plan_code","") if isinstance(payload,dict) else "")
    account_type=str(payload.get("account_type","") if isinstance(payload,dict) else "")
    requested_name=" ".join(str(payload.get("business_name","") if isinstance(payload,dict) else "").split()).strip()
    if account_type not in {"seller","business"}:
        raise HTTPException(status_code=400,detail="Выберите формат кабинета.")
    if plan_code not in OWNER_PLANS:
        raise HTTPException(status_code=400,detail="Выберите один из доступных тарифов.")
    if not MANAGER_TELEGRAM_ID.isdigit():
        logger.error("BookingOS manager Telegram ID is not configured")
        raise HTTPException(status_code=503,detail="Приём заявок временно недоступен. Попробуйте позже.")
    try:
        current=await booking_api({"action":"check_business_for_telegram","telegram_user_id":int(user["id"])})
        existing=current.get("business") if isinstance(current,dict) and current.get("exists") else None
        account_type=str(existing.get("account_type") or "business") if existing else account_type
        business_name=str(existing.get("name") if existing else requested_name).strip()
        if len(business_name)<2 or len(business_name)>120:
            raise HTTPException(status_code=400,detail="Введите название бизнеса (от 2 до 120 символов).")
        order=await booking_api({
            "action":"create_payment_order","telegram_user_id":int(user["id"]),"chat_id":int(user["id"]),
            "telegram_username":user.get("username"),"telegram_first_name":user.get("first_name"),
            "telegram_last_name":user.get("last_name"),"business_name":business_name,
            "account_type":account_type,"plan_code":plan_code,
        })
    except ApiError as error:
        if error.status_code==409:
            raise HTTPException(status_code=409,detail="У вас уже есть активная заявка или одобренный запрос. Проверьте сообщения от BookingOS в Telegram.")
        logger.warning("Could not create BookingOS application")
        raise HTTPException(status_code=503,detail="Не удалось отправить заявку. Попробуйте ещё раз.")
    if not isinstance(order,dict) or not order.get("id"):
        raise HTTPException(status_code=503,detail="Не удалось сохранить заявку. Попробуйте ещё раз.")
    plan=OWNER_PLANS[plan_code]
    full_name=" ".join(part for part in [str(user.get("first_name") or "").strip(),str(user.get("last_name") or "").strip()] if part).strip() or "Пользователь Telegram"
    username=str(user.get("username") or "").strip()
    username_text="@"+html.escape(username) if username else "не указан"
    request_time=order.get("created_at") or datetime.now(timezone.utc).isoformat()
    try:
        request_time=datetime.fromisoformat(str(request_time).replace("Z","+00:00")).astimezone(ZoneInfo("Europe/Amsterdam")).strftime("%d.%m.%Y %H:%M")
    except Exception:
        request_time=str(request_time)
    request_type="Продление действующего кабинета" if order.get("business_id") else "Новое подключение"
    account_type_title="Продавец товаров" if account_type=="seller" else "Большой бизнес"
    manager_text=(
        "📨 <b>Новая заявка BookingOS</b>\n\n"
        f"<b>Тип:</b> {html.escape(request_type)}\n"
        f"<b>Формат кабинета:</b> {html.escape(account_type_title)}\n"
        f"<b>Название:</b> {html.escape(business_name)}\n"
        f"<b>Тариф:</b> {html.escape(plan['title'])}\n"
        f"<b>Стоимость:</b> {plan['amount']:,} ₽\n\n"
        f"<b>Клиент:</b> <a href=\"tg://user?id={int(user['id'])}\">{html.escape(full_name)}</a>\n"
        f"<b>Telegram:</b> {username_text}\n"
        f"<b>Telegram ID:</b> <code>{int(user['id'])}</code>\n"
        f"<b>Время заявки:</b> {html.escape(request_time)}\n"
        f"<b>Номер заявки:</b> <code>{html.escape(str(order['id']))}</code>\n\n"
        "Свяжитесь с клиентом и согласуйте оплату. После подтверждения поступления денег нажмите «Одобрить и выдать код»."
    )
    try:
        await telegram_call("sendMessage",{
            "chat_id":int(MANAGER_TELEGRAM_ID),"text":manager_text,"parse_mode":"HTML",
            "reply_markup":{"inline_keyboard":[
                [{"text":"✅ Одобрить и выдать код","callback_data":"request:approve:"+str(order["id"])}],
                [{"text":"✖️ Отклонить заявку","callback_data":"request:reject:"+str(order["id"])}],
            ]},
        })
        await booking_api({"action":"mark_application_notified","payment_order_id":str(order["id"]),
                           "manager_telegram_user_id":int(MANAGER_TELEGRAM_ID)})
    except Exception:
        logger.exception("Could not notify BookingOS manager for application %s",order["id"])
        raise HTTPException(status_code=503,detail="Заявка создана, но не удалось уведомить менеджера. Напишите нам в Telegram.")
    try:
        await telegram_call("sendMessage",{
            "chat_id":int(user["id"]),"parse_mode":"HTML",
            "text":(
                "✅ <b>Ваша заявка на создание кабинета BookingOS успешно принята!</b>\n\n"
                f"Название: <b>{html.escape(business_name)}</b>\n"
                f"Формат: <b>{html.escape(account_type_title)}</b>\n"
                f"Тариф: <b>{html.escape(plan['title'])}</b>\n\n"
                "Менеджер рассмотрит заявку в течение 24 часов и свяжется с вами в этом чате. "
                "После согласования и подтверждения оплаты вы получите одноразовый код для активации кабинета. "
                "Чек или скриншот отправлять не нужно."
            ),
        })
    except Exception:
        logger.warning("Could not send application confirmation to Telegram user %s",int(user["id"]))
    return {"request_id":order["id"],"business_name":business_name,"account_type":account_type,
            "plan_code":plan_code,"plan_title":plan["title"],"status":"pending"}


@app.post("/api/owner/redeem")
async def api_owner_redeem(request: Request):
    enforce_rate_limit(
        "owner-redeem",
        get_client_ip(request),
        6,
        60,
        "Слишком много попыток. Подождите минуту и попробуйте снова.",
    )
    payload = await read_json_payload(request, 8192, "Некорректный запрос.")
    code = str(payload.get("code", "") if isinstance(payload, dict) else "").strip().upper()
    if len(code) != 12 or any(ch not in OWNER_CODE_ALPHABET for ch in code):
        raise HTTPException(status_code=400, detail="Введите 12-значный код из Telegram-бота.")
    try:
        result = await booking_api({"action": "redeem_owner_code", "code": code})
    except ApiError as error:
        if error.status_code == 409:
            raise HTTPException(status_code=409, detail="Код недействителен, уже использован или истёк. Запросите новый командой /cabinet в Telegram.")
        raise HTTPException(status_code=503, detail="Не удалось создать кабинет. Попробуйте позже или запросите новый код.")
    if not isinstance(result, dict):
        raise HTTPException(status_code=503, detail="Не удалось завершить активацию. Запросите новый код в Telegram.")
    telegram_chat_id = result.get("telegram_chat_id")
    business = result.get("business") or {}
    if result.get("renewal"):
        try:
            if telegram_chat_id:
                booking_link = "https://t.me/" + BOT_USERNAME + "?start=b_" + quote(str(business.get("public_slug") or ""), safe="")
                await telegram_call("sendMessage", {
                    "chat_id": int(telegram_chat_id),
                    "text": (
                        "✅ <b>Тариф BookingOS продлён!</b>\n\n"
                        f"Компания: <b>{html.escape(str(business.get('name') or 'Ваш бизнес'))}</b>\n"
                        f"Доступ до: <b>{html.escape(str(result.get('license_expires_at') or ''))}</b>\n\n"
                        f"Ваша персональная ссылка осталась прежней: {html.escape(booking_link)}"
                    ),
                    "parse_mode": "HTML",
                })
        except Exception:
            logger.warning("Could not send renewal confirmation")
        return {
            "renewal": True,
            "business_name": business.get("name"),
            "license_expires_at": result.get("license_expires_at"),
        }
    if not result.get("auth_email") or not result.get("auth_password"):
        raise HTTPException(status_code=503, detail="Не удалось завершить создание кабинета. Запросите новый код в Telegram.")
    try:
        if telegram_chat_id:
            booking_link = "https://t.me/" + BOT_USERNAME + "?start=b_" + quote(str(business.get("public_slug") or ""), safe="")
            await telegram_call("sendMessage", {
                "chat_id": int(telegram_chat_id),
                "text": (
                    "🎉 <b>Личный кабинет BookingOS создан!</b>\n\n"
                    f"Компания: <b>{html.escape(str(business.get('name') or 'Ваш бизнес'))}</b>\n"
                    f"Ссылка для клиентов: {html.escape(booking_link)}\n\n"
                    f"Доступ до: <b>{html.escape(str(result.get('license_expires_at') or ''))}</b>\n\n"
                    "Добавьте услуги и настройте расписание на сайте."
                ),
                "parse_mode": "HTML",
            })
    except Exception:
        logger.warning("Could not send owner onboarding confirmation")
    return {
        "email": result["auth_email"],
        "password": result["auth_password"],
        "business_name": business.get("name"),
    }


def managed_bot_keyboard(business_name: str, business_id: str) -> dict:
    clean = re.sub(r"[^a-zA-Z0-9_]+", "_", str(business_name).strip()).strip("_").lower()
    suffix = re.sub(r"[^0-9a-f]", "", str(business_id).lower())[-6:] or secrets.token_hex(3)
    suggested_username = ("bookings_" + clean[:12] + "_" + suffix + "bot")[:32]
    if len(suggested_username) < 5 or not suggested_username[-3:].lower() == "bot":
        suggested_username = "bookings_" + suffix + "bot"
    suggested_name = (str(business_name).strip()[:42] + " · BookingOS")[:64]
    return {
        "keyboard": [[{
            "text": "➕ Создать мой Telegram-бот",
            "request_managed_bot": {
                "request_id": secrets.randbelow(2_000_000_000) + 1,
                "suggested_name": suggested_name,
                "suggested_username": suggested_username,
            },
        }]],
        "resize_keyboard": True,
        "one_time_keyboard": True,
        "is_persistent": False,
    }


async def request_managed_business_bot(chat_id: int, owner_telegram_id: int, business: dict):
    if not BOT_TOKEN:
        await send_plain_message(chat_id, "Создание персонального бота сейчас недоступно.")
        return
    if not business or int(business.get("license_telegram_user_id") or business.get("owner_chat_id") or 0) != int(owner_telegram_id):
        await send_plain_message(chat_id, "Этот кабинет не привязан к вашему Telegram-аккаунту.")
        return
    existing = await booking_api({"action": "get_business_bot_status", "business_id": str(business["id"])})
    if isinstance(existing, dict) and existing.get("bot_username") and existing.get("status") == "active":
        link = "https://t.me/" + str(existing["bot_username"])
        await telegram_call("sendMessage", {
            "chat_id": int(chat_id),
            "text": (
                "✅ <b>Ваш Telegram-бот уже подключён</b>\n\n"
                f"Бот: <b>@{html.escape(str(existing['bot_username']))}</b>\n"
                "Откройте его и нажмите Start, чтобы проверить Mini App и получать уведомления."
            ),
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": [[{"text": "🤖 Открыть мой бот", "url": link}]]},
        })
        return
    try:
        manager_info = await telegram_call("getMe", {})
        if not manager_info.get("can_manage_bots"):
            await send_plain_message(
                chat_id,
                "Чтобы выдать персонального бота, BookingOS нужно включить управление ботами в Telegram. "
                "Администратор должен активировать Bot Management Mode в @BotFather для @"
                + BOT_USERNAME + ". После этого повторите /mybot."
            )
            return
        await telegram_call("sendMessage", {
            "chat_id": int(chat_id),
            "text": (
                "🤖 <b>Создаём ваш персональный Telegram-бот</b>\n\n"
                "Нажмите кнопку под сообщением. Telegram предложит имя и username нового бота. "
                "Вы сможете изменить их перед созданием.\n\n"
                "После подтверждения BookingOS автоматически подключит бота к вашему Mini App."
            ),
            "parse_mode": "HTML",
            "reply_markup": managed_bot_keyboard(str(business.get("name") or "Мой магазин"), str(business["id"])),
        })
    except Exception:
        logger.exception("Could not send managed bot creation keyboard")
        await send_plain_message(
            chat_id,
            "Не удалось открыть создание бота. Проверьте Bot Management Mode у @"
            + BOT_USERNAME + " в @BotFather и повторите /mybot."
        )


async def handle_managed_bot_update(update: dict):
    data = update.get("managed_bot") or {}
    bot = data.get("bot") or {}
    owner = data.get("user") or {}
    bot_id = bot.get("id")
    owner_id = owner.get("id")
    username = str(bot.get("username") or "").strip().lstrip("@")
    name = str(bot.get("first_name") or bot.get("name") or "Мой бот").strip()[:64]
    if not bot_id or not owner_id or not username:
        logger.warning("Managed bot update did not contain complete bot and owner details")
        return
    try:
        business_status = await booking_api({
            "action": "check_business_for_telegram",
            "telegram_user_id": int(owner_id),
        })
        business = business_status.get("business") if isinstance(business_status, dict) else None
        if not isinstance(business, dict) or not business_status.get("exists"):
            await telegram_call("sendMessage", {
                "chat_id": int(owner_id),
                "text": "Сначала создайте и активируйте кабинет BookingOS, затем подключите к нему персонального бота.",
            })
            return
        token = await telegram_call("getManagedBotToken", {"user_id": int(bot_id)})
        if not isinstance(token, str) or len(token) < 30:
            raise ApiError("Telegram did not return a valid managed bot token")
        route_secret = secrets.token_urlsafe(32)
        secret_hash = hashlib.sha256(route_secret.encode("utf-8")).hexdigest()
        saved = await booking_api({
            "action": "store_managed_business_bot",
            "owner_telegram_id": int(owner_id),
            "telegram_bot_id": int(bot_id),
            "bot_username": username,
            "bot_name": name,
            "bot_token": token,
            "webhook_secret_hash": secret_hash,
        })
        if not isinstance(saved, dict) or not saved.get("business_id"):
            raise ApiError("Managed bot could not be attached to a business")
        business_id = str(saved["business_id"])
        public_slug = str(saved.get("public_slug") or business.get("public_slug") or "")
        mini_app_url = PUBLIC_URL + "/app?business=" + quote(public_slug, safe="")
        await telegram_call_with_token(token, "setWebhook", {
            "url": PUBLIC_URL + "/telegram/managed/" + str(int(bot_id)),
            "allowed_updates": ["message", "callback_query"],
            "drop_pending_updates": False,
            "secret_token": route_secret,
            "max_connections": 10,
        })
        menu_text = "Купить / записаться" if business.get("account_type") == "seller" else "Записаться"
        await telegram_call_with_token(token, "setChatMenuButton", {
            "menu_button": {
                "type": "web_app",
                "text": menu_text,
                "web_app": {"url": mini_app_url},
            }
        })
        await telegram_call_with_token(token, "setMyCommands", {
            "commands": [
                {"command": "start", "description": "Открыть Mini App"},
                {"command": "help", "description": "Помощь"},
            ]
        })
        await telegram_call_with_token(token, "setMyDescription", {
            "description": (str(business.get("name") or "Мой бизнес") + " · запись, товары и заказы через BookingOS")[:512],
        })
        await telegram_call("sendMessage", {
            "chat_id": int(owner_id),
            "text": (
                "🎉 <b>Ваш персональный Telegram-бот подключён!</b>\n\n"
                f"Бот: <b>@{html.escape(username)}</b>\n"
                "Теперь откройте его и нажмите Start. Это включит уведомления о новых заявках и заказах.\n\n"
                "Клиенты смогут открывать Mini App прямо в Telegram через меню бота."
            ),
            "parse_mode": "HTML",
            "reply_markup": {"remove_keyboard": True},
        })
        await telegram_call("sendMessage", {
            "chat_id": int(owner_id),
            "text": "✅ Ваш персональный бот готов. Откройте его и нажмите Start, чтобы включить уведомления.",
            "reply_markup": {"inline_keyboard": [[{"text": "🤖 Открыть мой бот", "url": "https://t.me/" + username}]]},
        })
        logger.info("Managed bot attached: business=%s bot_id=%s", business_id, int(bot_id))
    except Exception:
        logger.exception("Managed bot setup failed for bot_id=%s owner=%s", bot_id, owner_id)
        try:
            await telegram_call("sendMessage", {
                "chat_id": int(owner_id),
                "text": (
                    "Не удалось автоматически подключить нового бота. "
                    "Проверьте, что BookingOS имеет право управлять ботами, и повторите /mybot."
                ),
            })
        except Exception:
            pass


async def managed_bot_webhook(telegram_bot_id: int, request: Request):
    bot = await booking_api({"action": "get_business_bot_by_id", "telegram_bot_id": int(telegram_bot_id)})
    if not isinstance(bot, dict) or int(bot.get("telegram_bot_id") or 0) != int(telegram_bot_id):
        raise HTTPException(status_code=404, detail="Bot not found")
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    supplied_hash = hashlib.sha256(supplied.encode("utf-8")).hexdigest() if supplied else ""
    if not supplied_hash or not hmac.compare_digest(supplied_hash, str(bot.get("webhook_secret_hash") or "")):
        raise HTTPException(status_code=403, detail="Forbidden")
    update = await read_json_payload(request, 262144, "Invalid JSON")
    token = str(bot.get("token") or "")
    message = update.get("message") or {}
    if message:
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        sender = message.get("from") or {}
        sender_id = int(sender.get("id") or 0)
        first_name = str(sender.get("first_name") or "").strip()
        text = str(message.get("text") or "").strip()
        if not chat_id or chat.get("type") != "private":
            return {"ok": True}
        if sender_id == int(bot.get("owner_telegram_id") or 0):
            try:
                await booking_api({
                    "action": "record_business_bot_chat",
                    "business_id": str(bot["business_id"]),
                    "owner_telegram_id": sender_id,
                    "chat_id": int(chat_id),
                })
            except Exception:
                logger.warning("Could not register owner chat for managed bot %s", telegram_bot_id)
        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""
        if command in ("/start", "/help"):
            is_seller = bot.get("account_type") == "seller"
            title = str(bot.get("business_name") or "Наш бизнес")
            welcome = (
                "Посмотрите каталог товаров, выберите позицию и отправьте заказ."
                if is_seller else "Выберите услугу, дату и удобное время для записи."
            )
            greeting = f"Здравствуйте, {html.escape(first_name)}!\n\n" if first_name else "Здравствуйте!\n\n"
            button_label = "🛍 Открыть каталог" if is_seller else "📅 Записаться онлайн"
            style = "primary"
            try:
                settings = await get_business_by_id(str(bot["business_id"]))
                app_settings = settings.get("app_settings") if isinstance(settings, dict) else {}
                if isinstance(app_settings, dict):
                    welcome = str(app_settings.get("welcome_text") or welcome)
                    button_label = str(app_settings.get("button_text") or button_label)[:48]
                    style = app_settings.get("telegram_button_style") if app_settings.get("telegram_button_style") in ("primary", "success", "danger") else "primary"
            except Exception:
                pass
            await telegram_call_with_token(token, "sendMessage", {
                "chat_id": int(chat_id),
                "text": f"<b>{html.escape(title)}</b>\n\n{greeting}{html.escape(welcome)}",
                "parse_mode": "HTML",
                "reply_markup": {"inline_keyboard": [[{
                    "text": button_label,
                    "style": style,
                    "web_app": {"url": PUBLIC_URL + "/app?business=" + quote(str(bot.get("public_slug") or ""), safe="")},
                }]]},
            })
        else:
            await telegram_call_with_token(token, "sendMessage", {
                "chat_id": int(chat_id),
                "text": "Откройте Mini App через кнопку «Купить / записаться» рядом с полем сообщения.",
            })
    callback = update.get("callback_query") or {}
    if callback:
        try:
            await telegram_call_with_token(token, "answerCallbackQuery", {"callback_query_id": callback.get("id")})
        except Exception:
            pass
    return {"ok": True}


@app.post("/telegram/managed/{telegram_bot_id}")
async def managed_telegram_webhook(telegram_bot_id: int, request: Request):
    return await managed_bot_webhook(telegram_bot_id, request)


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    if not WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Webhook security is not configured")
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(supplied, WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Forbidden")
    update = await read_json_payload(request, 262144, "Invalid JSON")
    if update.get("managed_bot"):
        await handle_managed_bot_update(update)
        return {"ok": True}

    message = update.get("message") or {}
    if message:
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        sender = message.get("from") or {}
        telegram_user_id = sender.get("id")
        username = sender.get("username")
        first_name = sender.get("first_name")
        text = (message.get("text") or "").strip()

        if not chat_id:
            return {"ok": True}
        if not text and (message.get("photo") or message.get("document")):
            if chat.get("type") == "private" and telegram_user_id:
                await process_receipt_message(message, int(chat_id), int(telegram_user_id), username)
            else:
                await send_plain_message(chat_id, "Чек можно отправить только в личный чат с ботом.")
            return {"ok": True}
        if not text:
            return {"ok": True}

        parts = text.split(maxsplit=1)
        command = parts[0].split("@", 1)[0].lower()
        payload = parts[1].strip() if len(parts) > 1 else ""

        if command in ("/mybot", "/bot"):
            if chat.get("type") != "private" or not telegram_user_id:
                await send_plain_message(chat_id, "Команда /mybot работает только в личном чате с ботом.")
                return {"ok": True}
            status = await booking_api({"action": "check_business_for_telegram", "telegram_user_id": int(telegram_user_id)})
            business = status.get("business") if isinstance(status, dict) and status.get("exists") else None
            if not isinstance(business, dict):
                await send_plain_message(chat_id, "Сначала создайте и активируйте кабинет BookingOS командой /cabinet.")
            else:
                await request_managed_business_bot(int(chat_id), int(telegram_user_id), business)
            return {"ok": True}

        if command == "/cabinet":
            if chat.get("type") != "private" or not telegram_user_id:
                await send_plain_message(chat_id, "Команда /cabinet работает только в личном чате с ботом.")
            else:
                approved_order = await booking_api({
                    "action": "get_approved_payment_order",
                    "telegram_user_id": int(telegram_user_id),
                })
                if isinstance(approved_order, dict) and approved_order.get("id"):
                    await booking_api({
                        "action": "start_owner_draft",
                        "telegram_user_id": int(telegram_user_id),
                        "chat_id": int(chat_id),
                        "telegram_username": username,
                    })
                    await issue_owner_code(
                        int(chat_id),
                        int(telegram_user_id),
                        username,
                        str(approved_order.get("business_name") or "Мой бизнес"),
                        str(approved_order["id"]),
                        str(approved_order.get("plan_code") or ""),
                    )
                else:
                    await send_owner_intro(int(chat_id), int(telegram_user_id), username)
            return {"ok": True}

        if command in ("/cancel", "/cancel_cabinet"):
            if telegram_user_id:
                await booking_api({"action": "cancel_owner_draft", "telegram_user_id": int(telegram_user_id)})
            await send_plain_message(chat_id, "Создание кабинета отменено.")
            return {"ok": True}

        if command in ("/connect",):
            if chat.get("type") != "private" or not telegram_user_id:
                await send_plain_message(chat_id, "Для защиты аккаунта подключайте Telegram только в личном чате с ботом.")
            elif not payload:
                await send_plain_message(chat_id, "Старый способ подключения отключён. Используйте команду /cabinet.")
            else:
                await connect_telegram(chat_id, int(telegram_user_id), username, payload.split()[0])
            return {"ok": True}

        if telegram_user_id and chat.get("type") == "private" and not command.startswith("/"):
            draft = await booking_api({"action": "get_owner_draft", "telegram_user_id": int(telegram_user_id)})
            if isinstance(draft, dict) and draft:
                await send_plain_message(chat_id, "Продолжите оформление в открывшемся Mini App BookingOS. Название бизнеса указывается там.")
                return {"ok": True}
        elif telegram_user_id and chat.get("type") == "private" and command.startswith("/") and command not in ("/start", "/help"):
            draft = await booking_api({"action": "get_owner_draft", "telegram_user_id": int(telegram_user_id)})
            if isinstance(draft, dict) and draft:
                await send_plain_message(chat_id, "Продолжите оформление в Mini App BookingOS или отправьте /cancel для отмены.")
                return {"ok": True}

        if command == "/start" and payload.startswith("bot_"):
            if chat.get("type") != "private" or not telegram_user_id:
                await send_plain_message(chat_id, "Откройте ссылку подключения в личном чате с BookingOS.")
                return {"ok": True}
            business = await get_business_by_slug(payload[4:])
            if not business:
                await send_plain_message(chat_id, "Не удалось найти кабинет. Проверьте ссылку из BookingOS.")
                return {"ok": True}
            await request_managed_business_bot(int(chat_id), int(telegram_user_id), business)
            return {"ok": True}

        if command == "/start" and payload.startswith("c_"):
            if chat.get("type") != "private" or not telegram_user_id:
                await send_plain_message(chat_id, "Откройте ссылку подключения в личном чате с ботом.")
            else:
                await connect_telegram(chat_id, int(telegram_user_id), username, payload[2:])
            return {"ok": True}

        if command in ("/start", "/help"):
            if command == "/start" and payload.startswith("b_"):
                business = await get_business_by_slug(payload[2:])
                if not business:
                    await send_plain_message(chat_id, "Ссылка на запись недействительна или доступ бизнеса неактивен. Попросите актуальную ссылку.")
                    return {"ok": True}
                await send_start_message(chat_id, first_name, business)
            elif command == "/start" and payload:
                business = await get_business_by_slug(payload)
                if business:
                    await send_start_message(chat_id, first_name, business)
                else:
                    await send_owner_welcome(int(chat_id), first_name)
            else:
                await send_owner_welcome(int(chat_id), first_name)
        else:
            await send_start_message(chat_id, first_name)
        return {"ok": True}

    callback = update.get("callback_query") or {}
    if callback:
        data = callback.get("data", "")
        message_data = callback.get("message") or {}
        chat_id = ((message_data.get("chat") or {}).get("id"))
        callback_id = callback.get("id")
        if callback_id:
            try:
                await telegram_call("answerCallbackQuery", {"callback_query_id": callback_id})
            except Exception:
                logger.warning("Could not acknowledge callback query")
        if not chat_id:
            return {"ok": True}

        try:
            callback_action, _, callback_slug = str(data).partition(":")
            if callback_action == "cabinet":
                sender = callback.get("from") or {}
                await send_owner_intro(int(chat_id), int(sender.get("id") or chat_id), sender.get("username"))
                return {"ok": True}
            if callback_action == "request":
                sender=callback.get("from") or {}
                sender_id=int(sender.get("id") or 0)
                if not MANAGER_TELEGRAM_ID.isdigit() or sender_id!=int(MANAGER_TELEGRAM_ID):
                    await send_plain_message(int(chat_id),"Эта кнопка доступна только менеджеру BookingOS.")
                    return {"ok":True}
                decision,_,request_id=str(callback_slug).partition(":")
                if decision not in ("approve","reject") or not re.fullmatch(r"[0-9a-f-]{36}",request_id,flags=re.IGNORECASE):
                    await send_plain_message(int(chat_id),"Некорректная заявка.")
                    return {"ok":True}
                if decision=="approve":
                    approved=await booking_api({"action":"manager_approve_payment_order","payment_order_id":request_id,
                                                "manager_telegram_user_id":sender_id})
                    if not isinstance(approved,dict) or not approved.get("id"):
                        raise ApiError("Invalid approved application")
                    customer_chat_id=int(approved.get("telegram_chat_id") or approved.get("telegram_user_id"))
                    customer_user_id=int(approved["telegram_user_id"])
                    await issue_owner_code(customer_chat_id,customer_user_id,approved.get("telegram_username"),
                                           str(approved.get("business_name") or "Мой бизнес"),str(approved["id"]),
                                           str(approved.get("plan_code") or ""))
                    await send_plain_message(int(chat_id),"✅ Заявка одобрена. Одноразовый код отправлен клиенту.")
                else:
                    rejected=await booking_api({"action":"manager_reject_payment_order","payment_order_id":request_id,
                                                "manager_telegram_user_id":sender_id})
                    if not isinstance(rejected,dict) or not rejected.get("id"):
                        raise ApiError("Invalid rejected application")
                    customer_chat_id=int(rejected.get("telegram_chat_id") or rejected.get("telegram_user_id"))
                    await send_plain_message(customer_chat_id,
                        "К сожалению, ваша заявка на подключение BookingOS отклонена. Напишите менеджеру в этот чат, чтобы уточнить детали.")
                    await send_plain_message(int(chat_id),"Заявка отклонена. Клиенту отправлено уведомление.")
                try:
                    await telegram_call("editMessageReplyMarkup",{
                        "chat_id":int(chat_id),"message_id":int(message_data.get("message_id")),
                        "reply_markup":{"inline_keyboard":[]},
                    })
                except Exception:
                    logger.warning("Could not remove manager decision buttons")
                return {"ok":True}
            if callback_slug:
                business = await get_business_by_slug(callback_slug)
            else:
                business = await get_business_for_chat(int(chat_id))
            if not business:
                await send_plain_message(chat_id, "Не удалось определить компанию для этой кнопки. Откройте персональную ссылку бизнеса.")
                return {"ok": True}
            business_id = str(business["id"])
            if callback_action == "services":
                _, services = await get_business_and_services(business_id)
                lines = [f"<b>{html.escape(str(business.get('name') or 'Услуги'))}</b>\n"]
                for service in services:
                    duration = service.get("duration_minutes")
                    suffix = f" · {int(duration)} мин." if duration else ""
                    lines.append(f"• {html.escape(str(service.get('name', 'Услуга')))}{suffix}")
                lines.append("\nНажмите «Записаться онлайн», чтобы выбрать удобное время.")
                await telegram_call("sendMessage", {
                    "chat_id": int(chat_id), "text": "\n".join(lines),
                    "parse_mode": "HTML", "reply_markup": telegram_markup(str(business.get("public_slug") or "")),
                })
            elif callback_action == "about":
                text = (
                    f"<b>{html.escape(str(business.get('name') or 'Наш бизнес'))}</b>\n\n"
                    f"{html.escape(str(business.get('welcome_text') or 'Будем рады видеть вас!'))}"
                )
                await telegram_call("sendMessage", {
                    "chat_id": int(chat_id), "text": text, "parse_mode": "HTML",
                    "reply_markup": telegram_markup(str(business.get("public_slug") or "")),
                })
        except Exception:
            logger.exception("Could not process Telegram callback")
            await send_plain_message(chat_id, "Не удалось загрузить информацию. Попробуйте открыть меню ещё раз.")
        return {"ok": True}

    return {"ok": True}


async def require_webapp_user(request: Request) -> dict:
    raw = request.headers.get("X-Telegram-Init-Data", "")
    slug = str(request.query_params.get("business") or request.headers.get("X-Business-Slug") or "").strip().lower()
    if slug and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) and BOOKING_API_URL and BOOKING_API_KEY:
        try:
            bot = await booking_api({"action": "get_business_bot_by_slug", "public_slug": slug})
            if isinstance(bot, dict) and bot.get("token"):
                try:
                    return validate_init_data(raw, str(bot["token"]))
                except HTTPException:
                    pass
        except ApiError:
            logger.warning("Could not load managed bot token for Mini App signature verification")
    return validate_init_data(raw, BOT_TOKEN)


async def resolve_webapp_business(request: Request, user: dict, requested_slug: str | None = None):
    slug = (
        requested_slug
        or request.query_params.get("business")
        or request.headers.get("X-Business-Slug")
    )
    if slug:
        slug = str(slug).strip().lower()
        if len(slug) > 80 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
            raise HTTPException(status_code=400, detail="Некорректная ссылка компании.")
        business = await get_business_by_slug(slug)
    else:
        business = None
        context = await booking_api({"action": "get_chat_context", "chat_id": int(user["id"])})
        if isinstance(context, dict) and context.get("business_id"):
            business = await get_business_by_id(str(context["business_id"]))
        if business is None:
            business = await get_business_by_id(BUSINESS_ID)
    if not business:
        raise HTTPException(status_code=404, detail="Не удалось найти бизнес. Откройте персональную ссылку компании.")
    license_status = str(business.get("license_status") or "active")
    license_expiry = business.get("license_expires_at")
    if license_status != "active" or (license_expiry and datetime.fromisoformat(str(license_expiry).replace("Z", "+00:00")) <= datetime.now(timezone.utc)):
        raise HTTPException(status_code=403, detail="Доступ бизнеса к онлайн-записи неактивен.")
    return business


@app.get("/api/shop/{public_slug}")
async def api_public_shop(public_slug: str, request: Request):
    enforce_rate_limit("public-shop-ip", get_client_ip(request), 120, 60, "Слишком много запросов. Попробуйте позже.")
    if len(public_slug) > 80 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", public_slug):
        raise HTTPException(status_code=404, detail="Магазин не найден.")
    try:
        result = await booking_api({"action": "public_shop", "public_slug": public_slug})
    except ApiError as error:
        if error.status_code == 409:
            raise HTTPException(status_code=404, detail="Магазин не найден или временно недоступен.")
        raise HTTPException(status_code=503, detail="Не удалось загрузить каталог. Попробуйте позже.")
    if not isinstance(result, dict) or not isinstance(result.get("business"), dict):
        raise HTTPException(status_code=404, detail="Магазин не найден.")
    return result


@app.post("/api/shop/{public_slug}/orders")
async def api_create_shop_order(public_slug: str, request: Request):
    user = await require_webapp_user(request)
    enforce_rate_limit("shop-order-ip", get_client_ip(request), 12, 300, "Слишком много попыток. Попробуйте позже.")
    if len(public_slug) > 80 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", public_slug):
        raise HTTPException(status_code=404, detail="Магазин не найден.")
    body = await read_json_payload(request, 16384, "Некорректные данные заказа.")
    listing_id = str(body.get("listing_id", "")).strip()
    customer_name = " ".join(str(body.get("customer_name", "")).split()).strip()
    customer_phone = " ".join(str(body.get("customer_phone", "")).split()).strip()
    comment = str(body.get("customer_comment", "")).strip()
    quantity_raw = body.get("quantity", 1)
    fulfillment = str(body.get("fulfillment_method", "pickup")).strip()
    pickup_date_raw = str(body.get("pickup_date", "")).strip()
    pickup_time_raw = str(body.get("pickup_time", "")).strip()
    try:
        quantity = int(quantity_raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Укажите количество товара.")
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", listing_id, flags=re.IGNORECASE):
        raise HTTPException(status_code=400, detail="Выберите товар из каталога.")
    if not 1 <= quantity <= 99:
        raise HTTPException(status_code=400, detail="Количество должно быть от 1 до 99.")
    if len(customer_name) < 2 or len(customer_name) > 120:
        raise HTTPException(status_code=400, detail="Введите имя (от 2 до 120 символов).")
    if len(customer_phone) < 6 or len(customer_phone) > 40:
        raise HTTPException(status_code=400, detail="Введите корректный номер телефона.")
    if len(comment) > 1000:
        raise HTTPException(status_code=400, detail="Комментарий слишком длинный.")
    if fulfillment not in {"pickup", "delivery"}:
        raise HTTPException(status_code=400, detail="Выберите способ получения.")
    pickup_date = None
    pickup_time = None
    if pickup_date_raw:
        try:
            pickup_date = date.fromisoformat(pickup_date_raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="Проверьте дату получения.")
        if pickup_date < date.today():
            raise HTTPException(status_code=400, detail="Дата получения не может быть в прошлом.")
    if pickup_time_raw:
        try:
            pickup_time = time.fromisoformat(pickup_time_raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="Проверьте время получения.")
    try:
        shop = await booking_api({"action": "public_shop", "public_slug": public_slug})
        business = shop.get("business") if isinstance(shop, dict) else None
        if not isinstance(business, dict):
            raise HTTPException(status_code=404, detail="Магазин не найден.")
        authenticated_business = await resolve_webapp_business(request, user, public_slug)
        if str(authenticated_business.get("id")) != str(business.get("id")) or authenticated_business.get("account_type") != "seller":
            raise HTTPException(status_code=403, detail="Откройте Mini App через Telegram-бот продавца.")
        created = await booking_api({
            "action": "create_seller_order",
            "business_id": str(business["id"]),
            "listing_id": listing_id,
            "quantity": quantity,
            "customer_name": customer_name,
            "customer_phone": customer_phone,
            "customer_username": body.get("customer_username"),
            "customer_comment": comment,
            "fulfillment_method": fulfillment,
            "pickup_date": pickup_date.isoformat() if pickup_date else None,
            "pickup_time": pickup_time.strftime("%H:%M:%S") if pickup_time else None,
        })
    except HTTPException:
        raise
    except ApiError as error:
        if error.status_code == 409:
            messages = {
                "insufficient_stock": "К сожалению, такого количества товара больше нет в наличии.",
                "listing_unavailable": "Этот товар больше недоступен. Обновите страницу магазина.",
                "seller_unavailable": "Магазин временно недоступен.",
                "shop_not_found": "Магазин не найден.",
            }
            raise HTTPException(status_code=409, detail=messages.get(str(error), "Не удалось оформить заказ. Обновите страницу и попробуйте снова."))
        logger.warning("Could not create seller order")
        raise HTTPException(status_code=503, detail="Не удалось оформить заказ. Попробуйте позже.")

    order = created.get("order") if isinstance(created, dict) else None
    created_business = created.get("business") if isinstance(created, dict) else None
    if not isinstance(order, dict) or not order.get("id"):
        raise HTTPException(status_code=503, detail="Заказ не удалось сохранить. Попробуйте ещё раз.")

    business_id = str(business["id"])
    total = str(order.get("total_amount") or "0")
    date_label = str(order.get("pickup_date") or "не выбрана")
    time_label = str(order.get("pickup_time") or "")
    fulfill_label = "Самовывоз" if fulfillment == "pickup" else "Доставка"
    owner_text = (
        "🛍 <b>Новый заказ в BookingOS</b>\n\n"
        f"Номер: <b>#{html.escape(str(order.get('id'))[:8])}</b>\n"
        f"Покупатель: <b>{html.escape(customer_name)}</b>\n"
        f"Телефон: {html.escape(customer_phone)}\n"
        f"Товар: <b>{html.escape(str(order.get('listing_title') or 'Товар'))}</b>\n"
        f"Количество: {quantity}\n"
        f"Сумма: <b>{html.escape(total)} ₽</b>\n"
        f"Получение: {fulfill_label}\n"
        f"Дата: {date_label}" + (f" · {time_label[:5]}" if time_label else "")
        + (f"\nКомментарий: {html.escape(comment)}" if comment else "")
        + "\n\nОткройте кабинет BookingOS, чтобы подтвердить или отклонить заказ."
    )
    owner_bot_notice = False
    try:
        bot_notice = await booking_api({
            "action": "send_business_bot_message",
            "business_id": business_id,
            "text": owner_text,
            "parse_mode": "HTML",
        })
        owner_bot_notice = isinstance(bot_notice, dict) and bool(bot_notice.get("sent"))
    except Exception:
        logger.warning("Could not notify seller through personal bot")

    try:
        recipients = await booking_api({"action": "notification_chat_ids", "business_id": business_id})
        recipients = list(recipients or [])
    except Exception:
        logger.warning("Could not load seller order notification recipients")
        recipients = []
    owner_chat_id = (created_business or {}).get("owner_chat_id")
    for recipient in sorted(set(int(value) for value in recipients if value)):
        if owner_bot_notice and owner_chat_id and int(recipient) == int(owner_chat_id):
            continue
        try:
            await telegram_call("sendMessage", {"chat_id": recipient, "text": owner_text, "parse_mode": "HTML"})
        except Exception:
            logger.warning("Could not notify seller about order %s", str(order.get("id"))[:8])

    try:
        await booking_api({
            "action": "send_business_bot_message",
            "business_id": business_id,
            "chat_id": int(user["id"]),
            "text": (
                "✅ <b>Ваш заказ принят!</b>\\n\\n"
                f"Магазин: <b>{html.escape(str(business.get('name') or ''))}</b>\\n"
                f"Товар: <b>{html.escape(str(order.get('listing_title') or ''))}</b>\\n"
                f"Количество: {quantity}\\n"
                f"Сумма: <b>{html.escape(total)} ₽</b>\\n"
                f"Заказ №<b>{html.escape(str(order.get('id'))[:8])}</b>"
            ),
            "parse_mode": "HTML",
        })
    except Exception:
        logger.info("Customer order receipt will be shown inside the Mini App")

    return {
        "ok": True,
        "order_id": str(order["id"]),
        "listing_title": str(order.get("listing_title") or ""),
        "quantity": quantity,
        "total_amount": total,
    }


@app.get("/api/meta")
async def api_meta(request: Request):
    user = await require_webapp_user(request)
    enforce_rate_limit("meta-ip", get_client_ip(request), 90, 60, "Слишком много запросов. Попробуйте позже.")
    enforce_rate_limit("meta-user", str(user["id"]), 120, 60, "Слишком много запросов. Попробуйте позже.")
    business = await resolve_webapp_business(request, user)
    tz = get_timezone(business.get("timezone"))
    settings = business.get("app_settings") if isinstance(business.get("app_settings"), dict) else {}
    result = {
        "business": {
            "id": business.get("id"),
            "public_slug": business.get("public_slug"),
            "account_type": business.get("account_type") or "business",
            "name": business.get("name") or "Наш бизнес",
            "welcome_text": business.get("welcome_text") or "",
            "app_settings": settings,
            "timezone": business.get("timezone") or "Europe/Berlin",
            "open_days": business.get("open_days") or [0, 1, 2, 3, 4, 5, 6],
            "time_slots": business.get("time_slots") or [],
            "days_ahead": int(business.get("days_ahead") or 14),
            "today": datetime.now(tz).date().isoformat(),
        },
    }
    if business.get("account_type") == "seller":
        shop = await booking_api({"action": "public_shop", "public_slug": str(business.get("public_slug") or "")})
        result["listings"] = shop.get("listings", []) if isinstance(shop, dict) else []
        result["services"] = []
    else:
        _, services = await get_business_and_services(str(business["id"]))
        result["services"] = services
        result["listings"] = []
    return result


@app.get("/api/availability")
async def api_availability(request: Request, booking_date: str):
    user = await require_webapp_user(request)
    enforce_rate_limit("availability-ip", get_client_ip(request), 120, 60, "Слишком много запросов. Попробуйте позже.")
    enforce_rate_limit("availability-user", str(user["id"]), 120, 60, "Слишком много запросов. Попробуйте позже.")
    business = await resolve_webapp_business(request, user)
    try:
        selected_date = date.fromisoformat(booking_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Некорректная дата.")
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
        "business_id": str(business["id"]),
        "booking_date": selected_date.isoformat(),
    })
    return {
        "times": business.get("time_slots") or [],
        "booked": booked or [],
        "closed": False,
    }


@app.post("/api/book")
async def api_book(request: Request):
    user = await require_webapp_user(request)
    enforce_rate_limit("book-ip", get_client_ip(request), 20, 60, "Слишком много попыток записи. Попробуйте позже.")
    enforce_rate_limit("book-user", str(user["id"]), 4, 300, "Слишком много записей за короткое время. Попробуйте позже.")
    body = await read_json_payload(request, 16384, "Некорректные данные формы.")

    business = await resolve_webapp_business(request, user, body.get("business_slug"))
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

    business_id = str(business["id"])
    _, services = await get_business_and_services(business_id)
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
        raise HTTPException(status_code=400, detail="В этот день бизнес не работает.")
    slots = [str(value)[:5] for value in (business.get("time_slots") or [])]
    if selected_time.strftime("%H:%M") not in slots:
        raise HTTPException(status_code=400, detail="Это время недоступно.")
    if selected_date == today and selected_time <= now.time().replace(tzinfo=None):
        raise HTTPException(status_code=400, detail="Это время уже прошло.")

    chat_id = int(user["id"])
    username = user.get("username")
    await booking_api({
        "action": "save_session",
        "business_id": business_id,
        "chat_id": chat_id,
        "service_id": service_id,
        "service_name": str(service.get("name", "")),
    })
    created = await booking_api({
        "action": "create_booking",
        "business_id": business_id,
        "chat_id": chat_id,
        "customer_name": customer_name,
        "customer_phone": customer_phone,
        "username": username,
        "booking_date": selected_date.isoformat(),
        "booking_time": selected_time.strftime("%H:%M"),
    })

    booking_id = created.get("booking_id") if isinstance(created, dict) else None
    service_name = str(service.get("name", "Услуга"))
    business_name = str(business.get("name") or "Компания")
    date_label = selected_date.strftime("%d.%m.%Y")
    time_label = selected_time.strftime("%H:%M")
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
    owner_bot_notice = False
    try:
        bot_notice = await booking_api({
            "action": "send_business_bot_message",
            "business_id": business_id,
            "text": owner_text,
            "parse_mode": "HTML",
        })
        owner_bot_notice = isinstance(bot_notice, dict) and bool(bot_notice.get("sent"))
    except Exception:
        logger.warning("Could not notify business through personal bot")

    try:
        recipients = await booking_api({"action": "notification_chat_ids", "business_id": business_id})
        recipients = list(recipients or [])
    except Exception:
        logger.exception("Could not load Telegram recipients for business=%s", business_id)
        recipients = []
    if business.get("owner_chat_id"):
        recipients.append(int(business["owner_chat_id"]))
    for recipient in sorted(set(int(value) for value in recipients if value)):
        if owner_bot_notice and business.get("owner_chat_id") and int(recipient) == int(business["owner_chat_id"]):
            continue
        try:
            await telegram_call("sendMessage", {
                "chat_id": recipient, "text": owner_text, "parse_mode": "HTML",
            })
        except Exception:
            logger.warning("Could not notify business owner; booking_id=%s", booking_id)

    customer_confirmation = (
        "✅ <b>Вы записаны!</b>\\n\\n"
        f"Компания: {html.escape(business_name)}\\n"
        f"Услуга: {html.escape(service_name)}\\n"
        f"Дата: {date_label}\\n"
        f"Время: {time_label}\\n"
        f"Номер заявки: <b>#{html.escape(str(booking_id or '—'))}</b>"
    )
    try:
        customer_notice = await booking_api({
            "action": "send_business_bot_message",
            "business_id": business_id,
            "chat_id": chat_id,
            "text": customer_confirmation,
            "parse_mode": "HTML",
        })
        if not isinstance(customer_notice, dict) or not customer_notice.get("sent"):
            raise ApiError("customer_personal_bot_not_available", 503)
    except Exception:
        try:
            await telegram_call("sendMessage", {"chat_id": chat_id, "text": customer_confirmation, "parse_mode": "HTML"})
        except Exception:
            logger.warning("Booking saved; could not send confirmation to customer")

    logger.info("Booking created: id=%s business=%s date=%s time=%s", booking_id, business_id, booking_date, booking_time)
    return {
        "ok": True,
        "booking_id": booking_id,
        "business_name": business_name,
        "service_name": service_name,
        "booking_date": date_label,
        "booking_time": time_label,
    }


@app.exception_handler(ApiError)
                    "✅ <b>Вы записаны!</b>\n\n"
                    f"Компания: {html.escape(business_name)}\n"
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

    logger.info("Booking created: id=%s business=%s date=%s time=%s", booking_id, business_id, booking_date, booking_time)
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
