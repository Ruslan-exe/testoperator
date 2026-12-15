from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from config import DATABASE_URL
from models import Base

engine = create_engine(
    DATABASE_URL,
    # Держим небольшой пул живых соединений и проверяем их перед использованием:
    # без этого после простоя первый запрос к облачному Postgres падает/тормозит.
    pool_pre_ping=True,
    pool_size=5,
    max_overflow=5,
    pool_recycle=1800,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def init_db():
    Base.metadata.create_all(bind=engine)
    _migrate()
    _widen_user_ids()
    _migrate_qr_debts()


def _migrate_qr_debts():
    """Старые оплаты по QR (до деления с друзьями) не имели строк долга —
    создаём плательщику строку на всю сумму, с тем же статусом."""
    from models import QrPayment, QrDebt
    db = SessionLocal()
    try:
        have = {r[0] for r in db.query(QrDebt.payment_id).distinct().all()}
        for p in db.query(QrPayment).filter(QrPayment.status.in_(["paid", "settled"])).all():
            if p.id in have:
                continue
            db.add(QrDebt(
                payment_id=p.id, user_id=p.user_id, amount=p.amount, is_payer=True,
                status="settled" if p.status == "settled" else "active",
                created_at=p.paid_at, settled_at=p.settled_at, settled_total=p.settled_total,
            ))
        db.commit()
    finally:
        db.close()


def _migrate():
    """Мини-миграция: create_all не добавляет новые колонки в уже
    существующие таблицы, поэтому добавляем их вручную, если их нет."""
    from sqlalchemy import text, inspect

    inspector = inspect(engine)
    tables = inspector.get_table_names()

    def add_column_if_missing(table: str, column: str, ddl: str):
        if table not in tables:
            return
        cols = {c["name"] for c in inspector.get_columns(table)}
        if column not in cols:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {ddl}"))

    add_column_if_missing("users", "lang", "lang VARCHAR DEFAULT 'ru'")
    add_column_if_missing("users", "referred_by", "referred_by INTEGER")
    add_column_if_missing("participants", "confirmed", "confirmed BOOLEAN DEFAULT 0")
    add_column_if_missing("qr_payments", "group_id", "group_id INTEGER")

    # Индексы: create_all не добавляет их в уже существующие таблицы,
    # поэтому досоздаём недостающие (безопасно повторять при каждом старте).
    for table in Base.metadata.sorted_tables:
        if table.name not in tables:
            continue
        existing = {ix["name"] for ix in inspector.get_indexes(table.name)}
        for ix in table.indexes:
            if ix.name not in existing:
                ix.create(bind=engine, checkfirst=True)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Все колонки, где хранится telegram id пользователя
_USER_ID_COLUMNS = [
    ("friendships", "user_id"), ("friendships", "friend_id"),
    ("bills", "creator_id"), ("participants", "user_id"), ("item_shares", "user_id"),
    ("qr_payments", "user_id"), ("qr_debts", "user_id"),
    ("qr_groups", "created_by"), ("qr_group_members", "user_id"),
    ("users", "referred_by"), ("users", "id"),
]


def _widen_user_ids():
    """У новых аккаунтов Telegram id больше 2 147 483 647 и не помещается в
    INTEGER — такой человек не мог зарегистрироваться (бот молчал, приложение
    падало). Переводим колонки в BIGINT. Только для Postgres; безопасно
    повторять при каждом старте (уже широкие колонки пропускаются)."""
    if not DATABASE_URL.startswith("postgres"):
        return
    from sqlalchemy import text
    with engine.begin() as conn:
        rows = conn.execute(text(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND data_type = 'integer'"
        )).fetchall()
        narrow = {(r[0], r[1]) for r in rows}
        for table, col in _USER_ID_COLUMNS:
            if (table, col) in narrow:
                conn.execute(text(f'ALTER TABLE "{table}" ALTER COLUMN "{col}" TYPE BIGINT'))
