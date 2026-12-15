"""
Модель данных.

Инвариант продукта («общая сумма всегда должна сходиться») обеспечивается
не здесь, а в splitter.py — но именно здесь заложена структура, которая
это делает возможным: чек -> позиции -> доли участников на КАЖДУЮ позицию
(а не на чек в целом), плюс отдельно налог/сервисный сбор, которые
раскладываются пропорционально.
"""
from datetime import datetime
from sqlalchemy import (
    Column, Integer, BigInteger, String, Float, DateTime, ForeignKey, Boolean
)
from sqlalchemy.orm import declarative_base, relationship

Base = declarative_base()


class User(Base):
    __tablename__ = "users"

    # BigInteger: у новых аккаунтов Telegram id больше 2 147 483 647 — в обычный Integer не влезает
    id = Column(BigInteger, primary_key=True, autoincrement=False)  # это же telegram_id; ОТРИЦАТЕЛЬНЫЕ id — гости без Telegram
    phone = Column(String, nullable=True)
    first_name = Column(String, nullable=True)
    username = Column(String, nullable=True)
    lang = Column(String, default="ru")  # ru | uz | en — язык интерфейса
    referred_by = Column(BigInteger, nullable=True)  # telegram_id пригласившего (реферальная система)
    created_at = Column(DateTime, default=datetime.utcnow)


