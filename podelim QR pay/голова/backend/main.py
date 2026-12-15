"""
FastAPI backend для Mini App "Tolash".

Эндпоинты:
  POST /api/bills                  -> создать счёт из фото (OCR)
  GET  /api/bills/{id}             -> текущее состояние счёта (позиции, кто что забрал)
  POST /api/bills/{id}/claims      -> пользователь отмечает "это моё" на позиции
  DELETE /api/bills/{id}/claims/{item_id} -> снять свою долю с позиции
  GET  /api/bills/{id}/split       -> итоговый расчёт "кто сколько должен"

Авторизация — через заголовок X-Telegram-Init-Data (это initData из
Telegram.WebApp), проверяется в telegram_auth.validate_init_data.
"""
import html
from decimal import Decimal
from datetime import datetime, timedelta
from collections import defaultdict

from pydantic import BaseModel
from fastapi import FastAPI, Depends, HTTPException, Header, UploadFile, File, Form, Request, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from sqlalchemy.orm import Session, selectinload
from aiogram.types import Update

from sqlalchemy import func, or_, and_

from database import get_db, init_db
from models import User, Bill, Item, Participant, ItemShare, Friendship, QrPayment, QrDebt, QrGroup, QrGroupMember
from ocr import parse_receipt
from splitter import compute_split
from telegram_auth import validate_init_data
from config import USE_WEBHOOK, PUBLIC_BACKEND_URL, WEBHOOK_SECRET, QR_PAYBACK_INFO
from bot import bot as tg_bot, dp as tg_dp
from operator_bot import op_bot, op_dp, send_new_request, notify_user, money
from fees import debt_breakdown, calc_fee, calc_daily

app = FastAPI(title="Tolash API")

# CORS открыт широко, т.к. Mini App может быть захостен отдельно от API —
# для MVP это ок, для прода лучше сузить до конкретного домена.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Сжатие ответов — списки счетов на медленном мобильном интернете
# приезжают в несколько раз быстрее.
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.on_event("startup")
async def _startup():
    init_db()
    if USE_WEBHOOK:
        if not PUBLIC_BACKEND_URL:
            raise RuntimeError(
                "USE_WEBHOOK=true, но PUBLIC_BACKEND_URL не задан в .env — "
                "без него бот не знает, куда Telegram должен слать обновления."
            )
        await tg_bot.set_webhook(f"{PUBLIC_BACKEND_URL}/webhook/{WEBHOOK_SECRET}")
        if op_bot is not None:
            await op_bot.set_webhook(f"{PUBLIC_BACKEND_URL}/webhook-op/{WEBHOOK_SECRET}")


@app.post(f"/webhook/{WEBHOOK_SECRET}")
async def telegram_webhook(request: Request):
    """Сюда Telegram присылает каждое сообщение боту, если USE_WEBHOOK=true.
    Секретный кусок URL (WEBHOOK_SECRET) — простая защита от того, чтобы
    кто-то посторонний слал сюда поддельные апдейты."""
    payload = await request.json()
    update = Update.model_validate(payload)
    await tg_dp.feed_update(tg_bot, update)
    return {"ok": True}


@app.post(f"/webhook-op/{WEBHOOK_SECRET}")
async def operator_webhook(request: Request):
    """То же самое для операторского бота."""
    if op_bot is None:
        return {"ok": False}
    update = Update.model_validate(await request.json())
    await op_dp.feed_update(op_bot, update)
    return {"ok": True}


@app.get("/api/ping")
def ping():
    """Максимально лёгкий эндпоинт: им фронтенд будит 'уснувший' бесплатный
    Render при открытии приложения, и его же можно дёргать внешним
    пинговалкой (UptimeRobot и т.п.), чтобы сервер вообще не засыпал."""
    return {"ok": True}


@app.get("/api/health")
def health(ocr_test: int = 0, models: int = 0):
    """Диагностика конфигурации (без секретов). /api/health?ocr_test=1 —
    делает реальный тестовый вызов vision-модели и показывает ошибку, если есть."""
    from config import OPENAI_API_KEY, OPENAI_BASE_URL, VISION_MODEL, DATABASE_URL

    info = {
        "ocr_key_set": bool(OPENAI_API_KEY),
        "ocr_key_prefix": (OPENAI_API_KEY[:6] + "…") if OPENAI_API_KEY else None,
        "ocr_base_url": OPENAI_BASE_URL or "⚠️ НЕ ЗАДАН → запросы идут в api.openai.com, а не в Gemini!",
        "vision_model": VISION_MODEL,
        "db": "postgres ✅" if DATABASE_URL.startswith("postgres") else "sqlite ⚠️ (данные сотрутся при рестарте)",
    }
    from ocr import _use_native_google
    info["ocr_route"] = (
        "нативный Gemini API ✅ (ключ AQ.)" if _use_native_google()
        else "OpenAI-совместимый endpoint"
    )
    if ocr_test:
        try:
            from ocr import ping_model
            info["ocr_test"] = "OK ✅: " + (ping_model() or "")[:60]
        except Exception as e:
            info["ocr_test"] = f"ОШИБКА ❌ {type(e).__name__}: {str(e)[:400]}"
    if models:
        try:
            from ocr import list_models
            info["available_models"] = list_models()
        except Exception as e:
            info["available_models"] = f"ОШИБКА ❌ {type(e).__name__}: {str(e)[:300]}"
    return info


def get_current_user(
    db: Session = Depends(get_db),
    x_telegram_init_data: str = Header(default=""),
) -> User:
    try:
        tg_user = validate_init_data(x_telegram_init_data)
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e))

    user = db.get(User, tg_user["id"])
    if not user:
        user = User(
            id=tg_user["id"],
            first_name=tg_user.get("first_name"),
            username=tg_user.get("username"),
        )
        db.add(user)
        db.commit()
    return user


