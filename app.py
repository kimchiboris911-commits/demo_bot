import os
import json
import hmac
import html
import hashlib
import logging
import re
import secrets
import asyncio
import io
from threading import Lock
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
WEBAPP_URL = PUBLIC_URL + "/app"
OWNER_APP_URL = PUBLIC_URL + "/owner"
ACTIVATION_GUIDE_URL = PUBLIC_URL + "/activation-guide"
PAYMENT_CARD_NUMBER = os.getenv("PAYMENT_CARD_NUMBER", "").strip()
PAYMENT_CARD_HOLDER = os.getenv("PAYMENT_CARD_HOLDER", "").strip()
PAYMENT_CARD_DIGITS = re.sub(r"\D", "", PAYMENT_CARD_NUMBER)
try:
    import numpy as np
    from PIL import Image, ImageOps, ImageEnhance, ImageDraw, ImageFont
    from rapidocr import EngineType, ModelType, OCRVersion, RapidOCR
except Exception:
    np = None
    Image = ImageOps = ImageEnhance = ImageDraw = ImageFont = None
    EngineType = ModelType = OCRVersion = RapidOCR = None

_OCR_ENGINE = None
_OCR_ENGINE_LOCK = Lock()

def _get_ocr_engine():
    global _OCR_ENGINE
    if _OCR_ENGINE is not None:
        return _OCR_ENGINE
    if RapidOCR is None:
        raise RuntimeError("RapidOCR dependencies are unavailable")
    with _OCR_ENGINE_LOCK:
        if _OCR_ENGINE is None:
            _OCR_ENGINE = RapidOCR(params={
                "Det.engine_type": EngineType.ONNXRUNTIME,
                "Det.lang_type": "multi",
                "Det.model_type": ModelType.TINY,
                "Det.ocr_version": OCRVersion.PPOCRV6,
                "Rec.engine_type": EngineType.ONNXRUNTIME,
                "Rec.lang_type": "cyrillic",
                "Rec.model_type": ModelType.MOBILE,
                "Rec.ocr_version": OCRVersion.PPOCRV5,
            })
    return _OCR_ENGINE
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
    if not raw or not BOT_TOKEN or len(raw) > 8192:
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
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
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
            "✅ <b>Оплата проверена!</b>\n\n"
            f"Компания: <b>{html.escape(clean_name)}</b>\n"
            f"Тариф: <b>{html.escape(OWNER_PLANS.get(plan_code, {}).get('title', plan_code))}</b>\n\n"
            f"Ваш одноразовый код активации:\n<code>{code}</code>\n\n"
            "Откройте сайт BookingOS, вставьте код в поле «Одноразовый код» и нажмите "
            "«Создать и открыть кабинет».\n\n"
            f"Код действует 10 минут и используется один раз.\n"
            f"📘 <a href=\"{ACTIVATION_GUIDE_URL}\">Посмотреть, куда вводить код</a>\n"
            "Срок тарифа начнётся только после активации кода на сайте."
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
            "Это платформа для онлайн-записи клиентов и управления бизнесом. "
            "Клиенты записываются по персональной ссылке, а владелец получает заявки, "
            "уведомления и инструменты управления услугами и расписанием.\n\n"
            "Если вы пришли записаться, откройте ссылку от своего бизнеса. "
            "Чтобы подключить BookingOS для своей компании, нажмите /cabinet."
        ),
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": [[{"text": "🏢 Создать кабинет BookingOS", "callback_data": "cabinet:start"}]]},
    })


