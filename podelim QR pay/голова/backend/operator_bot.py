"""
Операторский бот — отдельный Telegram-бот только для оператора (Руслана).

Что умеет:
  • Присылает новую заявку: фото/ссылку QR, кто просит и сколько оплатить.
    Под заявкой кнопки «✅ Оплатил» и «❌ Отклонить».
  • «💰 Должники» — кто сколько должен прямо сейчас (сумма растёт по дням).
    Под каждым — кнопка «✅ Долг погашен».
  • «📋 Ждут оплаты» — заявки, которые ещё не оплачены.

Пользователю всё приходит в ОБЫЧНЫЙ бот (Tolash) — второго бота он не видит.

Работает в том же процессе и с той же базой, что и основной бот:
  • локально — `python bot.py` запускает оба бота сразу;
  • на сервере — main.py ставит вебхук и для этого бота тоже.
"""
import html
import logging
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import (
    Message, CallbackQuery, BufferedInputFile, FSInputFile,
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo,
)

from config import OPERATOR_BOT_TOKEN, OPERATOR_IDS, QR_PAYBACK_INFO, MINI_APP_URL
from database import SessionLocal
from models import QrPayment, QrDebt, User
from fees import debt_breakdown

log = logging.getLogger("operator_bot")

# Бот создаётся, только если токен задан — иначе весь остальной проект
# продолжает работать как раньше, просто без оплаты по QR.
op_bot = Bot(token=OPERATOR_BOT_TOKEN) if OPERATOR_BOT_TOKEN else None
op_dp = Dispatcher()

BTN_DEBTORS = "💰 Должники"
BTN_PENDING = "📋 Ждут оплаты"


def money(n) -> str:
    return f"{int(n):,}".replace(",", " ") + " сум"


def who(user: User | None, user_id: int) -> str:
    if not user:
        return f"id {user_id}"
    name = html.escape(user.first_name or "Без имени")
    if user.username:
        name += f" (@{html.escape(user.username)})"
    if user.phone:
        name += f", {html.escape(user.phone)}"
    return name


def is_operator(tg_id: int) -> bool:
    return tg_id in OPERATOR_IDS


def menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_DEBTORS), KeyboardButton(text=BTN_PENDING)]],
        resize_keyboard=True,
    )


def request_text(p: QrPayment, user: User | None) -> str:
    lines = [
        f"🧾 <b>Заявка #{p.id}</b>",
        f"От: {who(user, p.user_id)}",
        f"Оплатить: <b>{money(p.amount)}</b>",
    ]
    if p.group_id:
        from models import QrGroup
        from database import SessionLocal as _S
        _db = _S()
        try:
            g = _db.get(QrGroup, p.group_id)
            if g:
                lines.append(f"Группа: {html.escape(g.name)}")
        finally:
            _db.close()
    if p.qr_text:
        lines.append(f"QR: <code>{html.escape(p.qr_text[:500])}</code>")
    return "\n".join(lines)


def request_buttons(p: QrPayment) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Оплатил", callback_data=f"paid:{p.id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject:{p.id}"),
    ]])


