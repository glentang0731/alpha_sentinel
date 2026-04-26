from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum as SqlEnum,
    Integer,
    Numeric,
    String,
    create_engine,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


BASE_DIR = Path(__file__).resolve().parent.parent
DATABASE_URL = f"sqlite:///{BASE_DIR / 'alpha_sentinel.db'}"

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False},
    future=True,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class TradeAction(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    DEPOSIT = "DEPOSIT"
    WITHDRAW = "WITHDRAW"


class Market(str, Enum):
    HK_US = "HK_US"
    A_SHARE = "A_SHARE"


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    ticker: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    market: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    action: Mapped[TradeAction] = mapped_column(SqlEnum(TradeAction, native_enum=False), nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    shares: Mapped[int] = mapped_column(Integer, nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)

    __table_args__ = (
        CheckConstraint("shares >= 0", name="ck_transactions_shares_non_negative"),
        CheckConstraint("price >= 0", name="ck_transactions_price_non_negative"),
        CheckConstraint("total_amount >= 0", name="ck_transactions_total_amount_non_negative"),
    )


class Holding(Base):
    __tablename__ = "holdings"

    ticker: Mapped[str] = mapped_column(String(32), primary_key=True)
    market: Mapped[str] = mapped_column(String(16), primary_key=True)
    current_shares: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    net_invested_capital: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    dynamic_cost_per_share: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)

    __table_args__ = (
        CheckConstraint("current_shares >= 0", name="ck_holdings_current_shares_non_negative"),
    )


class PortfolioState(Base):
    """Singleton row (id=1) storing the three global cash pools."""

    __tablename__ = "portfolio_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    cash_hk_us: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    cash_a_share: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    external_safe_box: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))


def init_db() -> None:
    Base.metadata.create_all(bind=engine)