async def send_owner_intro(chat_id: int, telegram_user_id: int, username: str | None):
    status = await booking_api({"action": "check_business_for_telegram", "telegram_user_id": int(telegram_user_id)})
    if isinstance(status, dict) and status.get("exists"):
        business = status.get("business") or {}
        expires = business.get("license_expires_at")
        expiry_text = ""
        if expires:
            try:
                expiry_text = datetime.fromisoformat(str(expires).replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%d.%m.%Y")
            except Exception:
                expiry_text = str(expires)
        state_text = (
            "Тариф действует до <b>" + html.escape(expiry_text) + "</b>."
            if expiry_text and business.get("license_status") == "active"
            else "Срок тарифа закончился. Продлите доступ, чтобы снова принимать записи."
        )
        await telegram_call("sendMessage", {
            "chat_id": int(chat_id),
            "text": (
                "У вас уже есть кабинет BookingOS: <b>" + html.escape(str(business.get("name") or "Ваш бизнес")) +
                "</b>.\n" + state_text + "\n\n"
                "Можно продлить тариф — бизнес и персональная ссылка сохранятся."
            ),
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": [
                [{"text": "🔄 Продлить тариф", "web_app": {"url": OWNER_APP_URL}}],
                [{"text": "🌐 Открыть BookingOS", "url": PUBLIC_URL}],
            ]},
        })
        return
    await booking_api({"action": "start_owner_draft", "telegram_user_id": int(telegram_user_id),
                       "chat_id": int(chat_id), "telegram_username": username})
    await telegram_call("sendMessage", {
        "chat_id": int(chat_id),
        "text": (
            "✅ <b>Ваша заявка на подключение BookingOS принята!</b>\n\n"
            "<b>Что вы получите:</b>\n"
            "• персональную ссылку для онлайн-записи клиентов;\n"
            "• уведомления о новых записях в Telegram;\n"
            "• кабинет с заявками и базой клиентов;\n"
            "• управление услугами, расписанием и настройками.\n\n"
            f'Сначала посмотрите <a href="{PUBLIC_URL}/demo">демонстрацию BookingOS</a>.\n'
            "Когда будете готовы, продолжите оформление: выберите тариф, оплатите переводом "
            "и отправьте чек боту. После проверки он автоматически выдаст код активации."
        ),
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": [
            [{"text": "Я понял, продолжить", "web_app": {"url": OWNER_APP_URL}}],
            [{"text": "🎬 Посмотреть демо", "url": PUBLIC_URL + "/demo"}],
        ]},
    })


def _amount_candidates(ocr_text: str) -> set[int]:
    result: set[int] = set()
    pattern = r"(?<!\d)(?:\d{1,3}(?:[\s\u00a0.]\d{3})+|\d{4,5})(?:[,.]\d{2})?(?!\d)"
    for raw in re.findall(pattern, ocr_text):
        digits = re.sub(r"\D", "", raw)
        if len(digits) > 4 and digits.endswith("00"):
            digits = digits[:-2]
        if digits.isdigit():
            result.add(int(digits))
    return result


