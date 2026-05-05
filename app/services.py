from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from threading import Lock
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import Holding, Market, PortfolioState, TradeAction, Transaction, TriggerConfig
from app.schemas import HoldingSnapshot, SetTriggerRequest, TradeRequest

# yfinance is optional; the system degrades gracefully (returns no quotes) if absent.
try:
    import yfinance as yf
    _YF_AVAILABLE = True
except Exception:  # pragma: no cover
    _YF_AVAILABLE = False

logger = logging.getLogger(__name__)


FOUR_DP = Decimal("0.0001")
SIX_DP  = Decimal("0.000001")
ZERO    = Decimal("0")
ONE     = Decimal("1")

CASH_TICKER = "CASH"

MARKET_LABELS: dict[Market, str] = {
    Market.A_SHARE:  "A股 (CNY)",
    Market.HK_STOCK: "港股 (HKD→USD)",
    Market.US_STOCK: "美股 (USD)",
}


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


def _overseas(market: Market) -> bool:
    """True for markets whose cash pool is cash_usd (IBKR base currency)."""
    return market in (Market.HK_STOCK, Market.US_STOCK)


def _get_market_cash(state: PortfolioState, market: Market) -> Decimal:
    if market == Market.A_SHARE:
        return Decimal(state.cash_cny)
    return Decimal(state.cash_usd)  # HK_STOCK and US_STOCK both use overseas USD pool


def _set_market_cash(state: PortfolioState, market: Market, value: Decimal) -> None:
    if market == Market.A_SHARE:
        state.cash_cny = value
    else:
        state.cash_usd = value  # HK_STOCK and US_STOCK


def _cash_delta(total_native: Decimal, market: Market, exchange_rate: Decimal) -> Decimal:
    """Convert a native-currency trade amount to the cash pool currency.

    A_SHARE  : CNY → CNY  (rate = 1, no conversion)
    HK_STOCK : HKD → USD  (rate = HKD per 1 USD, e.g. 7.82)
    US_STOCK : USD → USD  (rate = 1, no conversion)
    """
    if market == Market.HK_STOCK:
        return quantize_money(total_native / exchange_rate)
    return total_native


def get_or_create_portfolio_state(db: Session) -> PortfolioState:
    state = db.get(PortfolioState, 1)
    if state is None:
        state = PortfolioState(
            id=1,
            cash_cny=ZERO,
            cash_usd=ZERO,
            cash_external=ZERO,
        )
        db.add(state)
        db.flush()
    return state


def apply_trade(db: Session, payload: TradeRequest) -> tuple[Transaction, Holding | None]:
    action        = TradeAction(payload.action)
    market        = Market(payload.market)
    exchange_rate = Decimal(str(payload.exchange_rate))
    trade_time    = payload.timestamp or datetime.utcnow()
    state         = get_or_create_portfolio_state(db)
    label         = MARKET_LABELS[market]

    # ── DEPOSIT / WITHDRAW ────────────────────────────────────────────────────
    # Amount is always in the pool's native currency:
    #   A_SHARE  → CNY   HK_STOCK / US_STOCK → USD (IBKR base currency)
    # exchange_rate is not applied to deposits/withdrawals.
    if action in (TradeAction.DEPOSIT, TradeAction.WITHDRAW):
        amount = quantize_money(Decimal(payload.price))
        cash   = _get_market_cash(state, market)

        if action == TradeAction.DEPOSIT:
            state.cash_external = quantize_money(Decimal(state.cash_external) - amount)
            _set_market_cash(state, market, quantize_money(cash + amount))
        else:  # WITHDRAW
            if cash < amount:
                raise TradeValidationError(
                    f"{label} 资金池余额不足：可用 {cash}，需要 {amount}"
                )
            _set_market_cash(state, market, quantize_money(cash - amount))
            state.cash_external = quantize_money(Decimal(state.cash_external) + amount)

        transaction = Transaction(
            timestamp=trade_time,
            ticker=CASH_TICKER,
            market=market.value,
            action=action,
            price=amount,
            shares=0,
            total_amount=amount,
            exchange_rate=ONE,
        )
        db.add(transaction)
        db.flush()
        db.refresh(transaction)
        db.refresh(state)
        return transaction, None

    # ── BUY / SELL ────────────────────────────────────────────────────────────
    price        = quantize_money(Decimal(payload.price))
    shares       = int(payload.shares)
    total_native = quantize_money(price * Decimal(shares))   # in native currency (HKD / USD / CNY)
    cash_change  = _cash_delta(total_native, market, exchange_rate)  # in pool currency (USD or CNY)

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
        if cash < cash_change:
            raise TradeValidationError(
                f"{label} 海外资金池 (USD) 余额不足：可用 ${cash}，"
                f"需要 ${cash_change}（{total_native} HKD ÷ {exchange_rate}）"
                if market == Market.HK_STOCK else
                f"{label} 资金池余额不足：可用 {cash}，需要 {cash_change}"
            )
        # Asset ledger: always tracks in native currency
        holding.current_shares      += shares
        holding.net_invested_capital = quantize_money(
            Decimal(holding.net_invested_capital) + total_native
        )
        # Cash pool: deducted in pool currency
        _set_market_cash(state, market, quantize_money(cash - cash_change))

    else:  # SELL
        if holding.current_shares < shares:
            raise TradeValidationError(
                f"{payload.ticker} 持仓不足：当前 {holding.current_shares} 股，欲卖 {shares} 股"
            )
        holding.current_shares      -= shares
        holding.net_invested_capital = quantize_money(
            Decimal(holding.net_invested_capital) - total_native
        )
        _set_market_cash(state, market, quantize_money(cash + cash_change))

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
        total_amount=total_native,
        exchange_rate=exchange_rate if market == Market.HK_STOCK else ONE,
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