def _serialize_bill(bill: Bill) -> dict:
    return {
        "id": bill.id,
        "title": bill.title,
        "currency": bill.currency,
        "subtotal": bill.subtotal,
        "tax": bill.tax,
        "service_fee": bill.service_fee,
        "total": bill.total,
        "status": bill.status,
        "creator_id": bill.creator_id,
        "items": [
            {
                "id": item.id,
                "name": item.name,
                "qty": item.qty,
                "unit_price": item.unit_price,
                "total_price": item.total_price,
                "shares": [
                    {"user_id": s.user_id, "weight": s.weight}
                    for s in item.shares
                ],
            }
            for item in bill.items
        ],
        "participants": [
            {
                "user_id": p.user_id,
                "name": p.display_name,
                "confirmed": bool(p.confirmed),
                "is_guest": (p.user_id or 0) < 0,  # гости без Telegram имеют отрицательные id
            }
            for p in bill.participants
        ],
    }


def _ensure_friends(db: Session, a: int, b: int):
    """Создать связь "друзья", если её ещё нет. Гости (id<0) не учитываются."""
    if not a or not b or a == b or a < 0 or b < 0:
        return
    exists = db.query(Friendship).filter(
        or_(
            and_(Friendship.user_id == a, Friendship.friend_id == b),
            and_(Friendship.user_id == b, Friendship.friend_id == a),
        )
    ).first()
    if not exists:
        db.add(Friendship(user_id=a, friend_id=b))


def _reset_confirmations(bill: Bill):
    """Антифрод: любое изменение позиций счёта сбрасывает подтверждения
    у ВСЕХ участников — каждый должен перепроверить и подтвердить заново."""
    for p in bill.participants:
        p.confirmed = False


def _reset_my_confirmation(bill: Bill, user_id: int):
    """Изменил свой выбор — твоё подтверждение больше не действует."""
    for p in bill.participants:
        if p.user_id == user_id:
            p.confirmed = False