# ------------------------------------------------------------
#  Уведомления пользователю — через ОСНОВНОЙ бот
# ------------------------------------------------------------
USER_TEXTS = {
    "ru": {
        "paid": (
            "✅ <b>Ваш счёт оплачен!</b>\n\n"
            "Мы заплатили: {amount}\n"
            "Комиссия: {fee}\n"
            "<b>Вернуть: {total}</b>\n\n"
            "Если не вернуть в течение суток — за каждые следующие сутки добавляется {daily}."
        ),
        "payback": "\n\nКуда вернуть: {info}",
        "rejected": "❌ Заявку на оплату {amount} отклонили. Попробуйте отсканировать QR ещё раз.",
        "settled": "🎉 Долг {total} закрыт. Спасибо!",
        "share_ask": "👥 {payer} разделил(а) с вами оплату по QR.\n\nВаша доля: <b>{amount}</b> (+ комиссия {fee}).\nОткройте приложение → «Траты», чтобы подтвердить или отказаться.",
        "share_ok": "✅ {name} подтвердил(а) свою долю {amount}. Ваш долг уменьшился.",
        "share_no": "❌ {name} отказался(ась) от доли {amount}. Эта сумма остаётся на вас.",
        "group_added": "👥 {who} добавил(а) вас в группу «{group}».\n\nОткройте приложение → «Траты» → группа и поставьте свой лимит — сколько готовы взять на себя.",
        "open": "🧾 Открыть Tolash",
    },
    "uz": {
        "paid": (
            "✅ <b>Hisobingiz to'landi!</b>\n\n"
            "Biz to'ladik: {amount}\n"
            "Komissiya: {fee}\n"
            "<b>Qaytarish kerak: {total}</b>\n\n"
            "Agar bir kun ichida qaytarilmasa — har keyingi kun uchun {daily} qo'shiladi."
        ),
        "payback": "\n\nQayerga qaytarish: {info}",
        "rejected": "❌ {amount} to'lov so'rovi rad etildi. QR kodni qayta skanerlab ko'ring.",
        "settled": "🎉 {total} qarz yopildi. Rahmat!",
        "share_ask": "👥 {payer} QR to'lovni siz bilan bo'lishdi.\n\nSizning ulushingiz: <b>{amount}</b> (+ komissiya {fee}).\nTasdiqlash yoki rad etish uchun ilovani oching → «Xarajatlar».",
        "share_ok": "✅ {name} o'z ulushini {amount} tasdiqladi. Qarzingiz kamaydi.",
        "share_no": "❌ {name} {amount} ulushidan voz kechdi. Bu summa sizda qoladi.",
        "group_added": "👥 {who} sizni «{group}» guruhiga qo'shdi.\n\nIlovani oching → «Xarajatlar» → guruh va o'z limitingizni belgilang.",
        "open": "🧾 Tolashni ochish",
    },
    "en": {
        "paid": (
            "✅ <b>Your bill is paid!</b>\n\n"
            "We paid: {amount}\n"
            "Fee: {fee}\n"
            "<b>To return: {total}</b>\n\n"
            "If not returned within a day, {daily} is added for every following day."
        ),
        "payback": "\n\nWhere to return: {info}",
        "rejected": "❌ The payment request for {amount} was declined. Try scanning the QR again.",
        "settled": "🎉 Debt of {total} is closed. Thank you!",
        "share_ask": "👥 {payer} split a QR payment with you.\n\nYour share: <b>{amount}</b> (+ fee {fee}).\nOpen the app → «Splits» to confirm or decline.",
        "share_ok": "✅ {name} confirmed their share of {amount}. Your debt went down.",
        "share_no": "❌ {name} declined the share of {amount}. It stays on you.",
        "group_added": "👥 {who} added you to the group «{group}».\n\nOpen the app → «Splits» → the group and set your limit.",
        "open": "🧾 Open Tolash",
    },
}