# ═══════════════════════════════════════════════════════════════════════════
# V1.8 / V1.9 — Live quote enrichment layer (read-only, never persisted)
# ═══════════════════════════════════════════════════════════════════════════

# Discipline signal thresholds
PNL_TAKE_PROFIT = Decimal("0.30")   # ≥ +30% → 止盈触发
PNL_BUY_SIGNAL  = Decimal("-0.10")  # ≤ −10% → 买入触发

# Price cache: symbol → (price, fetched_at)  — 60-second TTL
_QUOTE_CACHE: dict[str, tuple[Decimal, datetime]] = {}
_QUOTE_CACHE_TTL = timedelta(seconds=60)

# Name cache: symbol → shortName  — no TTL (company names don't change)
_NAME_CACHE: dict[str, str] = {}

# V1.10 — Local asset name overrides (yahoo symbol → display name).
# Entries here take priority over yfinance shortName. Add or edit freely.
LOCAL_ASSET_MAP: dict[str, str] = {
    "159509.SZ": "纳指科技ETF",
    "0100.HK":   "MINIMAX-W",
    "2400.HK":   "心动公司",
    "9992.HK":   "泡泡玛特",
    "GOOG":      "Alphabet (谷歌)",
}

# V1.10 — Strategic core positions immune to take-profit signals.
# Per Alpha Sentinel Constitution §2.2 (Zero-Cost Immunity): once an asset's
# dynamic cost reaches zero or below, it is elevated to strategic status and
# permanently exempt from the +30% 止盈触发 rule. Add yahoo symbols here.
STRATEGIC_ASSETS: set[str] = {
    "0100.HK",   # MINIMAX-W — zero-cost AI infrastructure core position
}

_QUOTE_CACHE_LOCK        = Lock()
_QUOTE_FETCH_TIMEOUT_SEC = 15.0   # per-symbol hard cap (cold yfinance fetch can be slow)
_QUOTE_BATCH_TIMEOUT_SEC = 30.0   # whole-batch cap; watchlist-only tickers never warm the cache


def to_yahoo_symbol(ticker: str, market: str) -> str:
    """Map an internal (ticker, market) pair to a Yahoo Finance symbol.

    US_STOCK : passthrough              GOOG  → GOOG
    HK_STOCK : strip leading zeros + .HK  09992 → 9992.HK
    A_SHARE  : leading-digit heuristic  600519 → 600519.SS
                                        159509 → 159509.SZ
                                        832000 → 832000.BJ
    """
    t = ticker.strip().upper()
    if not t or t == CASH_TICKER:
        return t

    if market == Market.US_STOCK.value:
        return t

    if market == Market.HK_STOCK.value:
        if t.endswith(".HK"):
            return t
        # Yahoo Finance requires exactly 4-digit HK codes.
        # Strip all leading zeros first via int(), then zero-pad back to 4 digits.
        # 09992 → int → 9992 → zfill(4) → "9992.HK"
        # 00100 → int → 100  → zfill(4) → "0100.HK"
        # 00700 → int → 700  → zfill(4) → "0700.HK"
        try:
            return f"{str(int(t)).zfill(4)}.HK"
        except ValueError:
            return f"{t}.HK"

    if market == Market.A_SHARE.value:
        if t.endswith((".SS", ".SZ", ".BJ")):
            return t
        first = t[:1]
        if first == "6":
            return f"{t}.SS"
        if first in ("0", "1", "3"):
            return f"{t}.SZ"
        if first in ("4", "8"):
            return f"{t}.BJ"
        return f"{t}.SS"

    return t


