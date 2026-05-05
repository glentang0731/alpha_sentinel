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
    BUY      = "BUY"
    SELL     = "SELL"
    DEPOSIT  = "DEPOSIT"
    WITHDRAW = "WITHDRAW"


class Market(str, Enum):
    A_SHARE  = "A_SHARE"   # A股  — 人民币 CNY  → cash_cny
    HK_STOCK = "HK_STOCK"  # 港股  — 港币  HKD  → cash_usd (IBKR base currency)
    US_STOCK = "US_STOCK"  # 美股  — 美元  USD  → cash_usd


class Transaction(Base):
    __tablename__ = "transactions"

    id:            Mapped[int]     = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp:     Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    ticker:        Mapped[str]     = mapped_column(String(32), nullable=False, index=True)
    market:        Mapped[str]     = mapped_column(String(16), nullable=False, index=True)
    action:        Mapped[TradeAction] = mapped_column(SqlEnum(TradeAction, native_enum=False), nullable=False)
    price:         Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    shares:        Mapped[int]     = mapped_column(Integer, nullable=False)
    total_amount:  Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    # For HK_STOCK trades: rate used to convert HKD → USD for cash pool deduction.
    # Always 1.0 for A_SHARE and US_STOCK.
    exchange_rate: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False, default=Decimal("1.0"))

    __table_args__ = (
        CheckConstraint("shares >= 0",       name="ck_transactions_shares_non_negative"),
        CheckConstraint("price >= 0",        name="ck_transactions_price_non_negative"),
        CheckConstraint("total_amount >= 0", name="ck_transactions_total_amount_non_negative"),
        CheckConstraint("exchange_rate > 0", name="ck_transactions_exchange_rate_positive"),
    )


class Holding(Base):
    __tablename__ = "holdings"

    ticker:                Mapped[str]          = mapped_column(String(32), primary_key=True)
    market:                Mapped[str]          = mapped_column(String(16), primary_key=True)
    current_shares:        Mapped[int]          = mapped_column(Integer, nullable=False, default=0)
    net_invested_capital:  Mapped[Decimal]      = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    dynamic_cost_per_share: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)

    __table_args__ = (
        CheckConstraint("current_shares >= 0", name="ck_holdings_current_shares_non_negative"),
    )


class TriggerConfig(Base):
    """Per-holding absolute buy-trigger price set by the user via the UI.

    Keyed by (ticker, market) — same composite PK as Holding.
    absolute_buy_trigger: fire a 买入 alert when current_price falls to or below
    this price, regardless of the -10% pnl_ratio threshold.
    """

    __tablename__ = "trigger_config"

    ticker:               Mapped[str]          = mapped_column(String(32), primary_key=True)
    market:               Mapped[str]          = mapped_column(String(16), primary_key=True)
    absolute_buy_trigger: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)


class PortfolioState(Base):
    """Singleton row (id=1).

    V1.7 model: three pools.
      cash_cny      — A股券商，人民币
      cash_usd      — 海外券商（IBKR base currency USD），港股和美股共用
      cash_external — 外部金库 / 银行账户 / 已提现利润
    """

    __tablename__ = "portfolio_state"

    id:            Mapped[int]     = mapped_column(Integer, primary_key=True, default=1)
    cash_cny:      Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    cash_usd:      Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    cash_external: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))


def _run_migrations() -> None:
    """Idempotent, additive-only migrations for V1.5 → V1.7 upgrades."""
    with engine.begin() as conn:
        existing_tables = {
            row[0]
            for row in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
        }

        if "portfolio_state" in existing_tables:
            cols = {
                row[1]
                for row in conn.execute(text("PRAGMA table_info(portfolio_state)"))
            }

            # V1.5: cash_a_share → cash_cny
            if "cash_a_share" in cols and "cash_cny" not in cols:
                conn.execute(text(
                    "ALTER TABLE portfolio_state ADD COLUMN cash_cny NUMERIC(18,4) NOT NULL DEFAULT 0"
                ))
                conn.execute(text("UPDATE portfolio_state SET cash_cny = cash_a_share"))

            # V1.5: cash_hk_us → cash_usd (balance carried as-is; currency mismatch is user's responsibility)
            if "cash_hk_us" in cols and "cash_usd" not in cols:
                conn.execute(text(
                    "ALTER TABLE portfolio_state ADD COLUMN cash_usd NUMERIC(18,4) NOT NULL DEFAULT 0"
                ))
                conn.execute(text("UPDATE portfolio_state SET cash_usd = cash_hk_us"))

            # V1.5: external_safe_box → cash_external
            if "external_safe_box" in cols and "cash_external" not in cols:
                conn.execute(text(
                    "ALTER TABLE portfolio_state ADD COLUMN cash_external NUMERIC(18,4) NOT NULL DEFAULT 0"
                ))
                conn.execute(text("UPDATE portfolio_state SET cash_external = external_safe_box"))

            # V1.6: cash_hkd merges into cash_usd (if user had separate HKD pool, fold it in)
            if "cash_hkd" in cols and "cash_usd" in cols:
                conn.execute(text(
                    "UPDATE portfolio_state SET cash_usd = cash_usd + cash_hkd"
                ))

        # Migrate old market values in holdings / transactions
        for table in ("holdings", "transactions"):
            if table in existing_tables:
                conn.execute(text(f"UPDATE {table} SET market='HK_STOCK' WHERE market='HK_US'"))

        # Add exchange_rate column to transactions if missing (V1.7 addition)
        if "transactions" in existing_tables:
            t_cols = {
                row[1]
                for row in conn.execute(text("PRAGMA table_info(transactions)"))
            }
            if "exchange_rate" not in t_cols:
                conn.execute(text(
                    "ALTER TABLE transactions ADD COLUMN exchange_rate NUMERIC(18,6) NOT NULL DEFAULT 1.0"
                ))


def _seed_portfolio_state() -> None:
    """Ensure the PortfolioState singleton (id=1) exists with a committed row.

    This must run after create_all so the table exists.  Using a dedicated
    session with an explicit commit guarantees the row survives even when the
    very first request is a GET (which never calls db.commit() itself).
    """
    session = SessionLocal()
    try:
        if session.get(PortfolioState, 1) is None:
            session.add(PortfolioState(
                id=1,
                cash_cny=Decimal("0"),
                cash_usd=Decimal("0"),
                cash_external=Decimal("0"),
            ))
            session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def init_db() -> None:
    _run_migrations()
    Base.metadata.create_all(bind=engine)
    _seed_portfolio_state()
