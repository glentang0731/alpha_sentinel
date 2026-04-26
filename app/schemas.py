from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


CASH_ACTIONS = {"DEPOSIT", "WITHDRAW"}
TRADE_ACTIONS = {"BUY", "SELL"}


class TradeRequest(BaseModel):
    action: Literal["buy", "sell", "BUY", "SELL", "deposit", "DEPOSIT", "withdraw", "WITHDRAW"]
    market: Literal["HK_US", "A_SHARE", "hk_us", "a_share"]
    ticker: str | None = Field(None, min_length=1, max_length=32)
    price: Decimal = Field(..., ge=0, description="Per-share price for BUY/SELL; total cash amount for DEPOSIT/WITHDRAW")
    shares: int | None = Field(None, gt=0)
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
    model_config = ConfigDict(from_attributes=True)

    ticker: str
    market: str
    current_shares: int
    net_invested_capital: Decimal
    dynamic_cost_per_share: Decimal | None


class PortfolioStateSnapshot(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    cash_hk_us: Decimal
    cash_a_share: Decimal
    external_safe_box: Decimal


class TradeResponse(BaseModel):
    transaction_id: int
    transaction_timestamp: datetime
    portfolio_state: PortfolioStateSnapshot
    holding: HoldingSnapshot | None = None
    message: str