def _fetch_single_quote(yahoo_symbol: str) -> tuple[Decimal | None, str | None]:
    """Fetch price (60s TTL) and company name (permanent cache) for one symbol.

    Returns (price, name). Either may be None on failure.
    On network/rate-limit errors the last known stale price is returned so the
    UI degrades gracefully instead of blanking out all quote columns.
    """
    if not _YF_AVAILABLE or not yahoo_symbol:
        return None, None

    now = datetime.utcnow()

    # Read both caches under a single lock acquisition.
    with _QUOTE_CACHE_LOCK:
        cached_price = _QUOTE_CACHE.get(yahoo_symbol)
        cached_name  = _NAME_CACHE.get(yahoo_symbol)

    # Fresh cache hit — no network needed.
    if cached_price and (now - cached_price[1]) < _QUOTE_CACHE_TTL:
        return cached_price[0], cached_name

    # Stale price we can fall back to if the live fetch fails.
    stale_price: Decimal | None = cached_price[0] if cached_price else None

    try:
        yt = yf.Ticker(yahoo_symbol)
        price: float | None = None
        name:  str | None   = cached_name  # keep previously fetched name if any

        # ── Price via fast_info (no full info dict needed) ────────────────
        try:
            fi = yt.fast_info
            # Try both dict-style (newer yfinance) and attr-style (older yfinance)
            price = None
            for key in ("lastPrice", "last_price", "regularMarketPrice"):
                try:
                    val = fi[key] if hasattr(fi, "__getitem__") else getattr(fi, key, None)
                    if val is not None and str(val).lower() not in ("nan", "none", ""):
                        f = float(val)
                        if f > 0:
                            price = f
                            break
                except (KeyError, TypeError, ValueError):
                    continue
        except Exception as e:
            logger.warning("[Quote] fast_info failed for %s: %s", yahoo_symbol, e)
            price = None

        # Fallback: most recent daily close
        if price is None or float(price) <= 0:
            hist = yt.history(period="2d", interval="1d", auto_adjust=False)
            if not hist.empty:
                price = float(hist["Close"].iloc[-1])

        # ── Company name via info (only when not already cached) ──────────
        if name is None:
            try:
                info = yt.info or {}
                raw  = (
                    info.get("shortName")
                    or info.get("longName")
                    or info.get("name")
                )
                if raw:
                    name = str(raw).strip()
            except Exception:
                pass

        price_f = None
        try:
            price_f = float(price) if price is not None else None
        except (TypeError, ValueError):
            price_f = None

        if price_f is None or price_f != price_f or price_f <= 0:  # None / NaN / ≤0
            if stale_price is not None:
                logger.warning(
                    "[Quote] No live price for %s (got %r) — serving stale %s",
                    yahoo_symbol, price, stale_price,
                )
            else:
                logger.warning(
                    "[Quote] No live price for %s (got %r), no stale fallback — returning None",
                    yahoo_symbol, price,
                )
            return stale_price, name

        result = quantize_money(Decimal(str(price_f)))
        with _QUOTE_CACHE_LOCK:
            _QUOTE_CACHE[yahoo_symbol] = (result, now)
            if name:
                _NAME_CACHE[yahoo_symbol] = name
        return result, name

    except Exception as exc:
        # Network error / rate-limit (429) / timeout — degrade gracefully.
        logger.warning(
            "Quote fetch failed for %s (%s) — serving %s",
            yahoo_symbol, exc,
            f"stale price {stale_price}" if stale_price is not None else "None",
        )
        return stale_price, cached_name


def fetch_quotes(symbols: Iterable[str]) -> dict[str, tuple[Decimal | None, str | None]]:
    """Concurrently fetch (price, name) for a list of Yahoo symbols."""
    unique = sorted({s for s in symbols if s})
    if not unique or not _YF_AVAILABLE:
        return {s: (None, None) for s in unique}

    out: dict[str, tuple[Decimal | None, str | None]] = {s: (None, None) for s in unique}
    with ThreadPoolExecutor(max_workers=min(8, len(unique))) as ex:
        future_map = {ex.submit(_fetch_single_quote, sym): sym for sym in unique}
        try:
            for fut in as_completed(future_map, timeout=_QUOTE_BATCH_TIMEOUT_SEC):
                sym = future_map[fut]
                try:
                    out[sym] = fut.result(timeout=_QUOTE_FETCH_TIMEOUT_SEC)
                except Exception:
                    out[sym] = (None, None)
        except Exception:
            pass  # hard batch timeout — leave remaining symbols as (None, None)
    return out