class Friendship(Base):
    """Связь "друзья" — создаётся по реферальной ссылке или автоматически,
    когда люди делят один счёт. Хранится одна строка на пару (обе стороны)."""
    __tablename__ = "friendships"

    id = Column(Integer, primary_key=True)
    user_id = Column(BigInteger, ForeignKey("users.id"), index=True)
    friend_id = Column(BigInteger, ForeignKey("users.id"), index=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class Bill(Base):
    __tablename__ = "bills"

    id = Column(Integer, primary_key=True)
    creator_id = Column(BigInteger, ForeignKey("users.id"), index=True)
    title = Column(String, default="Счёт")
    currency = Column(String, default="UZS")

    subtotal = Column(Float, default=0.0)   # сумма позиций без налога/сервиса
    tax = Column(Float, default=0.0)
    service_fee = Column(Float, default=0.0)
    total = Column(Float, default=0.0)      # итог по чеку (то, что реально нужно закрыть)

    raw_ocr_json = Column(String, nullable=True)  # сырой ответ vision-модели, для отладки качества
    status = Column(String, default="draft")  # draft -> splitting -> closed
    created_at = Column(DateTime, default=datetime.utcnow)

    items = relationship("Item", back_populates="bill", cascade="all, delete-orphan")
    participants = relationship("Participant", back_populates="bill", cascade="all, delete-orphan")


class Item(Base):
    __tablename__ = "items"

    id = Column(Integer, primary_key=True)
    bill_id = Column(Integer, ForeignKey("bills.id"), index=True)
    name = Column(String)
    qty = Column(Float, default=1.0)
    unit_price = Column(Float, default=0.0)
    total_price = Column(Float, default=0.0)  # qty * unit_price (или как в чеке, если не сходится)

    bill = relationship("Bill", back_populates="items")
    shares = relationship("ItemShare", back_populates="item", cascade="all, delete-orphan")


class Participant(Base):
    """Кто из пользователей Telegram участвует в этом конкретном счёте."""
    __tablename__ = "participants"

    id = Column(Integer, primary_key=True)
    bill_id = Column(Integer, ForeignKey("bills.id"), index=True)
    user_id = Column(BigInteger, ForeignKey("users.id"), index=True)
    display_name = Column(String, nullable=True)
    # Антифрод: участник подтвердил свой выбор позиций. Любое изменение
    # позиций счёта (создателем) сбрасывает подтверждения у ВСЕХ.
    confirmed = Column(Boolean, default=False)

    bill = relationship("Bill", back_populates="participants")


class ItemShare(Base):
    """
    Доля конкретного участника в конкретной позиции чека.
    weight позволяет делить одну позицию не только поровну, но и, например,
    2 к 1 (кто-то съел половину блюда, а не долю 1/N) — задел под 'умный' делёж.
    """
    __tablename__ = "item_shares"

    id = Column(Integer, primary_key=True)
    item_id = Column(Integer, ForeignKey("items.id"), index=True)
    user_id = Column(BigInteger, ForeignKey("users.id"), index=True)
    weight = Column(Float, default=1.0)

    item = relationship("Item", back_populates="shares")


class QrPayment(Base):
    """
    Заявка «оплатите за меня по QR».

    Жизнь заявки (status):
      pending  — человек отправил QR и сумму, ждём оператора
      paid     — оператор оплатил и нажал «Оплатил». С этого момента идёт долг
      rejected — оператор отклонил (например, QR не читается)
      settled  — человек вернул всё, оператор нажал «Долг погашен»

    Сумму долга НЕ храним — она каждый раз считается заново в fees.py
    от amount и paid_at (так она сама растёт по дням). При погашении
    фиксируем итог в settled_total, чтобы осталась история.
    """
    __tablename__ = "qr_payments"

    id = Column(Integer, primary_key=True)
    user_id = Column(BigInteger, ForeignKey("users.id"), index=True)
    bill_id = Column(Integer, ForeignKey("bills.id"), nullable=True)  # если оплата из конкретного счёта
    group_id = Column(Integer, ForeignKey("qr_groups.id"), nullable=True)  # если оплата от группы
    amount = Column(Integer)                    # сколько оплатить (сум) — подтверждено человеком
    fee = Column(Integer, default=0)            # разовая комиссия, посчитана при создании
    qr_text = Column(String, nullable=True)     # что зашито в QR (ссылка Payme/Click/…), если считали
    photo_file_id = Column(String, nullable=True)  # фото QR в Telegram (у операторского бота)
    status = Column(String, default="pending", index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    paid_at = Column(DateTime, nullable=True)      # с этого момента считаются дни
    settled_at = Column(DateTime, nullable=True)
    settled_total = Column(Integer, nullable=True)  # сколько человек вернул в итоге


class QrDebt(Base):
    """
    Долг конкретного человека по оплате QR. Деление счёта с друзьями — это
    просто несколько таких строк у одной оплаты.

      • Когда оператор нажал «Оплатил», у плательщика появляется строка на всю сумму.
      • Плательщик делит счёт: другу создаётся строка status=pending («подтверди долю»).
      • Друг подтвердил → его строка active, а сумма плательщика уменьшается на столько же.
      • У каждого своя комиссия и свои проценты по дням — считаются в fees.py от amount.

    status: pending (ждёт подтверждения) | active (должен) | declined | cancelled | settled
    """
    __tablename__ = "qr_debts"

    id = Column(Integer, primary_key=True)
    payment_id = Column(Integer, ForeignKey("qr_payments.id"), index=True)
    user_id = Column(BigInteger, ForeignKey("users.id"), index=True)
    amount = Column(Integer)                 # доля этого человека (сум)
    is_payer = Column(Boolean, default=False)
    status = Column(String, default="active", index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    confirmed_at = Column(DateTime, nullable=True)
    settled_at = Column(DateTime, nullable=True)
    settled_total = Column(Integer, nullable=True)  # сколько вернул в итоге


class QrGroup(Base):
    """
    Группа для совместных оплат по QR. Каждый участник сам ставит свой лимит —
    сколько он готов взять на себя. Общий лимит группы = сумма лимитов.
    Оплатить по QR «от группы» можно только в пределах свободного лимита.
    """
    __tablename__ = "qr_groups"

    id = Column(Integer, primary_key=True)
    name = Column(String)
    created_by = Column(BigInteger, ForeignKey("users.id"))
    created_at = Column(DateTime, default=datetime.utcnow)


class QrGroupMember(Base):
    __tablename__ = "qr_group_members"

    id = Column(Integer, primary_key=True)
    group_id = Column(Integer, ForeignKey("qr_groups.id"), index=True)
    user_id = Column(BigInteger, ForeignKey("users.id"), index=True)
    limit_amount = Column(Integer, default=0)   # сколько этот человек готов взять на себя (сум)
    joined_at = Column(DateTime, default=datetime.utcnow)