@app.post("/api/bills")
def create_bill(
    photo: UploadFile = File(...),
    title: str = Form(default="Счёт"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    image_bytes = photo.file.read()
    try:
        parsed = parse_receipt(image_bytes)
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"Не удалось распознать чек: {e}")

    subtotal = parsed.get("subtotal")
    if subtotal is None:
        subtotal = sum(float(i.get("total_price") or 0) for i in parsed["items"])

    bill = Bill(
        creator_id=user.id,
        title=title,
        currency=parsed.get("currency", "UZS"),
        subtotal=subtotal,
        tax=parsed.get("tax") or 0,
        service_fee=parsed.get("service_fee") or 0,
        total=parsed.get("total") or subtotal,
        raw_ocr_json=str(parsed),
        status="splitting",
    )
    db.add(bill)
    db.flush()

    for i in parsed["items"]:
        db.add(Item(
            bill_id=bill.id,
            name=i.get("name", "Позиция"),
            qty=i.get("qty") or 1,
            unit_price=i.get("unit_price") or 0,
            total_price=i.get("total_price") or 0,
        ))

    db.add(Participant(bill_id=bill.id, user_id=user.id, display_name=user.first_name))
    db.commit()
    # После commit связи «протухают» — перечитываем счёт одним пакетом запросов
    return _serialize_bill(_get_bill_full(db, bill.id))


@app.get("/api/bills/{bill_id}")
def get_bill(bill_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    bill = _get_bill_full(db, bill_id)
    if not bill:
        raise HTTPException(status_code=404, detail="Счёт не найден")

    # Каждый, кто открыл счёт по ссылке, автоматически становится участником —
    # это MVP-упрощение, которое соответствует сценарию "все за одним столом".
    already = any(p.user_id == user.id for p in bill.participants)
    if not already:
        db.add(Participant(bill_id=bill.id, user_id=user.id, display_name=user.first_name))
        # Совместный счёт = автоматически друзья с создателем
        _ensure_friends(db, user.id, bill.creator_id)
        db.commit()
        bill = _get_bill_full(db, bill_id)

    return _serialize_bill(bill)


def _claim_target(bill: Bill, user: User, for_user_id: int | None) -> int:
    """Чью долю меняем. За себя — всегда можно; за другого — только если
    это ГОСТЬ (id<0) этого счёта: у гостя нет Telegram, за него отмечает
    компания. За других реальных пользователей отмечать нельзя (антифрод)."""
    if not for_user_id or for_user_id == user.id:
        return user.id
    is_guest_participant = any(
        p.user_id == for_user_id and (p.user_id or 0) < 0 for p in bill.participants
    )
    if not is_guest_participant:
        raise HTTPException(
            status_code=403,
            detail="Отмечать позиции можно только за себя или за гостя без Telegram",
        )
    return for_user_id


@app.post("/api/bills/{bill_id}/claims")
def claim_item(
    bill_id: int,
    item_id: int = Form(...),
    weight: float = Form(default=1.0),
    for_user_id: int | None = Form(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    item = db.get(Item, item_id)
    if not item or item.bill_id != bill_id:
        raise HTTPException(status_code=404, detail="Позиция не найдена")

    bill = db.get(Bill, bill_id)
    target_id = _claim_target(bill, user, for_user_id)

    existing = next((s for s in item.shares if s.user_id == target_id), None)
    if existing:
        existing.weight = weight
    else:
        db.add(ItemShare(item_id=item_id, user_id=target_id, weight=weight))
    if target_id == user.id:
        _reset_my_confirmation(bill, user.id)
    else:
        # Отметка за гостя меняет доли всех — все перепроверяют
        _reset_confirmations(bill)
    db.commit()
    # После commit связи «протухают» — перечитываем счёт одним пакетом запросов
    return _serialize_bill(_get_bill_full(db, bill.id))


@app.delete("/api/bills/{bill_id}/claims/{item_id}")
def unclaim_item(
    bill_id: int,
    item_id: int,
    for_user_id: int | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    item = db.get(Item, item_id)
    if not item or item.bill_id != bill_id:
        raise HTTPException(status_code=404, detail="Позиция не найдена")

    bill = db.get(Bill, bill_id)
    target_id = _claim_target(bill, user, for_user_id)

    existing = next((s for s in item.shares if s.user_id == target_id), None)
    if existing:
        db.delete(existing)
    if target_id == user.id:
        _reset_my_confirmation(bill, user.id)
    else:
        _reset_confirmations(bill)
    db.commit()
    # После commit связи «протухают» — перечитываем счёт одним пакетом запросов
    return _serialize_bill(_get_bill_full(db, bill.id))


@app.get("/api/bills/{bill_id}/split")
def get_split(bill_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    bill = _get_bill_full(db, bill_id)
    if not bill:
        raise HTTPException(status_code=404, detail="Счёт не найден")

    result = _bill_split(bill)

    names = {p.user_id: (p.display_name or str(p.user_id)) for p in bill.participants}
    # Гости (id<0) не подтверждают — у них нет Telegram
    confirmed = {p.user_id: bool(p.confirmed) for p in bill.participants if (p.user_id or 0) > 0}

    return {
        "currency": bill.currency,
        "total": bill.total,
        "fully_claimed": result["fully_claimed"],
        "unclaimed_amount": str(result["unclaimed_amount"]),
        "all_confirmed": all(confirmed.values()) if confirmed else False,
        "confirmed": [
            {"user_id": uid, "confirmed": c} for uid, c in confirmed.items()
        ],
        "per_user": [
            {"user_id": uid, "name": names.get(uid, str(uid)), "amount": str(amount)}
            for uid, amount in sorted(result["per_user"].items(), key=lambda kv: -float(kv[1]))
        ],
    }


# ============================================================
#  Новые эндпоинты: профиль, сводка трат, долги, ручные траты
# ============================================================

def _bill_split(bill: Bill) -> dict:
    """Пересчёт долей по счёту (без сериализации ответа).
    Неотмеченные позиции делятся поровну между всеми участниками."""
    items_with_shares = [
        (item.total_price, {s.user_id: s.weight for s in item.shares})
        for item in bill.items
    ]
    participant_ids = [p.user_id for p in bill.participants]
    return compute_split(
        bill, items_with_shares, bill.tax, bill.service_fee, bill.total,
        participant_ids=participant_ids,
    )


# Жадная загрузка связей счёта одним пакетом запросов. Без неё SQLAlchemy
# лениво догружает позиции/доли/участников по одному запросу на каждый счёт
# и каждую позицию (N+1) — на удалённом Postgres это и давало многосекундные
# задержки при открытии вкладок.
_BILL_EAGER = (
    selectinload(Bill.items).selectinload(Item.shares),
    selectinload(Bill.participants),
)


def _get_bill_full(db: Session, bill_id: int) -> Bill | None:
    return (
        db.query(Bill)
        .options(*_BILL_EAGER)
        .filter(Bill.id == bill_id)
        .first()
    )


def _my_bills(db: Session, user_id: int) -> list:
    """Все счета, где пользователь — участник (со всеми связями за ~4 запроса)."""
    bill_ids = [
        r[0] for r in db.query(Participant.bill_id).filter(Participant.user_id == user_id).all()
    ]
    if not bill_ids:
        return []
    return db.query(Bill).options(*_BILL_EAGER).filter(Bill.id.in_(bill_ids)).all()


PERIODS = {"day": 1, "week": 7, "month": 30, "all": None}


class ManualItem(BaseModel):
    name: str
    qty: float = 1.0
    unit_price: float = 0.0
    total_price: float = 0.0


class ManualBill(BaseModel):
    title: str = "Счёт"
    currency: str = "UZS"
    items: list[ManualItem] = []


class LangUpdate(BaseModel):
    lang: str  # ru | uz | en


@app.get("/api/me")
def get_me(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    bills = _my_bills(db, user.id)
    total_spent = Decimal("0")
    for b in bills:
        per_user = _bill_split(b)["per_user"]
        total_spent += per_user.get(user.id, Decimal("0"))
    friends_count = len(_friends_of(db, user.id))
    invited_count = db.query(func.count(User.id)).filter(User.referred_by == user.id).scalar() or 0
    return {
        "id": user.id,
        "first_name": user.first_name,
        "username": user.username,
        "phone": user.phone,
        "lang": user.lang or "ru",
        "bills_count": len(bills),
        "total_spent": str(total_spent),
        "friends_count": friends_count,
        "invited_count": invited_count,
    }


@app.get("/api/me/home")
def my_home(
    period: str = Query(default="month"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Всё для главного экрана одним запросом (вместо 4 отдельных round-trip)."""
    return {
        "summary": my_summary(period=period, db=db, user=user),
        "debts": my_debts(db=db, user=user),
        "bills": my_bills(db=db, user=user),
        "profile": get_me(db=db, user=user),
    }


@app.post("/api/me/lang")
def set_lang(payload: LangUpdate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    if payload.lang not in ("ru", "uz", "en"):
        raise HTTPException(status_code=422, detail="lang must be ru|uz|en")
    user.lang = payload.lang
    db.commit()
    return {"ok": True, "lang": user.lang}


@app.get("/api/me/bills")
def my_bills(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    bills = sorted(_my_bills(db, user.id), key=lambda b: b.created_at or datetime.utcnow(), reverse=True)
    out = []
    for b in bills:
        per_user = _bill_split(b)["per_user"]
        out.append({
            "id": b.id,
            "title": b.title,
            "currency": b.currency,
            "total": b.total,
            "my_share": str(per_user.get(user.id, Decimal("0"))),
            "participants": len(b.participants),
            "status": b.status,
            "is_creator": b.creator_id == user.id,
            "created_at": (b.created_at or datetime.utcnow()).isoformat(),
        })
    return out


@app.get("/api/me/summary")
def my_summary(
    period: str = Query(default="month"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    days = PERIODS.get(period, 30)
    since = datetime.utcnow() - timedelta(days=days) if days else None

    bills = _my_bills(db, user.id)
    total = Decimal("0")
    count = 0
    by_bill = []
    for b in bills:
        if since and (b.created_at or datetime.utcnow()) < since:
            continue
        per_user = _bill_split(b)["per_user"]
        share = per_user.get(user.id, Decimal("0"))
        if share > 0:
            total += share
            count += 1
            by_bill.append({
                "id": b.id, "title": b.title, "amount": str(share),
                "currency": b.currency,
                "created_at": (b.created_at or datetime.utcnow()).isoformat(),
            })
    by_bill.sort(key=lambda x: x["created_at"], reverse=True)
    return {"period": period, "total": str(total), "bills_count": count, "bills": by_bill[:20]}


@app.get("/api/me/debts")
def my_debts(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Кто должен мне и кому должен я.

    Логика MVP: создатель счёта заплатил за всех → каждый участник
    должен создателю свою долю. Закрытые счета (status=closed) не считаются.
    """
    bills = _my_bills(db, user.id)
    owed_to_me = defaultdict(Decimal)   # user_id -> сумма
    i_owe = defaultdict(Decimal)        # creator_id -> сумма
    names = {}

    for b in bills:
        if b.status == "closed":
            continue
        per_user = _bill_split(b)["per_user"]
        for p in b.participants:
            names[p.user_id] = p.display_name or str(p.user_id)
        if b.creator_id == user.id:
            for uid, amount in per_user.items():
                if uid != user.id and amount > 0:
                    owed_to_me[uid] += amount
        else:
            my_share = per_user.get(user.id, Decimal("0"))
            if my_share > 0:
                i_owe[b.creator_id] += my_share

    return {
        "they_owe_me": [
            {"user_id": uid, "name": names.get(uid, str(uid)), "amount": str(amt)}
            for uid, amt in sorted(owed_to_me.items(), key=lambda kv: -kv[1])
        ],
        "i_owe": [
            {"user_id": uid, "name": names.get(uid, str(uid)), "amount": str(amt)}
            for uid, amt in sorted(i_owe.items(), key=lambda kv: -kv[1])
        ],
        "total_owed_to_me": str(sum(owed_to_me.values()) or Decimal("0")),
        "total_i_owe": str(sum(i_owe.values()) or Decimal("0")),
    }


@app.post("/api/bills/manual")
def create_manual_bill(
    payload: ManualBill,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Создать трату вручную, без фото: название + позиции."""
    items = payload.items
    for it in items:
        if not it.total_price:
            it.total_price = round(it.qty * it.unit_price, 2)
    subtotal = sum(i.total_price for i in items)

    bill = Bill(
        creator_id=user.id,
        title=payload.title or "Счёт",
        currency=payload.currency or "UZS",
        subtotal=subtotal,
        tax=0, service_fee=0,
        total=subtotal,
        status="splitting",
    )
    db.add(bill)
    db.flush()
    for it in items:
        db.add(Item(
            bill_id=bill.id, name=it.name, qty=it.qty,
            unit_price=it.unit_price or (it.total_price / it.qty if it.qty else it.total_price),
            total_price=it.total_price,
        ))
    db.add(Participant(bill_id=bill.id, user_id=user.id, display_name=user.first_name))
    db.commit()
    # После commit связи «протухают» — перечитываем счёт одним пакетом запросов
    return _serialize_bill(_get_bill_full(db, bill.id))


@app.post("/api/bills/{bill_id}/items")
def add_item(
    bill_id: int,
    payload: ManualItem,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Добавить позицию в существующий счёт вручную."""
    bill = db.get(Bill, bill_id)
    if not bill:
        raise HTTPException(status_code=404, detail="Счёт не найден")
    total_price = payload.total_price or round(payload.qty * payload.unit_price, 2)
    db.add(Item(
        bill_id=bill.id, name=payload.name, qty=payload.qty,
        unit_price=payload.unit_price or (total_price / payload.qty if payload.qty else total_price),
        total_price=total_price,
    ))
    bill.subtotal = (bill.subtotal or 0) + total_price
    bill.total = (bill.total or 0) + total_price
    _reset_confirmations(bill)
    db.commit()
    # После commit связи «протухают» — перечитываем счёт одним пакетом запросов
    return _serialize_bill(_get_bill_full(db, bill.id))


@app.patch("/api/bills/{bill_id}/items/{item_id}")
def edit_item(
    bill_id: int,
    item_id: int,
    payload: ManualItem,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Изменить позицию (название/цену/кол-во). Только создатель счёта.
    Сбрасывает подтверждения всех участников — суммы изменились."""
    bill = db.get(Bill, bill_id)
    item = db.get(Item, item_id)
    if not bill or not item or item.bill_id != bill_id:
        raise HTTPException(status_code=404, detail="Позиция не найдена")
    if bill.creator_id != user.id:
        raise HTTPException(status_code=403, detail="Изменять позиции может только создатель счёта")

    new_total = payload.total_price or round(payload.qty * payload.unit_price, 2)
    bill.subtotal = max(0, (bill.subtotal or 0) - item.total_price + new_total)
    bill.total = max(0, (bill.total or 0) - item.total_price + new_total)

    item.name = payload.name or item.name
    item.qty = payload.qty or 1
    item.unit_price = payload.unit_price or (new_total / item.qty if item.qty else new_total)
    item.total_price = new_total

    _reset_confirmations(bill)
    db.commit()
    # После commit связи «протухают» — перечитываем счёт одним пакетом запросов
    return _serialize_bill(_get_bill_full(db, bill.id))


class BillUpdate(BaseModel):
    title: str


@app.patch("/api/bills/{bill_id}")
def edit_bill(
    bill_id: int,
    payload: BillUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Переименовать счёт. Только создатель."""
    bill = db.get(Bill, bill_id)
    if not bill:
        raise HTTPException(status_code=404, detail="Счёт не найден")
    if bill.creator_id != user.id:
        raise HTTPException(status_code=403, detail="Переименовать счёт может только создатель")
    bill.title = payload.title.strip() or bill.title
    db.commit()
    # После commit связи «протухают» — перечитываем счёт одним пакетом запросов
    return _serialize_bill(_get_bill_full(db, bill.id))


@app.post("/api/bills/{bill_id}/confirm")
def confirm_choice(bill_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Участник подтверждает свой выбор позиций (антифрод-фиксация)."""
    bill = db.get(Bill, bill_id)
    if not bill:
        raise HTTPException(status_code=404, detail="Счёт не найден")
    for p in bill.participants:
        if p.user_id == user.id:
            p.confirmed = True
            db.commit()
            return _serialize_bill(_get_bill_full(db, bill.id))
    raise HTTPException(status_code=403, detail="Вы не участник этого счёта")


@app.delete("/api/bills/{bill_id}/confirm")
def unconfirm_choice(bill_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Снять своё подтверждение, чтобы изменить выбор."""
    bill = db.get(Bill, bill_id)
    if not bill:
        raise HTTPException(status_code=404, detail="Счёт не найден")
    for p in bill.participants:
        if p.user_id == user.id:
            p.confirmed = False
            db.commit()
            return _serialize_bill(_get_bill_full(db, bill.id))
    raise HTTPException(status_code=403, detail="Вы не участник этого счёта")


# ============================================================
#  Друзья и реферальная система
# ============================================================

class ReferralPayload(BaseModel):
    ref_id: int


class FriendPayload(BaseModel):
    user_id: int


class GuestPayload(BaseModel):
    name: str


def _friends_of(db: Session, user_id: int) -> list[User]:
    rows = db.query(Friendship).filter(
        or_(Friendship.user_id == user_id, Friendship.friend_id == user_id)
    ).all()
    ids = {(r.friend_id if r.user_id == user_id else r.user_id) for r in rows}
    ids.discard(user_id)
    if not ids:
        return []
    return db.query(User).filter(User.id.in_(ids), User.id > 0).all()


@app.get("/api/friends")
def list_friends(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    friends = _friends_of(db, user.id)
    invited_ids = {
        u.id for u in db.query(User).filter(User.referred_by == user.id).all()
    }
    return [
        {
            "user_id": f.id,
            "name": f.first_name or (f.username and "@" + f.username) or str(f.id),
            "username": f.username,
            "invited_by_me": f.id in invited_ids,
        }
        for f in sorted(friends, key=lambda x: (x.first_name or "").lower())
    ]


@app.post("/api/friends/referral")
def apply_referral(
    payload: ReferralPayload,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Пользователь открыл приложение по реферальной ссылке друга
    (t.me/<bot>?startapp=ref_<id>). Закрепляем связь."""
    ref = db.get(User, payload.ref_id)
    if not ref or ref.id == user.id or ref.id < 0:
        return {"ok": False}
    _ensure_friends(db, user.id, ref.id)
    if user.referred_by is None:
        user.referred_by = ref.id
    db.commit()
    return {"ok": True, "friend": ref.first_name}


@app.post("/api/bills/{bill_id}/participants")
def add_participant_from_friends(
    bill_id: int,
    payload: FriendPayload,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Добавить в счёт участника из списка друзей."""
    bill = db.get(Bill, bill_id)
    if not bill:
        raise HTTPException(status_code=404, detail="Счёт не найден")
    friend_ids = {f.id for f in _friends_of(db, user.id)}
    if payload.user_id not in friend_ids:
        raise HTTPException(status_code=403, detail="Можно добавлять только своих друзей")
    if not any(p.user_id == payload.user_id for p in bill.participants):
        friend = db.get(User, payload.user_id)
        db.add(Participant(
            bill_id=bill.id, user_id=friend.id, display_name=friend.first_name,
        ))
        _ensure_friends(db, friend.id, bill.creator_id)
        db.commit()
        bill = _get_bill_full(db, bill_id)
    return _serialize_bill(bill)


@app.post("/api/bills/{bill_id}/guests")
def add_guest(
    bill_id: int,
    payload: GuestPayload,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Добавить участника БЕЗ Telegram — просто по имени. Ему создаётся
    "гостевой" пользователь с отрицательным id; отмечать его позиции
    может любой участник счёта."""
    bill = db.get(Bill, bill_id)
    if not bill:
        raise HTTPException(status_code=404, detail="Счёт не найден")
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Имя не может быть пустым")

    min_id = db.query(func.min(User.id)).scalar() or 0
    guest = User(id=min(min_id, 0) - 1, first_name=name)
    db.add(guest)
    db.flush()
    db.add(Participant(bill_id=bill.id, user_id=guest.id, display_name=name))
    db.commit()
    # После commit связи «протухают» — перечитываем счёт одним пакетом запросов
    return _serialize_bill(_get_bill_full(db, bill.id))


@app.delete("/api/bills/{bill_id}/items/{item_id}")
def delete_item(
    bill_id: int,
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Удалить позицию (только создатель счёта)."""
    bill = db.get(Bill, bill_id)
    item = db.get(Item, item_id)
    if not bill or not item or item.bill_id != bill_id:
        raise HTTPException(status_code=404, detail="Позиция не найдена")
    if bill.creator_id != user.id:
        raise HTTPException(status_code=403, detail="Удалять позиции может только создатель счёта")
    bill.subtotal = max(0, (bill.subtotal or 0) - item.total_price)
    bill.total = max(0, (bill.total or 0) - item.total_price)
    db.delete(item)
    _reset_confirmations(bill)
    db.commit()
    # После commit связи «протухают» — перечитываем счёт одним пакетом запросов
    return _serialize_bill(_get_bill_full(db, bill.id))


@app.post("/api/bills/{bill_id}/close")
def close_bill(bill_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Закрыть счёт — все рассчитались, долги по нему больше не показываем."""
    bill = db.get(Bill, bill_id)
    if not bill:
        raise HTTPException(status_code=404, detail="Счёт не найден")
    if bill.creator_id != user.id:
        raise HTTPException(status_code=403, detail="Закрыть счёт может только его создатель")
    bill.status = "closed"
    db.commit()
    return {"ok": True, "status": bill.status}


# ============================================================
#  Оплата по QR (оператор платит за человека, человек потом возвращает)
# ============================================================
#
#  QrPayment — сама оплата (QR + сумма + статус у оператора).
#  QrDebt    — кто сколько должен по этой оплате. После «Оплатил» вся сумма
#              на плательщике; он может разделить её с друзьями — каждый
#              друг подтверждает свою долю, и у него появляется свой долг
#              со своей комиссией и своими процентами по дням.

QR_MIN_AMOUNT = 1000          # защита от опечаток: меньше 1 000 сум не принимаем
QR_MAX_AMOUNT = 50_000_000


def _uname(db: Session, uid: int) -> str:
    u = db.get(User, uid)
    if not u:
        return str(uid)
    return u.first_name or (u.username and "@" + u.username) or str(uid)


def _debt_view(d: QrDebt, p: QrPayment) -> dict:
    """Долг одного человека на сейчас."""
    b = debt_breakdown(d.amount, p.paid_at)
    return {
        "amount": d.amount,
        "fee": b["fee"],
        "daily": b["daily"],
        "days": b["days"] if d.status == "active" else 0,
        "to_return": d.settled_total if d.status == "settled" else b["total"],
    }


def _qr_serialize(db: Session, p: QrPayment, me_id: int) -> dict:
    debts = db.query(QrDebt).filter(QrDebt.payment_id == p.id).order_by(QrDebt.id).all()
    mine = next((d for d in debts if d.user_id == me_id and d.status != "cancelled"), None)
    is_payer = p.user_id == me_id
    out = {
        "id": p.id,
        "amount": p.amount,
        "status": p.status,              # pending | paid | rejected | settled
        "is_payer": is_payer,
        "payer_name": _uname(db, p.user_id),
        "bill_id": p.bill_id,
        "group_id": p.group_id,
        "group_name": (db.get(QrGroup, p.group_id).name if p.group_id and db.get(QrGroup, p.group_id) else None),
        "created_at": (p.created_at or datetime.utcnow()).isoformat(),
        "paid_at": p.paid_at.isoformat() if p.paid_at else None,
        "my_debt": None,
        "shares": [],
        "payback_info": QR_PAYBACK_INFO,   # реквизиты для возврата (из настроек сервера)
    }
    if p.status == "pending":
        b = debt_breakdown(p.amount, None)
        out["my_debt"] = {"amount": p.amount, "fee": b["fee"], "daily": b["daily"], "days": 0,
                          "to_return": b["total"], "status": "waiting", "debt_id": None}
    elif mine:
        out["my_debt"] = {**_debt_view(mine, p), "status": mine.status, "debt_id": mine.id}
    if is_payer:
        out["shares"] = [
            {"debt_id": d.id, "user_id": d.user_id, "name": _uname(db, d.user_id),
             "amount": d.amount, "status": d.status}
            for d in debts if not d.is_payer and d.status in ("pending", "active", "settled", "declined")
        ]
    return out


def _payer_debt(db: Session, payment_id: int) -> QrDebt | None:
    return db.query(QrDebt).filter(QrDebt.payment_id == payment_id, QrDebt.is_payer == True).first()  # noqa: E712


@app.get("/api/qr/quote")
def qr_quote(amount: float = Query(...)):
    """Предпросмотр: сколько будет комиссия и сколько вернуть (до отправки заявки)."""
    a = int(round(amount))
    return {"amount": a, "fee": calc_fee(a), "daily": calc_daily(a), "to_return": a + calc_fee(a)}


@app.post("/api/qr")
async def create_qr_payment(
    amount: float = Form(...),
    qr_text: str = Form(default=""),
    bill_id: int | None = Form(default=None),
    group_id: int | None = Form(default=None),
    photo: UploadFile | None = File(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Человек отправляет QR (считанный текст и/или фото) и подтверждённую сумму.
    Заявка уходит в операторский бот."""
    a = int(round(amount))
    if a < QR_MIN_AMOUNT or a > QR_MAX_AMOUNT:
        raise HTTPException(status_code=422, detail="Проверьте сумму")
    qr_text = (qr_text or "").strip()[:2000]
    photo_bytes = photo.file.read() if photo is not None else None
    if not qr_text and not photo_bytes:
        raise HTTPException(status_code=422, detail="Нужен QR: отсканируйте его или пришлите фото")

    waiting = db.query(QrPayment).filter(QrPayment.user_id == user.id, QrPayment.status == "pending").first()
    if group_id:
        # Оплата от группы: вместо правила «один долг» — проверка свободного лимита группы
        if not _membership(db, group_id, user.id):
            raise HTTPException(status_code=403, detail="Вы не в этой группе")
        if waiting:
            raise HTTPException(status_code=409, detail="У вас уже есть заявка, которая ждёт оплаты")
        free = _group_info(db, db.get(QrGroup, group_id), user.id)["free"]
        if a > free:
            raise HTTPException(status_code=422, detail=f"Сумма больше свободного лимита группы ({free})")
    else:
        # Личная оплата: нельзя набирать новые долги, пока висит своя незакрытая
        owing = db.query(QrDebt).filter(QrDebt.user_id == user.id, QrDebt.status == "active", QrDebt.amount > 0).first()
        if waiting or owing:
            raise HTTPException(status_code=409, detail="У вас уже есть незакрытая оплата по QR")

    p = QrPayment(user_id=user.id, bill_id=bill_id, group_id=group_id, amount=a, fee=calc_fee(a), qr_text=qr_text or None)
    db.add(p)
    db.commit()
    db.refresh(p)
    try:
        await send_new_request(p.id, photo_bytes)
    except Exception:
        pass  # заявка уже в базе — оператор увидит её в «📋 Ждут оплаты»
    db.refresh(p)
    return _qr_serialize(db, p, user.id)


@app.get("/api/qr")
def my_qr_payments(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Мои оплаты по QR: где я плательщик и где со мной разделили счёт.
    Суммы долга считаются на сейчас — поэтому каждый день они сами растут."""
    as_friend = {
        r[0] for r in db.query(QrDebt.payment_id).filter(
            QrDebt.user_id == user.id, QrDebt.is_payer == False,  # noqa: E712
            QrDebt.status.in_(["pending", "active", "settled"]),
        ).all()
    }
    rows = (
        db.query(QrPayment)
        .filter(or_(QrPayment.user_id == user.id, QrPayment.id.in_(as_friend or {-1})))
        .order_by(QrPayment.id.desc()).limit(30).all()
    )
    return [_qr_serialize(db, p, user.id) for p in rows]


class SharePayload(BaseModel):
    user_id: int
    amount: float


@app.post("/api/qr/{payment_id}/shares")
async def add_qr_share(
    payment_id: int,
    payload: SharePayload,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Плательщик делит оплаченный счёт: назначает другу долю. Друг должен подтвердить."""
    p = db.get(QrPayment, payment_id)
    if not p or p.user_id != user.id:
        raise HTTPException(status_code=404, detail="Оплата не найдена")
    if p.status != "paid":
        raise HTTPException(status_code=409, detail="Делить можно только оплаченный счёт")
    payer = _payer_debt(db, p.id)
    if not payer or payer.status != "active":
        raise HTTPException(status_code=409, detail="Ваш долг по этому счёту уже закрыт")
    friend = db.get(User, payload.user_id)
    if not friend or friend.id <= 0 or friend.id == user.id:
        raise HTTPException(status_code=422, detail="Выберите друга из списка")
    if p.group_id:
        # Оплата группы: делим между участниками группы, в пределах их личных лимитов
        if not _membership(db, p.group_id, friend.id):
            raise HTTPException(status_code=403, detail="Этот человек не в группе")
    elif friend.id not in {f.id for f in _friends_of(db, user.id)}:
        raise HTTPException(status_code=403, detail="Делить можно только с друзьями")
    if db.query(QrDebt).filter(QrDebt.payment_id == p.id, QrDebt.user_id == friend.id,
                               QrDebt.status.in_(["pending", "active"])).first():
        raise HTTPException(status_code=409, detail="Этому другу уже назначена доля")

    a = int(round(payload.amount))
    pending_sum = sum(
        d.amount for d in db.query(QrDebt).filter(QrDebt.payment_id == p.id, QrDebt.status == "pending")
    )
    if a < QR_MIN_AMOUNT or a > payer.amount - pending_sum:
        raise HTTPException(status_code=422, detail="Доля больше, чем осталось на вас")
    if p.group_id:
        m_free = _member_free(db, p.group_id, friend.id)
        if a > m_free:
            raise HTTPException(status_code=422, detail=f"Доля больше свободного лимита участника ({m_free})")

    d = QrDebt(payment_id=p.id, user_id=friend.id, amount=a, is_payer=False, status="pending")
    db.add(d)
    _ensure_friends(db, user.id, friend.id)
    db.commit()
    await notify_user(friend, "share_ask", payer=html.escape(user.first_name or "Друг"),
                      amount=money(a), fee=money(calc_fee(a)))
    return _qr_serialize(db, p, user.id)


@app.delete("/api/qr/shares/{debt_id}")
def cancel_qr_share(debt_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Плательщик отменяет долю, которую друг ещё не подтвердил."""
    d = db.get(QrDebt, debt_id)
    p = db.get(QrPayment, d.payment_id) if d else None
    if not d or not p or p.user_id != user.id or d.is_payer:
        raise HTTPException(status_code=404, detail="Доля не найдена")
    if d.status != "pending":
        raise HTTPException(status_code=409, detail="Друг уже ответил — отменить нельзя")
    d.status = "cancelled"
    db.commit()
    return _qr_serialize(db, p, user.id)


@app.post("/api/qr/shares/{debt_id}/{answer}")
async def answer_qr_share(
    debt_id: int, answer: str,
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
):
    """Друг подтверждает (confirm) или отклоняет (decline) свою долю."""
    if answer not in ("confirm", "decline"):
        raise HTTPException(status_code=404, detail="Не найдено")
    d = db.get(QrDebt, debt_id)
    if not d or d.user_id != user.id or d.is_payer:
        raise HTTPException(status_code=404, detail="Доля не найдена")
    if d.status != "pending":
        raise HTTPException(status_code=409, detail="Вы уже ответили")
    p = db.get(QrPayment, d.payment_id)
    payer = _payer_debt(db, p.id)
    payer_user = db.get(User, p.user_id)
    name = html.escape(user.first_name or "Друг")

    if answer == "decline" or not payer or payer.status != "active" or payer.amount < d.amount:
        d.status = "declined" if answer == "decline" else "cancelled"
        db.commit()
        if answer == "decline":
            await notify_user(payer_user, "share_no", name=name, amount=money(d.amount))
        else:
            raise HTTPException(status_code=409, detail="Этот счёт уже закрыт")
        return _qr_serialize(db, p, user.id)

    # Подтвердил: долг переходит с плательщика на друга
    d.status = "active"
    d.confirmed_at = datetime.utcnow()
    payer.amount -= d.amount
    if payer.amount <= 0:
        payer.amount = 0
        payer.status = "settled"   # всё разобрали друзья — на плательщике ничего не осталось
        payer.settled_at = datetime.utcnow()
        payer.settled_total = 0
    db.commit()
    await notify_user(payer_user, "share_ok", name=name, amount=money(d.amount))
    return _qr_serialize(db, p, user.id)


# ============================================================
#  Группы с общим лимитом
# ============================================================
#  Каждый участник сам ставит свой лимит. Общий лимит группы = сумма лимитов.
#  «Занято» у участника = его действующие долги по оплатам группы
#  + доли, которые ему предложили и он ещё не ответил
#  + его заявки от группы, которые ждут оператора.

def _membership(db: Session, group_id: int, user_id: int) -> QrGroupMember | None:
    return db.query(QrGroupMember).filter(
        QrGroupMember.group_id == group_id, QrGroupMember.user_id == user_id
    ).first()


def _member_used(db: Session, group_id: int, user_id: int) -> int:
    debts = (
        db.query(func.coalesce(func.sum(QrDebt.amount), 0))
        .join(QrPayment, QrPayment.id == QrDebt.payment_id)
        .filter(QrPayment.group_id == group_id, QrDebt.user_id == user_id,
                QrDebt.status.in_(["pending", "active"]))
        .scalar()
    )
    waiting = (
        db.query(func.coalesce(func.sum(QrPayment.amount), 0))
        .filter(QrPayment.group_id == group_id, QrPayment.user_id == user_id, QrPayment.status == "pending")
        .scalar()
    )
    return int(debts or 0) + int(waiting or 0)


def _member_free(db: Session, group_id: int, user_id: int) -> int:
    m = _membership(db, group_id, user_id)
    if not m:
        return 0
    return max(0, (m.limit_amount or 0) - _member_used(db, group_id, user_id))


def _group_used(db: Session, group_id: int) -> int:
    # Неподтверждённые доли не считаем: они ещё лежат на плательщике
    active = (
        db.query(func.coalesce(func.sum(QrDebt.amount), 0))
        .join(QrPayment, QrPayment.id == QrDebt.payment_id)
        .filter(QrPayment.group_id == group_id, QrDebt.status == "active")
        .scalar()
    )
    waiting = (
        db.query(func.coalesce(func.sum(QrPayment.amount), 0))
        .filter(QrPayment.group_id == group_id, QrPayment.status == "pending")
        .scalar()
    )
    return int(active or 0) + int(waiting or 0)


def _group_info(db: Session, g: QrGroup, me_id: int) -> dict:
    members = db.query(QrGroupMember).filter(QrGroupMember.group_id == g.id).order_by(QrGroupMember.id).all()
    out_members = []
    for m in members:
        used = _member_used(db, g.id, m.user_id)
        out_members.append({
            "user_id": m.user_id, "name": _uname(db, m.user_id), "is_me": m.user_id == me_id,
            "limit": m.limit_amount or 0, "used": used, "free": max(0, (m.limit_amount or 0) - used),
        })
    total = sum(m["limit"] for m in out_members)
    used = _group_used(db, g.id)
    return {
        "id": g.id, "name": g.name, "members": out_members,
        "total_limit": total, "used": used, "free": max(0, total - used),
        "my_limit": next((m["limit"] for m in out_members if m["is_me"]), 0),
        "invite_payload": f"grp_{g.id}",
    }


def _my_group(db: Session, group_id: int, user: User) -> QrGroup:
    g = db.get(QrGroup, group_id)
    if not g or not _membership(db, group_id, user.id):
        raise HTTPException(status_code=404, detail="Группа не найдена")
    return g


class GroupCreate(BaseModel):
    name: str
    limit: float = 0


class GroupLimit(BaseModel):
    limit: float


@app.get("/api/groups")
def my_groups(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    ids = [r[0] for r in db.query(QrGroupMember.group_id).filter(QrGroupMember.user_id == user.id).all()]
    groups = db.query(QrGroup).filter(QrGroup.id.in_(ids or [-1])).order_by(QrGroup.id.desc()).all()
    return [_group_info(db, g, user.id) for g in groups]


@app.post("/api/groups")
def create_group(payload: GroupCreate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    name = (payload.name or "").strip()[:60]
    if not name:
        raise HTTPException(status_code=422, detail="Введите название группы")
    limit = max(0, int(round(payload.limit or 0)))
    g = QrGroup(name=name, created_by=user.id)
    db.add(g)
    db.flush()
    db.add(QrGroupMember(group_id=g.id, user_id=user.id, limit_amount=limit))
    db.commit()
    return _group_info(db, g, user.id)


@app.get("/api/groups/{group_id}")
def get_group(group_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return _group_info(db, _my_group(db, group_id, user), user.id)


@app.post("/api/groups/{group_id}/limit")
def set_group_limit(group_id: int, payload: GroupLimit, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Участник сам меняет свой лимит. Ниже уже занятого опустить нельзя."""
    g = _my_group(db, group_id, user)
    limit = max(0, int(round(payload.limit or 0)))
    used = _member_used(db, group_id, user.id)
    if limit < used:
        raise HTTPException(status_code=422, detail=f"Лимит не может быть меньше уже занятого ({used})")
    _membership(db, group_id, user.id).limit_amount = limit
    db.commit()
    return _group_info(db, g, user.id)


@app.post("/api/groups/{group_id}/members")
async def add_group_member(group_id: int, payload: FriendPayload, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Добавить в группу друга. Его лимит 0, пока он сам его не поставит."""
    g = _my_group(db, group_id, user)
    friend = db.get(User, payload.user_id)
    if not friend or friend.id <= 0 or friend.id not in {f.id for f in _friends_of(db, user.id)}:
        raise HTTPException(status_code=403, detail="Добавлять можно только друзей")
    if not _membership(db, group_id, friend.id):
        db.add(QrGroupMember(group_id=group_id, user_id=friend.id, limit_amount=0))
        db.commit()
        await notify_user(friend, "group_added", who=html.escape(user.first_name or "Друг"), group=html.escape(g.name))
    return _group_info(db, g, user.id)


@app.post("/api/groups/{group_id}/leave")
def leave_group(group_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _my_group(db, group_id, user)
    if _member_used(db, group_id, user.id) > 0:
        raise HTTPException(status_code=409, detail="Сначала закройте долги этой группы")
    db.delete(_membership(db, group_id, user.id))
    db.commit()
    return {"ok": True}