async def _notify_user(user: User | None, key: str, **kw):
    """Пишем человеку в основной бот. Ошибки не роняют операторский бот
    (например, если человек заблокировал бота)."""
    if not user or user.id <= 0:
        return
    from bot import bot as user_bot  # импорт здесь, чтобы не было круговой зависимости
    lang = user.lang if user.lang in USER_TEXTS else "ru"
    T = USER_TEXTS[lang]
    text = T[key].format(**kw)
    if key == "paid" and QR_PAYBACK_INFO:
        text += T["payback"].format(info=html.escape(QR_PAYBACK_INFO))
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=T["open"], web_app=WebAppInfo(url=MINI_APP_URL))
    ]])
    try:
        await user_bot.send_message(user.id, text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        log.warning("Не смог написать пользователю %s: %s", user.id, e)


notify_user = _notify_user  # для main.py


# ------------------------------------------------------------
#  Новая заявка -> всем операторам (вызывается из main.py)
# ------------------------------------------------------------
async def send_new_request(payment_id: int, photo: bytes | None):
    if not op_bot or not OPERATOR_IDS:
        log.warning("Операторский бот не настроен (OPERATOR_BOT_TOKEN / OPERATOR_IDS) — заявка #%s ждёт в базе", payment_id)
        return
    db = SessionLocal()
    try:
        p = db.get(QrPayment, payment_id)
        user = db.get(User, p.user_id)
        text = request_text(p, user)
        for op_id in OPERATOR_IDS:
            try:
                if photo or p.photo_file_id:
                    file = p.photo_file_id or BufferedInputFile(photo, filename=f"qr_{p.id}.jpg")
                    msg = await op_bot.send_photo(
                        op_id, file, caption=text, parse_mode="HTML",
                        reply_markup=request_buttons(p),
                    )
                    if not p.photo_file_id and msg.photo:
                        p.photo_file_id = msg.photo[-1].file_id
                        db.commit()
                else:
                    await op_bot.send_message(op_id, text, parse_mode="HTML", reply_markup=request_buttons(p))
            except Exception as e:
                log.warning("Не смог отправить заявку оператору %s: %s (он нажимал /start в операторском боте?)", op_id, e)
    finally:
        db.close()


# ------------------------------------------------------------
#  Команды и кнопки оператора
# ------------------------------------------------------------
@op_dp.message(CommandStart())
async def op_start(message: Message):
    uid = message.from_user.id
    if not is_operator(uid):
        await message.answer(
            f"Это операторский бот Tolash. Доступа нет.\n\n"
            f"Ваш Telegram ID: <code>{uid}</code>\n"
            f"Если вы оператор — впишите его в OPERATOR_IDS и перезапустите сервер.",
            parse_mode="HTML",
        )
        return
    await message.answer(
        "Привет! Сюда будут приходить заявки на оплату по QR.\n\n"
        "1. Пришла заявка → оплачиваешь QR → жмёшь «✅ Оплатил».\n"
        "2. Человек вернул деньги → «💰 Должники» → «✅ Долг погашен».",
        reply_markup=menu(),
    )


@op_dp.message(F.text == BTN_PENDING)
async def op_pending(message: Message):
    if not is_operator(message.from_user.id):
        return
    db = SessionLocal()
    try:
        rows = db.query(QrPayment).filter(QrPayment.status == "pending").order_by(QrPayment.id).all()
        if not rows:
            await message.answer("Новых заявок нет 👌", reply_markup=menu())
            return
        for p in rows:
            user = db.get(User, p.user_id)
            if p.photo_file_id:
                await message.answer_photo(p.photo_file_id, caption=request_text(p, user),
                                           parse_mode="HTML", reply_markup=request_buttons(p))
            else:
                await message.answer(request_text(p, user), parse_mode="HTML", reply_markup=request_buttons(p))
    finally:
        db.close()


def close_payment_if_done(db, payment_id: int):
    """Оплата считается закрытой, когда по ней не осталось ни одного долга."""
    p = db.get(QrPayment, payment_id)
    if not p or p.status != "paid":
        return
    db.flush()  # autoflush выключен — сначала сохраняем только что изменённые строки
    left = db.query(QrDebt).filter(
        QrDebt.payment_id == payment_id, QrDebt.status.in_(["active", "pending"])
    ).count()
    if left == 0:
        p.status = "settled"
        p.settled_at = datetime.utcnow()
        p.settled_total = sum(
            d.settled_total or 0 for d in db.query(QrDebt).filter(
                QrDebt.payment_id == payment_id, QrDebt.status == "settled")
        )


@op_dp.message(F.text == BTN_DEBTORS)
async def op_debtors(message: Message):
    """Одно сообщение со списком (кто сколько должен сегодня) + Excel-файл.
    Погашение — через файл: вписываешь «да» в колонку «Погашен» и присылаешь файл обратно."""
    if not is_operator(message.from_user.id):
        return
    db = SessionLocal()
    try:
        rows = (
            db.query(QrDebt).filter(QrDebt.status == "active", QrDebt.amount > 0)
            .order_by(QrDebt.payment_id, QrDebt.id).all()
        )
        if not rows:
            await message.answer("Должников нет 🎉", reply_markup=menu())
            return
        # Сумма по каждому человеку (у одного может быть несколько долгов)
        per_user: dict[int, int] = {}
        for debt in rows:
            p = db.get(QrPayment, debt.payment_id)
            per_user[debt.user_id] = per_user.get(debt.user_id, 0) + debt_breakdown(debt.amount, p.paid_at)["total"]
        lines = [f"💰 <b>Должники на сегодня</b> ({len(per_user)} чел.)\n"]
        for i, (uid, total) in enumerate(sorted(per_user.items(), key=lambda kv: -kv[1]), start=1):
            lines.append(f"{i}. {who(db.get(User, uid), uid)} — <b>{money(total)}</b>")
        lines.append(f"\nВсего должны: <b>{money(sum(per_user.values()))}</b>")
        text = "\n".join(lines)
        # Telegram не пропустит сообщение длиннее 4096 символов — режем на части
        while text:
            cut = text[:4000].rfind("\n") if len(text) > 4000 else len(text)
            await message.answer(text[:cut], parse_mode="HTML", reply_markup=menu())
            text = text[cut:].lstrip("\n")

        from report import build_debtors_report
        path = build_debtors_report(db)
        await message.answer_document(
            FSInputFile(path, filename=path.rsplit("/", 1)[-1]),
            caption=(
                "📊 Отчёт на сегодня.\n\n"
                "Кто вернул деньги — впиши «да» в колонке «Погашен» и пришли этот файл обратно сюда. "
                "Я закрою их долги и сообщу каждому."
            ),
        )
    finally:
        db.close()


def settle_debt(db, debt: QrDebt, now: datetime) -> int:
    """Закрыть долг: фиксируем итог на сейчас. Возвращает сумму, которую человек вернул."""
    p = db.get(QrPayment, debt.payment_id)
    total = debt_breakdown(debt.amount, p.paid_at, now)["total"]
    debt.status = "settled"
    debt.settled_at = now
    debt.settled_total = total
    if debt.is_payer:
        # Неподтверждённые приглашения после погашения плательщика больше не нужны
        for other in db.query(QrDebt).filter(QrDebt.payment_id == p.id, QrDebt.status == "pending"):
            other.status = "cancelled"
    close_payment_if_done(db, p.id)
    return total


YES = {"да", "+", "1", "yes", "y", "ha", "xa", "погашен", "погашено", "оплачено", "оплатил", "x", "х", "✓", "✅", "v"}


@op_dp.message(F.document)
async def op_import_report(message: Message):
    """Оператор прислал Excel обратно: закрываем долги, где в «Погашен» стоит «да»."""
    if not is_operator(message.from_user.id):
        return
    name = (message.document.file_name or "").lower()
    if not name.endswith(".xlsx"):
        await message.answer("Пришли, пожалуйста, Excel-файл (.xlsx), который я присылал по кнопке «💰 Должники».")
        return
    import io
    from openpyxl import load_workbook
    buf = io.BytesIO()
    await op_bot.download(message.document, destination=buf)
    try:
        wb = load_workbook(buf, data_only=True)
        ws = wb["Должники"] if "Должники" in wb.sheetnames else wb.active
    except Exception:
        await message.answer("Не смог открыть файл. Пришли тот же .xlsx, только с отметками «да».")
        return
    header = [str(c.value or "").strip().lower() for c in ws[1]]
    try:
        col_id = header.index("id долга")
        col_paid = header.index("погашен")
    except ValueError:
        await message.answer("В файле нет колонок «ID долга» и «Погашен». Нажми «💰 Должники», чтобы получить свежий файл.")
        return

    ids = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if row is None or len(row) <= max(col_id, col_paid):
            continue
        mark = str(row[col_paid] or "").strip().lower()
        if mark in YES and str(row[col_id] or "").strip().isdigit():
            ids.append(int(str(row[col_id]).strip()))
    if not ids:
        await message.answer("Не нашёл ни одной строки с «да» в колонке «Погашен». Ничего не изменил.", reply_markup=menu())
        return

    db = SessionLocal()
    try:
        now = datetime.utcnow()
        done, skipped, notify = [], 0, []
        for did in dict.fromkeys(ids):          # без повторов, в том же порядке
            debt = db.get(QrDebt, did)
            if not debt or debt.status != "active":
                skipped += 1                    # уже закрыт раньше или не найден
                continue
            total = settle_debt(db, debt, now)
            user = db.get(User, debt.user_id)
            done.append(f"✅ {who(user, debt.user_id)} — {money(total)}")
            notify.append((user, total))
        db.commit()

        text = "Закрыл долги:\n" + "\n".join(done) if done else "Новых погашений нет."
        if skipped:
            text += f"\n\nПропустил строк: {skipped} (уже были закрыты раньше)."
        await message.answer(text, parse_mode="HTML", reply_markup=menu())
        for user, total in notify:
            await _notify_user(user, "settled", total=money(total))
    finally:
        db.close()


async def _replace_text(cb: CallbackQuery, text: str):
    """Обновить текст/подпись сообщения с заявкой и убрать кнопки."""
    try:
        if cb.message.photo:
            await cb.message.edit_caption(caption=text, parse_mode="HTML", reply_markup=None)
        else:
            await cb.message.edit_text(text, parse_mode="HTML", reply_markup=None)
    except Exception:
        pass


@op_dp.callback_query(F.data.startswith("paid:"))
async def op_paid(cb: CallbackQuery):
    if not is_operator(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    pid = int(cb.data.split(":")[1])
    db = SessionLocal()
    try:
        p = db.get(QrPayment, pid)
        if not p or p.status != "pending":
            await cb.answer("Эта заявка уже обработана", show_alert=True)
            return
        p.status = "paid"
        p.paid_at = datetime.utcnow()
        # Вся сумма пока на плательщике — потом он может разделить её с друзьями
        db.add(QrDebt(payment_id=p.id, user_id=p.user_id, amount=p.amount, is_payer=True,
                      status="active", created_at=p.paid_at, confirmed_at=p.paid_at))
        db.commit()
        user = db.get(User, p.user_id)
        d = debt_breakdown(p.amount, p.paid_at)
        await _replace_text(cb, request_text(p, user) + f"\n\n✅ <b>Оплачено</b>. Должен вернуть: {money(d['total'])}")
        await cb.answer("Готово, человеку сообщили ✅")
        await _notify_user(user, "paid", amount=money(d["amount"]), fee=money(d["fee"]),
                           total=money(d["total"]), daily=money(d["daily"]))
    finally:
        db.close()


@op_dp.callback_query(F.data.startswith("reject:"))
async def op_reject(cb: CallbackQuery):
    if not is_operator(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    pid = int(cb.data.split(":")[1])
    db = SessionLocal()
    try:
        p = db.get(QrPayment, pid)
        if not p or p.status != "pending":
            await cb.answer("Эта заявка уже обработана", show_alert=True)
            return
        p.status = "rejected"
        db.commit()
        user = db.get(User, p.user_id)
        await _replace_text(cb, request_text(p, user) + "\n\n❌ <b>Отклонено</b>")
        await cb.answer("Отклонено")
        await _notify_user(user, "rejected", amount=money(p.amount))
    finally:
        db.close()


def _settle_kb(debt_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Долг погашен", callback_data=f"dsettle?:{debt_id}"),
    ]])


@op_dp.callback_query(F.data.startswith("dsettle?:"))
async def op_settle_ask(cb: CallbackQuery):
    """Защита от случайного нажатия: сначала переспрашиваем."""
    if not is_operator(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    did = int(cb.data.split(":")[1])
    await cb.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да, деньги получил", callback_data=f"dsettle:{did}"),
        InlineKeyboardButton(text="Нет", callback_data=f"dsettleno:{did}"),
    ]]))
    await cb.answer()


