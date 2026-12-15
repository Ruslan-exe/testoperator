"""
Excel-отчёт для оператора: кто сколько должен на сегодня + история погашенных.
Присылается в операторский бот по кнопке «💰 Должники».
"""
import os
import tempfile
from datetime import datetime, timedelta

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment

from models import QrPayment, QrDebt, User, QrGroup
from fees import debt_breakdown

TZ = timedelta(hours=5)  # Ташкент (UTC+5) — даты в отчёте в местном времени
HEAD_FILL = PatternFill("solid", fgColor="DDEBF7")
BOLD = Font(bold=True)


def _local(dt):
    return (dt + TZ).strftime("%d.%m.%Y %H:%M") if dt else ""


def _name(u: User | None) -> str:
    return (u.first_name or "") if u else ""


def _sheet(ws, headers, rows, money_cols, total_cols=()):
    ws.append(headers)
    for c in ws[1]:
        c.font = BOLD
        c.fill = HEAD_FILL
        c.alignment = Alignment(wrap_text=True, vertical="center")
    for r in rows:
        ws.append(r)
    last = ws.max_row
    if total_cols and rows:
        ws.append([])
        total_row = ["ИТОГО"] + [""] * (len(headers) - 1)
        ws.append(total_row)
        tr = ws.max_row
        ws.cell(tr, 1).font = BOLD
        for col in total_cols:
            letter = ws.cell(1, col).column_letter
            cell = ws.cell(tr, col, f"=SUM({letter}2:{letter}{last})")
            cell.font = BOLD
            cell.number_format = "#,##0"
    for col in money_cols:
        for row in ws.iter_rows(min_row=2, max_row=last, min_col=col, max_col=col):
            for c in row:
                c.number_format = "#,##0"
    widths = [22, 16, 15, 9, 17, 14, 12, 8, 13, 15, 16, 17, 10, 12]
    for i, w in enumerate(widths[: len(headers)], start=1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = w
    ws.freeze_panes = "A2"


def _group(db, p) -> str:
    g = db.get(QrGroup, p.group_id) if p.group_id else None
    return g.name if g else ""


def build_debtors_report(db) -> str:
    now = datetime.utcnow()
    wb = Workbook()

    # Лист 1 — должники на сегодня
    ws = wb.active
    ws.title = "Должники"
    active = (
        db.query(QrDebt).filter(QrDebt.status == "active", QrDebt.amount > 0)
        .order_by(QrDebt.payment_id, QrDebt.id).all()
    )
    rows = []
    for d in active:
        p = db.get(QrPayment, d.payment_id)
        u = db.get(User, d.user_id)
        b = debt_breakdown(d.amount, p.paid_at, now)
        rows.append([
            _name(u), ("@" + u.username) if u and u.username else "", (u.phone or "") if u else "",
            p.id, _local(p.paid_at), b["amount"], b["fee"], b["days"], b["interest"], b["total"],
            "плательщик" if d.is_payer else "доля друга", _group(db, p), d.id, "",
        ])
    _sheet(
        ws,
        ["Имя", "Username", "Телефон", "Заявка №", "Оплачено (дата)", "Сумма за него",
         "Комиссия", "Дней", "Набежало за дни", "Должен сегодня", "Кто", "Группа",
         "ID долга", "Погашен"],
        rows, money_cols=[6, 7, 9, 10], total_cols=[6, 7, 9, 10],
    )

    # Колонку «Погашен» оператор заполняет сам («да») и присылает файл обратно в бот
    if rows:
        paid_col = 14
        ws.cell(1, paid_col).fill = PatternFill("solid", fgColor="FFF2CC")
        for r in range(2, len(rows) + 2):
            ws.cell(r, paid_col).fill = PatternFill("solid", fgColor="FFF2CC")
        ws.cell(len(rows) + 5, 1, "Кто вернул деньги — впишите «да» в колонке «Погашен» и пришлите этот файл обратно в бот.").font = Font(italic=True)

    # Лист 2 — история погашенных
    ws2 = wb.create_sheet("Погашено")
    settled = db.query(QrDebt).filter(QrDebt.status == "settled").order_by(QrDebt.settled_at.desc()).all()
    rows2 = []
    for d in settled:
        p = db.get(QrPayment, d.payment_id)
        u = db.get(User, d.user_id)
        rows2.append([
            _name(u), ("@" + u.username) if u and u.username else "", (u.phone or "") if u else "",
            p.id, _local(p.paid_at), d.amount, _local(d.settled_at), d.settled_total or 0, _group(db, p),
        ])
    _sheet(
        ws2,
        ["Имя", "Username", "Телефон", "Заявка №", "Оплачено (дата)", "Сумма за него",
         "Погашено (дата)", "Вернул", "Группа"],
        rows2, money_cols=[6, 8], total_cols=[6, 8],
    )

    fname = f"Должники_{(now + TZ).strftime('%Y-%m-%d')}.xlsx"
    path = os.path.join(tempfile.mkdtemp(), fname)
    wb.save(path)
    return path