def verify_receipt_image(image_bytes: bytes, expected_amount: int, card_last4: str) -> dict:
    if RapidOCR is None or Image is None or np is None:
        return {"ok": False, "reason": "ocr_unavailable"}
    try:
        with Image.open(io.BytesIO(image_bytes)) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            image.thumbnail((2200, 2200))
            image = ImageEnhance.Contrast(image).enhance(1.35)
            # RapidOCR expects an OpenCV-style BGR array.
            image_array = np.asarray(image)[:, :, ::-1].copy()
        result = _get_ocr_engine()(image_array)
        raw_texts = getattr(result, "txts", None)
        raw_boxes = getattr(result, "boxes", None)
        raw_scores = getattr(result, "scores", None)
        # RapidOCR returns boxes as a NumPy array; never truth-test arrays.
        texts = list(raw_texts) if raw_texts is not None else []
        boxes = list(raw_boxes) if raw_boxes is not None else []
        scores = list(raw_scores) if raw_scores is not None else []
        if scores:
            accepted = [
                (box, str(text))
                for box, text, score in zip(boxes, texts, scores)
                if float(score) >= 0.35
            ]
        else:
            accepted = list(zip(boxes, [str(value) for value in texts]))
        if accepted and boxes:
            def vertical_position(item):
                box = np.asarray(item[0], dtype=float)
                return float(box[:, 1].mean()) if box.ndim == 2 and box.shape[1] >= 2 else 0.0
            accepted.sort(key=vertical_position)
            lines = [text for _, text in accepted]
        else:
            lines = [str(value) for value in texts]
        ocr_text = "\n".join(lines)
    except Exception:
        # Keep the receipt contents out of logs; traceback identifies the failing code path.
        logger.exception("Receipt OCR failed closed")
        return {"ok": False, "reason": "ocr_error"}

    if not ocr_text.strip():
        return {"ok": False, "reason": "unreadable"}
    amount_context = []
    for i, line in enumerate(lines):
        if re.search(r"сумм|итого|перевед|зачисл|получено|оплат|amount|total|payment|transfer", line, re.I):
            amount_context.extend(lines[max(0, i - 1):i + 4])
    amount_source = "\n".join(amount_context) if amount_context else ocr_text
    amount_ok = int(expected_amount) in _amount_candidates(amount_source)
    recipient_context = []
    for i, line in enumerate(lines):
        if re.search(r"получ|зачисл|на\s+карт|перевод|recipient|receiver|to\s+card|card\s+number|кому", line, re.I):
            if not re.search(r"отправ|payer|sender|from\s+card|списан", line, re.I):
                recipient_context.extend(lines[i:i + 4])
    recipient_digits = re.sub(r"\D", "", " ".join(recipient_context))
    card_ok = bool(card_last4 and card_last4 in recipient_digits)
    return {
        "ok": amount_ok and card_ok,
        "reason": "ok" if amount_ok and card_ok else ("amount_mismatch" if not amount_ok else "recipient_mismatch"),
        "amount": int(expected_amount) if amount_ok else None,
        "recipient_last4": card_last4 if card_ok else None,
    }

async def download_telegram_file(file_id: str) -> bytes:
    info = await telegram_call("getFile", {"file_id": file_id})
    file_path = (info or {}).get("file_path")
    if not file_path:
        raise ApiError("Telegram file path missing")
    response = await HTTP.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}", timeout=20.0)
    response.raise_for_status()
    if len(response.content) > 8 * 1024 * 1024:
        raise ApiError("receipt_too_large")
    return response.content


async def process_receipt_message(message: dict, chat_id: int, telegram_user_id: int, username: str | None):
    order = await booking_api({"action": "get_pending_payment_order", "telegram_user_id": int(telegram_user_id)})
    if not isinstance(order, dict) or not order.get("id"):
        await send_plain_message(chat_id, "Не нашёл активный заказ на оплату. Нажмите /cabinet и выберите тариф.")
        return

    # If OCR already approved this order but code delivery failed, resume without
    # asking the user to upload or re-check the receipt.
    if order.get("status") == "approved":
        approved = order
    else:
        photo = message.get("photo") or []
        document = message.get("document") or {}
        file_id = photo[-1].get("file_id") if photo else document.get("file_id")
        unique_id = photo[-1].get("file_unique_id") if photo else document.get("file_unique_id")
        if document and not str(document.get("mime_type") or "").startswith("image/"):
            file_id = None
        if not file_id or not unique_id:
            await send_plain_message(chat_id, "Отправьте чек как фотографию или изображение.")
            return
        try:
            image_bytes = await download_telegram_file(str(file_id))
        except Exception:
            logger.exception("Could not download receipt image")
            await send_plain_message(chat_id, "Не получилось загрузить чек. Отправьте изображение ещё раз.")
            return
        check = await asyncio.to_thread(
            verify_receipt_image,
            image_bytes,
            int(order.get("amount_rub") or 0),
            PAYMENT_CARD_DIGITS[-4:] if len(PAYMENT_CARD_DIGITS) >= 4 else "",
        )
        if check.get("reason") == "ocr_unavailable":
            await send_plain_message(chat_id, "На сервере пока не доступны компоненты распознавания чеков. Код не выдан.")
            return
        if check.get("reason") == "ocr_error":
            await send_plain_message(chat_id, "Не удалось запустить распознавание чека. Код не выдан. Отправьте более чёткий скриншот немного позже.")
            return
        if not check.get("ok"):
            message_text = (
                "Сумма в чеке не совпала с выбранным тарифом. Проверьте сумму и отправьте чёткий скриншот."
                if check.get("reason") == "amount_mismatch"
                else "Не удалось подтвердить цифры карты получателя. Отправьте полный чек, где виден получатель."
                if check.get("reason") == "recipient_mismatch"
                else "Чек плохо читается. Отправьте скриншот целиком, без обрезки."
            )
            await send_plain_message(chat_id, message_text)
            return
        try:
            approved = await booking_api({
                "action": "approve_payment_order",
                "telegram_user_id": int(telegram_user_id),
                "payment_order_id": str(order["id"]),
                "receipt_file_unique_id": str(unique_id),
                "receipt_sha256": hashlib.sha256(image_bytes).hexdigest(),
                "receipt_amount": int(check["amount"]),
                "recipient_last4": str(check["recipient_last4"]),
            })
        except ApiError as error:
            if error.status_code == 409:
                await send_plain_message(chat_id, "Этот чек уже использован или заказ истёк. Проверьте заказ через /cabinet.")
                return
            raise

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
        str(order.get("business_name") or "Мой бизнес"),
        str(approved.get("id") or order["id"]),
        str(order.get("plan_code") or ""),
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
            "allowed_updates": ["message", "callback_query"],
            "drop_pending_updates": False,
            "secret_token": WEBHOOK_SECRET,
            "max_connections": 10,
        }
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
    if request.url.path in {"/", "/dashboard", "/app", "/demo", "/owner", "/activation-guide"}:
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
        "receipt_ocr_available": bool(RapidOCR and EngineType and ModelType and OCRVersion and Image and np),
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


