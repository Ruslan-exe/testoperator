"""
Комиссия и долг за оплату по QR. Вся математика — здесь, в одном месте.

Простыми словами:
  1. Мы платим за человека сумму S (сумму его позиций, которую он подтвердил).
  2. Сразу добавляется комиссия: 4% от S, но не меньше 5 000 и не больше 10 000 сум.
  3. Отсчёт начинается, когда оператор нажал «Оплатил».
     За каждые ПОЛНЫЕ сутки (24 часа), пока человек не вернул деньги,
     добавляется ещё 0,5% от S (простой процент, всегда от S, а не от долга).
  4. Долг = S + комиссия + (полных суток) × 0,5% × S

Пример: S = 200 000 сум
  комиссия = 4% = 8 000           -> вернуть в первые 24 часа: 208 000
  каждые сутки = 0,5% = 1 000     -> через 3 полных суток:    211 000

Проценты и лимиты можно поменять в .env (см. config.py), код трогать не нужно.
"""
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from config import QR_FEE_PERCENT, QR_FEE_MIN, QR_FEE_MAX, QR_DAILY_PERCENT


def _round_sum(x: Decimal) -> int:
    """Округляем до целых сум (как в жизни: тийинов нет)."""
    return int(Decimal(x).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def calc_fee(amount) -> int:
    """Разовая комиссия: 4% от суммы, но в коридоре 5 000 … 10 000."""
    raw = Decimal(str(amount)) * Decimal(str(QR_FEE_PERCENT)) / 100
    fee = _round_sum(raw)
    return max(int(QR_FEE_MIN), min(int(QR_FEE_MAX), fee))


def calc_daily(amount) -> int:
    """Сколько добавляется за каждые полные сутки просрочки."""
    return _round_sum(Decimal(str(amount)) * Decimal(str(QR_DAILY_PERCENT)) / 100)


def full_days(since: datetime | None, now: datetime | None = None) -> int:
    """Сколько полных суток (по 24 часа) прошло с момента оплаты оператором."""
    if not since:
        return 0
    now = now or datetime.utcnow()
    return max(0, int((now - since).total_seconds() // 86400))


def debt_breakdown(amount, paid_at: datetime | None, now: datetime | None = None) -> dict:
    """Полный расклад долга на текущий момент."""
    amount = int(round(float(amount)))
    fee = calc_fee(amount)
    daily = calc_daily(amount)
    days = full_days(paid_at, now)
    interest = days * daily
    return {
        "amount": amount,        # сколько мы заплатили за человека
        "fee": fee,              # разовая комиссия
        "daily": daily,          # +за каждые сутки
        "days": days,            # сколько полных суток прошло
        "interest": interest,    # набежало за дни
        "total": amount + fee + interest,  # сколько вернуть сейчас
    }
