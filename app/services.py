from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import Holding, Market, PortfolioState, TradeAction, Transaction
from app.schemas import TradeRequest


FOUR_DP = Decimal("0.0001")
SIX_DP = Decimal("0.000001")
ZERO = Decimal("0")

CASH_TICKER = "CASH"


class TradeValidationError(Exception):
    pass


def quantize_money(value: Decimal) -> Decimal:
    return value.quantize(FOUR_DP, rounding=ROUND_HALF_UP)


def quantize_cost(value: Decimal) -> Decimal:
    return value.quantize(SIX_DP, rounding=ROUND_HALF_UP)


def recompute_dynamic_cost(current_shares: int, net_invested_capital: Decimal) -> Decimal | None:
    if current_shares <= 0:
        return None
    return quantize_cost(net_invested_capital / Decimal(current_shares))


def _get_market_cash(state: PortfolioState, market: Market) -> Decimal:
    if market == Market.HK_US:
        return Decimal(state.cash_hk_us)
    return Decimal(state.cash_a_share)


def _set_market_cash(state: PortfolioState, market: Market, value: Decimal) -> None:
    if market == Market.HK_US:
        state.cash_hk_us = value
    else:
        state.cash_a_share = value


def get_or_create_portfolio_state(db: Session) -> PortfolioState:
    state = db.get(PortfolioState, 1)
    if state is None:
        state = PortfolioState(
            id=1,
            cash_hk_us=ZERO,
            cash_a_share=ZERO,
            external_safe_box=ZERO,
        )
        db.add(state)
        db.flush()
    return state


def apply_trade(db: Session, payload: TradeRequest) -> tuple[Transaction, Holding | None]:
    action = TradeAction(payload.action)
    market = Market(payload.market)
    trade_time = payload.timestamp or datetime.utcnow()
    state = get_or_create_portfolio_state(db)

    # ── DEPOSIT / WITHDRAW ────────────────────────────────────────────────────
    if action in (TradeAction.DEPOSIT, TradeAction.WITHDRAW):
        amount = quantize_money(Decimal(payload.price))
        cash = _get_market_cash(state, market)

        if action == TradeAction.DEPOSIT:
            # Move funds from external safe box → brokerage cash pool.
            # No floor check on external_safe_box so users can seed initial capital.
            state.external_safe_box = quantize_money(Decimal(state.external_safe_box) - amount)
            _set_market_cash(state, market, quantize_money(cash + amount))
        else:  # WITHDRAW
            if cash < amount:
                market_label = "港美股" if market == Market.HK_US else "A股"
                raise TradeValidationError(
                    f"{market_label}资金池余额不足：可用 {cash}，需要 {amount}"
                )
            _set_market_cash(state, market, quantize_money(cash - amount))
            state.external_safe_box = quantize_money(Decimal(state.external_safe_box) + amount)

        transaction = Transaction(
            timestamp=trade_time,
            ticker=CASH_TICKER,
            market=market.value,
            action=action,
            price=amount,
            shares=0,
            total_amount=amount,
        )
        db.add(transaction)
        db.flush()
        db.refresh(transaction)
        db.refresh(state)
        return transaction, None

    # ── BUY / SELL ────────────────────────────────────────────────────────────
    price = quantize_money(Decimal(payload.price))
    shares = int(payload.shares)
    total_amount = quantize_money(price * Decimal(shares))

    holding = db.get(Holding, (payload.ticker, market.value))
    if holding is None:
        holding = Holding(
            ticker=payload.ticker,
            market=market.value,
            current_shares=0,
            net_invested_capital=ZERO,
            dynamic_cost_per_share=None,
        )
        db.add(holding)
        db.flush()

    cash = _get_market_cash(state, market)

    if action == TradeAction.BUY:
        if cash < total_amount:
            market_label = "港美股" if market == Market.HK_US else "A股"
            raise TradeValidationError(
                f"{market_label}资金池余额不足：可用 {cash}，需要 {total_amount}"
            )
        holding.current_shares += shares
        holding.net_invested_capital = quantize_money(Decimal(holding.net_invested_capital) + total_amount)
        _set_market_cash(state, market, quantize_money(cash - total_amount))

    else:  # SELL
        if holding.current_shares < shares:
            raise TradeValidationError(
                f"{payload.ticker} 持仓不足：当前 {holding.current_shares} 股，欲卖 {shares} 股"
            )
        holding.current_shares -= shares
        holding.net_invested_capital = quantize_money(Decimal(holding.net_invested_capital) - total_amount)
        _set_market_cash(state, market, quantize_money(cash + total_amount))

    holding.dynamic_cost_per_share = (
        None
        if holding.current_shares == 0
        else recompute_dynamic_cost(holding.current_shares, Decimal(holding.net_invested_capital))
    )

    transaction = Transaction(
        timestamp=trade_time,
        ticker=payload.ticker,
        market=market.value,
        action=action,
        price=price,
        shares=shares,
        total_amount=total_amount,
    )
    db.add(transaction)
    db.flush()
    db.refresh(transaction)
    db.refresh(holding)
    db.refresh(state)
    return transaction, holding


def get_holding(db: Session, ticker: str, market: str) -> Holding | None:
    return db.get(Holding, (ticker.upper(), market.upper()))


def get_all_holdings(db: Session) -> list[Holding]:
    statement = select(Holding).order_by(Holding.market, Holding.ticker)
    return list(db.scalars(statement).all())


def get_portfolio_state(db: Session) -> PortfolioState:
    return get_or_create_portfolio_state(db)