@app.post("/api/owner/status")
async def api_owner_status(request: Request):
    user = require_webapp_user(request)
    try:
        current = await booking_api({"action": "check_business_for_telegram", "telegram_user_id": int(user["id"])})
    except ApiError:
        raise HTTPException(status_code=503, detail="Не удалось проверить статус кабинета.")
    if not isinstance(current, dict) or not current.get("exists"):
        return {"exists": False}
    business = current.get("business") or {}
    return {
        "exists": True,
        "business": {
            "name": business.get("name"),
            "license_status": business.get("license_status"),
            "license_plan": business.get("license_plan"),
            "license_expires_at": business.get("license_expires_at"),
        },
    }


@app.post("/api/owner/order")
async def api_owner_create_order(request: Request):
    user = require_webapp_user(request)
    enforce_rate_limit("owner-order-ip", get_client_ip(request), 6, 300, "Слишком много попыток. Попробуйте позже.")
    if not PAYMENT_CARD_DIGITS or len(PAYMENT_CARD_DIGITS) < 13:
        raise HTTPException(status_code=503, detail="Реквизиты оплаты пока не настроены.")
    payload = await read_json_payload(request, 8192, "Некорректные данные заказа.")
    plan_code = str(payload.get("plan_code", "") if isinstance(payload, dict) else "")
    requested_name = " ".join(str(payload.get("business_name", "") if isinstance(payload, dict) else "").split()).strip()
    if plan_code not in OWNER_PLANS:
        raise HTTPException(status_code=400, detail="Выберите один из доступных тарифов.")
    try:
        current = await booking_api({"action": "check_business_for_telegram", "telegram_user_id": int(user["id"])})
        existing_business = current.get("business") if isinstance(current, dict) and current.get("exists") else None
        business_name = str(existing_business.get("name") if existing_business else requested_name).strip()
        if len(business_name) < 2 or len(business_name) > 120:
            raise HTTPException(status_code=400, detail="Введите название бизнеса (от 2 до 120 символов).")
        order = await booking_api({
            "action": "create_payment_order",
            "telegram_user_id": int(user["id"]),
            "chat_id": int(user["id"]),
            "telegram_username": user.get("username"),
            "business_name": business_name,
            "plan_code": plan_code,
        })
    except ApiError as error:
        if error.status_code == 409:
            raise HTTPException(status_code=409, detail="У вас уже есть неоплаченный заказ или другая активная заявка. Завершите её через /cabinet.")
        raise HTTPException(status_code=503, detail="Не удалось создать заказ. Попробуйте ещё раз.")
    amount = OWNER_PLANS[plan_code]["amount"]
    card_display = " ".join(PAYMENT_CARD_DIGITS[i:i+4] for i in range(0, len(PAYMENT_CARD_DIGITS), 4))
    try:
        await telegram_call("sendMessage", {
            "chat_id": int(user["id"]), "parse_mode": "HTML",
            "text": ("💳 <b>Заказ BookingOS создан</b>\n\n"
                     f"Тариф: <b>{html.escape(OWNER_PLANS[plan_code]['title'])}</b>\n"
                     f"Сумма: <b>{amount:,} ₽</b>\n"
                     "💳 <b>Переведите эту сумму на указанную ниже карту СберБанка:</b>\n"
                     f"<code>{html.escape(card_display)}</code>\n\n"
                     "🔒 <b>Почему переводом?</b> Оплата проходит напрямую через приложение вашего банка. Вам не нужно вводить данные своей карты на сайте BookingOS или передавать их нам. Никому не сообщайте PIN, CVV и коды из SMS.\n\n"
                     "После перевода отправьте скриншот чека в этот чат одним изображением. "
                     "После получения чека мы проверим перевод и в течение 1 часа подключим BookingOS. "
                     "Вы получите код активации и доступ к личному кабинету."),
        })
    except Exception:
        logger.warning("Could not send payment instructions to Telegram user")
    return {"order_id": order.get("id") if isinstance(order, dict) else None,
            "amount_rub": amount, "plan_code": plan_code, "plan_title": OWNER_PLANS[plan_code]["title"],
            "card_number": card_display, "card_holder": PAYMENT_CARD_HOLDER,
            "bot_url": "https://t.me/" + BOT_USERNAME}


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


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    if not WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Webhook security is not configured")
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(supplied, WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Forbidden")
    update = await read_json_payload(request, 262144, "Invalid JSON")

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


def require_webapp_user(request: Request) -> dict:
    raw = request.headers.get("X-Telegram-Init-Data", "")
    return validate_init_data(raw)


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


@app.get("/api/meta")
async def api_meta(request: Request):
    user = require_webapp_user(request)
    enforce_rate_limit("meta-ip", get_client_ip(request), 90, 60, "Слишком много запросов. Попробуйте позже.")
    enforce_rate_limit("meta-user", str(user["id"]), 120, 60, "Слишком много запросов. Попробуйте позже.")
    business = await resolve_webapp_business(request, user)
    _, services = await get_business_and_services(str(business["id"]))
    tz = get_timezone(business.get("timezone"))
    return {
        "business": {
            "id": business.get("id"),
            "public_slug": business.get("public_slug"),
            "name": business.get("name") or "Наш бизнес",
            "welcome_text": business.get("welcome_text") or "",
            "timezone": business.get("timezone") or "Europe/Berlin",
            "open_days": business.get("open_days") or [0, 1, 2, 3, 4, 5, 6],
            "time_slots": business.get("time_slots") or [],
            "days_ahead": int(business.get("days_ahead") or 14),
            "today": datetime.now(tz).date().isoformat(),
        },
        "services": services,
    }


@app.get("/api/availability")
async def api_availability(request: Request, booking_date: str):
    user = require_webapp_user(request)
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
    user = require_webapp_user(request)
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
    try:
        recipients = await booking_api({"action": "notification_chat_ids", "business_id": business_id})
        recipients = list(recipients or [])
    except Exception:
        logger.exception("Could not load Telegram recipients for business=%s", business_id)
        recipients = []
    if business.get("owner_chat_id"):
        recipients.append(int(business["owner_chat_id"]))
    for recipient in sorted(set(int(value) for value in recipients if value)):
        try:
            await telegram_call("sendMessage", {
                "chat_id": recipient, "text": owner_text, "parse_mode": "HTML",
            })
        except Exception:
            logger.warning("Could not notify business owner; booking_id=%s", booking_id)

    try:
        await telegram_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": (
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
