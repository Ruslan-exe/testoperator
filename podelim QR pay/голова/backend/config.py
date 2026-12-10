"""
Конфигурация проекта. Все секреты берутся из переменных окружения (.env).
Ничего не хардкодим — это единственное место, куда смотрят остальные модули.
"""
import os
from dotenv import load_dotenv

load_dotenv()

# Токен Telegram-бота, выданный @BotFather
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

# Публичный HTTPS-адрес, где будет открываться Mini App (frontend/index.html).
# Telegram НЕ откроет Mini App по http:// или по localhost — нужен реальный HTTPS-домен
# (см. README: варианты — Railway/Render/VPS + Caddy, либо ngrok для теста).
MINI_APP_URL = os.getenv("MINI_APP_URL", "https://example.com")

# Ключ провайдера vision-модели для распознавания чеков.
# Клиент — OpenAI-совместимый, но провайдер можно подставить любой, у кого
# есть OpenAI-совместимый endpoint. По умолчанию рекомендуем БЕСПЛАТНЫЙ
# Google Gemini (см. README "Бесплатное распознавание чеков" — там же риск
# по доступности из Узбекистана и запасные варианты, если этот не подойдёт):
#   OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
#   VISION_MODEL=gemini-2.5-flash
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL") or None  # None -> официальный endpoint OpenAI
# Для новых ключей Google (формат "AQ.") доступны модели поколения 3.x:
#   gemini-3.1-pro-preview — точнее (рекомендуется для сложных чеков)
#   старые gemini-2.5-* для новых аккаунтов отключены (API вернёт 404)
VISION_MODEL = os.getenv("VISION_MODEL", "gemini-3.1-pro-preview")

# База данных.
#   По умолчанию — SQLite-файл рядом с кодом: годится ТОЛЬКО для локальной
#   разработки. На бесплатном Render диск стирается при каждом деплое/рестарте —
#   данные пользователей ПРОПАДУТ.
#   Для прода задай DATABASE_URL на бесплатный Postgres (Neon.tech / Supabase),
#   см. README, раздел "База данных". Код менять не нужно — только эту переменную.
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./podelim.db")
# Neon/Heroku выдают строки вида postgres:// — SQLAlchemy 2.x требует postgresql://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# Валюта по умолчанию, если модель не смогла её распознать
DEFAULT_CURRENCY = os.getenv("DEFAULT_CURRENCY", "UZS")

# --- Telegram webhook (для бесплатного хостинга без второго процесса) ---
# Бесплатные хостинги (Render free tier и подобные) дают только ОДИН процесс.
# Обычный long-polling бот (отдельный процесс python bot.py) там не проживёт
# постоянно. Поэтому на проде бот принимает сообщения через вебхук —
# то есть Telegram сам стучится в наш веб-сервис, второй процесс не нужен.
# Локально для разработки удобнее polling (см. bot.py) — переключается этим флагом.
USE_WEBHOOK = os.getenv("USE_WEBHOOK", "false").lower() == "true"
# Публичный адрес BACKEND (не путать с MINI_APP_URL — это адрес API, не фронтенда)
PUBLIC_BACKEND_URL = os.getenv("PUBLIC_BACKEND_URL", "")
# Случайная строка в пути вебхука, чтобы посторонний не мог слать боту "чужие" апдейты.
# Сгенерировать: python3 -c "import secrets; print(secrets.token_urlsafe(24))"
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "change-me")

# ============================================================
#  Оплата по QR + операторский бот
# ============================================================
# Второй бот — операторский (только для тебя). Токен — тоже от @BotFather.
OPERATOR_BOT_TOKEN = os.getenv("OPERATOR_BOT_TOKEN", "")
# Кто может пользоваться операторским ботом: Telegram ID через запятую.
# Свой ID узнаешь, написав /start операторскому боту — он его покажет.
OPERATOR_IDS = {
    int(x) for x in os.getenv("OPERATOR_IDS", "").replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()
}

# Комиссия: QR_FEE_PERCENT % от суммы, но не меньше QR_FEE_MIN и не больше QR_FEE_MAX (сум)
QR_FEE_PERCENT = float(os.getenv("QR_FEE_PERCENT", "4"))
QR_FEE_MIN = int(os.getenv("QR_FEE_MIN", "5000"))
QR_FEE_MAX = int(os.getenv("QR_FEE_MAX", "10000"))
# Сколько % от суммы добавляется за каждые полные сутки, пока долг не вернули
QR_DAILY_PERCENT = float(os.getenv("QR_DAILY_PERCENT", "0.5"))
# Куда человеку возвращать деньги (номер карты/телефон и т.п.) — покажем
# ему после оплаты. Можно оставить пустым.
QR_PAYBACK_INFO = os.getenv("QR_PAYBACK_INFO", "")
