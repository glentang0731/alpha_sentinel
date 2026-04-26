from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import Holding


logger = logging.getLogger("alpha_sentinel.rules")


@dataclass
class SentinelAlert:
    ticker: str
    latest_price: Decimal
    dynamic_cost_per_share: Decimal
    net_invested_capital: Decimal
    upside_ratio: Decimal
    message: str


ALERT_MESSAGE_TEMPLATE = (
    "该标的已触及 30% 盈利警戒线，且本金未收回，请立刻执行倒金字塔减仓，打造零成本心态！"
)


def evaluate_take_profit_rule(
    ticker: str,
    latest_price: Decimal,
    dynamic_cost_per_share: Decimal | None,
    net_invested_capital: Decimal,
) -> SentinelAlert | None:
    if dynamic_cost_per_share is None:
        return None
    if dynamic_cost_per_share <= 0:
        return None
    if net_invested_capital <= 0:
        return None

    upside_ratio = (latest_price - dynamic_cost_per_share) / dynamic_cost_per_share
    if upside_ratio >= Decimal("0.30"):
        message = f"[{ticker}] {ALERT_MESSAGE_TEMPLATE}"
        return SentinelAlert(
            ticker=ticker,
            latest_price=latest_price,
            dynamic_cost_per_share=dynamic_cost_per_share,
            net_invested_capital=net_invested_capital,
            upside_ratio=upside_ratio,
            message=message,
        )
    return None


def run_sentinel_scan(db: Session, latest_prices: dict[str, Decimal]) -> list[SentinelAlert]:
    holdings = db.scalars(select(Holding)).all()
    alerts: list[SentinelAlert] = []

    for holding in holdings:
        ticker = holding.ticker.upper()
        if ticker not in latest_prices:
            continue

        alert = evaluate_take_profit_rule(
            ticker=ticker,
            latest_price=Decimal(latest_prices[ticker]),
            dynamic_cost_per_share=(
                Decimal(holding.dynamic_cost_per_share)
                if holding.dynamic_cost_per_share is not None
                else None
            ),
            net_invested_capital=Decimal(holding.net_invested_capital),
        )
        if alert is None:
            continue

        logger.warning(
            "SentinelAlert | ticker=%s | latest_price=%s | dynamic_cost_per_share=%s | net_invested_capital=%s | upside_ratio=%.4f | message=%s",
            alert.ticker,
            alert.latest_price,
            alert.dynamic_cost_per_share,
            alert.net_invested_capital,
            float(alert.upside_ratio),
            alert.message,
        )
        alerts.append(alert)

    return alerts