@op_dp.callback_query(F.data.startswith("dsettleno:"))
async def op_settle_no(cb: CallbackQuery):
    did = int(cb.data.split(":")[1])
    await cb.message.edit_reply_markup(reply_markup=_settle_kb(did))
    await cb.answer()


@op_dp.callback_query(F.data.startswith("dsettle:"))
async def op_settle(cb: CallbackQuery):
    if not is_operator(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    did = int(cb.data.split(":")[1])
    db = SessionLocal()
    try:
        debt = db.get(QrDebt, did)
        if not debt or debt.status != "active":
            await cb.answer("Этот долг уже закрыт", show_alert=True)
            return
        p = db.get(QrPayment, debt.payment_id)
        total = settle_debt(db, debt, datetime.utcnow())
        d = {"total": total}
        db.commit()
        user = db.get(User, debt.user_id)
        await _replace_text(cb, f"👤 {who(user, debt.user_id)}\n✅ <b>Долг погашен</b>: {money(d['total'])} · заявка #{p.id}")
        await cb.answer("Долг закрыт ✅")
        await _notify_user(user, "settled", total=money(d["total"]))
    finally:
        db.close()


# Кнопки из сообщений старой версии бота — просим обновить список
@op_dp.callback_query(F.data.startswith("settle"))
async def op_settle_legacy(cb: CallbackQuery):
    await cb.answer("Список устарел — нажмите «💰 Должники» ещё раз", show_alert=True)