def _compute_pnl_ratio(
    current_price: Decimal,
    dynamic_cost_per_share: Decimal | None,
) -> Decimal | None:
    """Return (price − cost) / cost, or None when cost is non-positive.

    Zero-cost holdings (dcps ≤ 0) return None intentionally: the cost basis
    is non-positive so the ratio is undefined / misleading; the UI shows the
    dedicated 零成本 badge instead.
    """
    if dynamic_cost_per_share is None or dynamic_cost_per_share <= ZERO:
        return None
    cost = Decimal(dynamic_cost_per_share)
    return ((current_price - cost) / cost).quantize(SIX_DP, rounding=ROUND_HALF_UP)


def enrich_holding_snapshots(holdings: list[Holding]) -> list[HoldingSnapshot]:
    """Build response snapshots with live price + name enrichment merged in."""
    targets   = [h for h in holdings if h.current_shares > 0]
    quote_map = fetch_quotes(to_yahoo_symbol(h.ticker, h.market) for h in targets)

    snapshots: list[HoldingSnapshot] = []
    for h in holdings:
        symbol      = to_yahoo_symbol(h.ticker, h.market) if h.current_shares > 0 else ""
        price, name = quote_map.get(symbol, (None, None)) if symbol else (None, None)
        # Local overrides win over yfinance shortName (handles CJK names, private tickers)
        name        = LOCAL_ASSET_MAP.get(symbol, name)
        is_strategic = symbol in STRATEGIC_ASSETS

        current_value = (
            quantize_money(price * Decimal(h.current_shares))
            if price is not None and h.current_shares > 0
            else None
        )
        pnl_ratio = (
            _compute_pnl_ratio(price, h.dynamic_cost_per_share)
            if price is not None
            else None
        )

        trigger = _TRIGGER_CACHE.get(symbol) if symbol else None

        snapshots.append(HoldingSnapshot(
            ticker=h.ticker,
            market=h.market,
            current_shares=h.current_shares,
            net_invested_capital=h.net_invested_capital,
            dynamic_cost_per_share=h.dynamic_cost_per_share,
            current_price=price,
            current_value=current_value,
            pnl_ratio=pnl_ratio,
            name=name,
            is_strategic=is_strategic,
            absolute_buy_trigger=trigger,
        ))
    return snapshots


# ═══════════════════════════════════════════════════════════════════════════
# V1.10 — Absolute buy-trigger config (hot-reload via in-memory cache)
# ═══════════════════════════════════════════════════════════════════════════

# In-memory mirror of trigger_config table, keyed by yahoo symbol.
# Updated atomically on every set_trigger() call — no restart required.
_TRIGGER_CACHE: dict[str, Decimal] = {}
_TRIGGER_CACHE_LOCK = Lock()


def load_trigger_cache(db: Session) -> None:
    """Warm _TRIGGER_CACHE from DB on startup (idempotent)."""
    rows = list(db.scalars(select(TriggerConfig)).all())
    with _TRIGGER_CACHE_LOCK:
        _TRIGGER_CACHE.clear()
        for row in rows:
            if row.absolute_buy_trigger is not None:
                sym = to_yahoo_symbol(row.ticker, row.market)
                _TRIGGER_CACHE[sym] = Decimal(row.absolute_buy_trigger)
    logger.info("[TriggerCache] loaded %d entries from DB", len(_TRIGGER_CACHE))


def set_trigger(db: Session, req: SetTriggerRequest) -> TriggerConfig:
    """Upsert a trigger config row and hot-reload the in-memory cache."""
    row = db.get(TriggerConfig, (req.ticker, req.market))
    if row is None:
        row = TriggerConfig(ticker=req.ticker, market=req.market)
        db.add(row)
    row.absolute_buy_trigger = req.absolute_buy_trigger
    db.commit()
    db.refresh(row)

    # Hot-reload: immediately reflect in _TRIGGER_CACHE without restart.
    sym = to_yahoo_symbol(req.ticker, req.market)
    with _TRIGGER_CACHE_LOCK:
        _TRIGGER_CACHE[sym] = req.absolute_buy_trigger
    logger.info("[TriggerCache] set %s → %s", sym, req.absolute_buy_trigger)
    return row
