from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


CASH_ACTIONS  = {"DEPOSIT", "WITHDRAW"}
TRADE_ACTIONS = {"BUY", "SELL"}


class TradeRequest(BaseModel):
    action: Literal["buy", "sell", "BUY", "SELL", "deposit", "DEPOSIT", "withdraw", "WITHDRAW"]
    market: Literal[
        "A_SHARE",  "a_share",
        "HK_STOCK", "hk_stock",
        "US_STOCK", "us_stock",
    ]
    ticker: str | None = Field(None, min_length=1, max_length=32)
    price:  Decimal    = Field(..., ge=0, description="Per-share price for BUY/SELL; cash amount for DEPOSIT/WITHDRAW")
    shares: int | None = Field(None, gt=0)
    # For HK_STOCK BUY/SELL: HKD per 1 USD (e.g. 7.82).
    # Cash pool deduction = total_amount_hkd / exchange_rate → USD.
    # Ignored (defaults to 1.0) for A_SHARE, US_STOCK, and all cash actions.
    exchange_rate: Decimal = Field(default=Decimal("1.0"), gt=0)
    timestamp: datetime | None = None

    @field_validator("ticker")
    @classmethod
    def normalize_ticker(cls, value: str | None) -> str | None:
        return value.strip().upper() if value else value

    @field_validator("action")
    @classmethod
    def normalize_action(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("market")
    @classmethod
    def normalize_market(cls, value: str) -> str:
        return value.strip().upper()

    @model_validator(mode="after")
    def validate_trade_fields(self) -> "TradeRequest":
        if self.action in TRADE_ACTIONS:
            if not self.ticker:
                raise ValueError("ticker is required for BUY/SELL actions")
            if not self.shares:
                raise ValueError("shares is required for BUY/SELL actions")
        return self


class HoldingSnapshot(BaseModel):
    """Holding snapshot.

    The first five fields are the immutable ledger truth read from `holdings`.
    The trailing three (current_price, current_value, pnl_ratio) are *enrichment*
    populated by the quote service in main.py — they are never persisted and are
    always None when the quote service is offline or the ticker is unavailable.
    """

    model_config = ConfigDict(from_attributes=True)

    ticker:                 str
    market:                 str
    current_shares:         int
    net_invested_capital:   Decimal
    dynamic_cost_per_share: Decimal | None

    # ── V1.8 / V1.9 enrichment (read-only, never persisted) ─────────────────
    current_price: Decimal | None = None  # native currency per share
    current_value: Decimal | None = None  # current_price * current_shares (native)
    pnl_ratio:     Decimal | None = None  # (price − cost) / cost, None for zero-cost holdings
    name:          str | None     = None  # company short name from yfinance (cached indefinitely)
    is_strategic:          bool           = False # V1.10 — strategic immunity (zero-cost core position)
    absolute_buy_trigger:  Decimal | None = None  # V1.10 — user-defined absolute floor price


class SetTriggerRequest(BaseModel):
    """Payload for POST /api/set_trigger."""

    ticker:               str     = Field(..., min_length=1, max_length=32)
    market:               Literal[
        "A_SHARE",  "a_share",
        "HK_STOCK", "hk_stock",
        "US_STOCK", "us_stock",
    ]
    absolute_buy_trigger: Decimal = Field(..., gt=0, description="Fire a 买入 alert when price ≤ this value")

    @field_validator("ticker")
    @classmethod
    def normalize_ticker(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("market")
    @classmethod
    def normalize_market(cls, v: str) -> str:
        return v.strip().upper()


class SetTriggerResponse(BaseModel):
    ticker:               str
    market:               str
    absolute_buy_trigger: Decimal
    message:              str


class PortfolioStateSnapshot(BaseModel):
    """V1.7: three pools — CNY (A股), USD (海外券商, 港股+美股共用), external (金库)."""
    model_config = ConfigDict(from_attributes=True)

    cash_cny:      Decimal
    cash_usd:      Decimal
    cash_external: Decimal


class AccountStatusResponse(BaseModel):
    """Combined snapshot returned by GET /api/account/status."""

    cash_cny:      Decimal
    cash_usd:      Decimal
    cash_external: Decimal
    holdings:      list[HoldingSnapshot]


class PortfolioSummaryResponse(BaseModel):
    """Full-portfolio CNY-normalised summary (excludes cash_external).

    Conversion logic:
        A股 holdings  → current_value (native CNY)
        HK股 holdings → current_value (HKD) × hkd_cny_rate
        美股 holdings → current_value (USD) × usd_cny_rate
        cash_usd      → cash_usd × usd_cny_rate
        cash_cny      → as-is

    hkd_cny_rate is derived as usd_cny_rate / hkd_usd_rate (default 7.80).
    Holdings with no live current_price are excluded and counted separately.
    """
    usd_cny_rate:         Decimal
    hkd_cny_rate:         Decimal

    # Raw cash pools (for reference)
    cash_cny_native:      Decimal
    cash_usd_native:      Decimal

    # CNY-equivalent components
    cash_total_cny:       Decimal
    holdings_ashare_cny:  Decimal
    holdings_hkstock_cny: Decimal
    holdings_usstock_cny: Decimal
    holdings_total_cny:   Decimal

    # Aggregates
    total_cny:            Decimal
    position_ratio:       Decimal   # 0–1
    cash_ratio:           Decimal   # 0–1

    # Data quality
    holdings_with_price:  int
    holdings_no_price:    int


class WatchlistNode(BaseModel):
    """Single price-ladder node for one watchlist entry."""
    price:        Decimal
    label:        str
    percent:      int
    is_triggered: bool
    gap_pct:      float | None = None   # (current_price - node_price) / node_price * 100


class WatchlistEntry(BaseModel):
    """One ticker in the radar watchlist, enriched with current price."""
    ticker:        str
    name:          str
    market:        str
    current_price: Decimal | None
    nodes:         list[WatchlistNode]


class WatchlistResponse(BaseModel):
    entries: list[WatchlistEntry]


class TradeResponse(BaseModel):
    transaction_id:         int
    transaction_timestamp:  datetime
    portfolio_state:        PortfolioStateSnapshot
    holding:                HoldingSnapshot | None = None
    message:                str
