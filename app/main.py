from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal, ROUND_HALF_UP
from typing import List

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session

from app.db import SessionLocal, init_db
from app.notifier import (
    INITIAL_DELAY_SEC,
    SCAN_INTERVAL_SEC,
    check_and_alert,
)
from app.watchlist import scan_watchlist
from app.schemas import (
    AccountStatusResponse, HoldingSnapshot, PortfolioStateSnapshot,
    PortfolioSummaryResponse,
    SetTriggerRequest, SetTriggerResponse,
    TradeRequest, TradeResponse,
    WatchlistEntry, WatchlistNode, WatchlistResponse,
)
from app.services import (
    TradeValidationError,
    apply_trade,
    enrich_holding_snapshots,
    get_all_holdings,
    get_portfolio_state,
    load_trigger_cache,
    set_trigger,
)

logger = logging.getLogger(__name__)


# ── Background sentinel loop ──────────────────────────────────────────────────

async def _sentinel_loop() -> None:
    """Runs every SCAN_INTERVAL_SEC, enriches holdings, fires discipline alerts."""
    await asyncio.sleep(INITIAL_DELAY_SEC)
    logger.info("[Sentinel] background patrol started (interval=%ds)", SCAN_INTERVAL_SEC)
    while True:
        try:
            db = SessionLocal()
            try:
                raw = get_all_holdings(db)
            finally:
                db.close()
            snapshots = enrich_holding_snapshots(raw)
            await check_and_alert(snapshots)
            await scan_watchlist()
        except Exception as exc:
            logger.error("[Sentinel] scan error: %s", exc)
        await asyncio.sleep(SCAN_INTERVAL_SEC)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    # Warm trigger cache from DB so enrich_holding_snapshots works immediately.
    with SessionLocal() as db:
        load_trigger_cache(db)
    task = asyncio.create_task(_sentinel_loop())
    try:
        yield
    finally:
        task.cancel()


# ── App ───────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="Alpha Sentinel API",
    version="1.10.0",
    description="Personal asset discipline backend with multi-market cash pool management.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@contextmanager
def get_db_context() -> Session:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_db() -> Session:
    with get_db_context() as db:
        yield db


@app.get("/health")
def healthcheck() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/portfolio", response_model=PortfolioStateSnapshot)
def get_portfolio(db: Session = Depends(get_db)) -> PortfolioStateSnapshot:
    return get_portfolio_state(db)


@app.get("/api/account/status", response_model=AccountStatusResponse)
def get_account_status(db: Session = Depends(get_db)) -> AccountStatusResponse:
    """Combined view: all three cash pools + full holdings list (with live quotes)."""
    state = get_portfolio_state(db)
    holdings = get_all_holdings(db)
    return AccountStatusResponse(
        cash_cny=state.cash_cny,
        cash_usd=state.cash_usd,
        cash_external=state.cash_external,
        holdings=enrich_holding_snapshots(holdings),
    )


@app.get("/api/holdings", response_model=List[HoldingSnapshot])
def list_holdings(db: Session = Depends(get_db)) -> List[HoldingSnapshot]:
    """Holdings list with live market enrichment (current_price / value / pnl_ratio)."""
    return enrich_holding_snapshots(get_all_holdings(db))


# ── Exchange-rate defaults (edit here to reflect today's market) ─────────────
_DEFAULT_USD_CNY = Decimal("7.25")   # 1 USD → CNY
_DEFAULT_HKD_USD = Decimal("7.80")   # 1 USD ≈ 7.80 HKD


@app.get("/api/portfolio/summary", response_model=PortfolioSummaryResponse)
def get_portfolio_summary(
    usd_cny_rate: float = float(_DEFAULT_USD_CNY),
    hkd_usd_rate: float = float(_DEFAULT_HKD_USD),
    db: Session = Depends(get_db),
) -> PortfolioSummaryResponse:
    """Return a full CNY-normalised portfolio summary (excludes cash_external).

    Query params:
        usd_cny_rate  — override USD→CNY rate  (default 7.25)
        hkd_usd_rate  — HKD per 1 USD          (default 7.80)
    """
    r_usd = Decimal(str(usd_cny_rate))
    r_hkd_usd = Decimal(str(hkd_usd_rate))
    r_hkd = (r_usd / r_hkd_usd).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)

    state    = get_portfolio_state(db)
    holdings = enrich_holding_snapshots(get_all_holdings(db))

    cash_cny_native = Decimal(state.cash_cny)
    cash_usd_native = Decimal(state.cash_usd)
    cash_total_cny  = cash_cny_native + cash_usd_native * r_usd

    h_ashare = h_hk = h_us = Decimal("0")
    with_price = no_price = 0

    for h in holdings:
        if h.current_shares == 0:
            continue
        if h.current_value is None:
            no_price += 1
            continue
        with_price += 1
        val = Decimal(str(h.current_value))
        if h.market == "A_SHARE":
            h_ashare += val
        elif h.market == "HK_STOCK":
            h_hk += val * r_hkd
        elif h.market == "US_STOCK":
            h_us += val * r_usd

    holdings_total = h_ashare + h_hk + h_us
    total          = holdings_total + cash_total_cny

    ZERO4 = Decimal("0.0001")
    pos_ratio  = (holdings_total / total).quantize(ZERO4, rounding=ROUND_HALF_UP) if total else Decimal("0")
    cash_ratio = (cash_total_cny  / total).quantize(ZERO4, rounding=ROUND_HALF_UP) if total else Decimal("0")

    return PortfolioSummaryResponse(
        usd_cny_rate=r_usd,
        hkd_cny_rate=r_hkd,
        cash_cny_native=cash_cny_native,
        cash_usd_native=cash_usd_native,
        cash_total_cny=cash_total_cny.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        holdings_ashare_cny=h_ashare.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        holdings_hkstock_cny=h_hk.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        holdings_usstock_cny=h_us.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        holdings_total_cny=holdings_total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        total_cny=total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        position_ratio=pos_ratio,
        cash_ratio=cash_ratio,
        holdings_with_price=with_price,
        holdings_no_price=no_price,
    )


@app.get("/api/watchlist", response_model=WatchlistResponse)
def get_watchlist() -> WatchlistResponse:
    """Return the in-memory WATCHLIST enriched with current prices.

    Prices are fetched via the shared yfinance TTL cache — fast on repeated calls.
    This endpoint is read-only; it never mutates WATCHLIST state.
    """
    from app.watchlist import WATCHLIST
    from app.services import fetch_quotes, to_yahoo_symbol
    from decimal import Decimal

    symbol_map = {
        ticker: to_yahoo_symbol(ticker, entry["market"])
        for ticker, entry in WATCHLIST.items()
    }
    logger.info("[Watchlist] fetching quotes for: %s", list(symbol_map.values()))
    quote_map = fetch_quotes(symbol_map.values())  # {yahoo_sym: (price, name)}
    for sym, (p, _) in quote_map.items():
        if p is None:
            logger.warning("[Watchlist] ⚠️  %s returned None price — will show '-' in UI", sym)

    entries: list[WatchlistEntry] = []
    for ticker, entry in WATCHLIST.items():
        yahoo_sym     = symbol_map[ticker]
        price_result  = quote_map.get(yahoo_sym, (None, None))
        current_price = price_result[0] if price_result else None

        nodes: list[WatchlistNode] = []
        for node in entry.get("nodes", []):
            node_price    = Decimal(str(node["price"]))
            is_triggered  = bool(node.get("is_triggered", False))
            gap_pct: float | None = None
            if current_price is not None and not is_triggered:
                gap_pct = float(
                    (current_price - node_price) / node_price * 100
                )
            nodes.append(WatchlistNode(
                price=node_price,
                label=node.get("label", ""),
                percent=node.get("percent", 0),
                is_triggered=is_triggered,
                gap_pct=gap_pct,
            ))

        entries.append(WatchlistEntry(
            ticker=ticker,
            name=entry.get("name", ticker),
            market=entry.get("market", ""),
            current_price=current_price,
            nodes=nodes,
        ))

    return WatchlistResponse(entries=entries)


@app.post("/api/set_trigger", response_model=SetTriggerResponse, status_code=status.HTTP_200_OK)
def post_set_trigger(payload: SetTriggerRequest, db: Session = Depends(get_db)) -> SetTriggerResponse:
    """Upsert an absolute buy-trigger price for a holding.

    Persists to trigger_config table and hot-reloads the in-memory cache
    immediately — no server restart required.
    """
    row = set_trigger(db, payload)
    return SetTriggerResponse(
        ticker=row.ticker,
        market=row.market,
        absolute_buy_trigger=row.absolute_buy_trigger,
        message=f"战略红线已设定：{row.ticker} 绝对买入防线 → {row.absolute_buy_trigger}",
    )


@app.post("/api/trade", response_model=TradeResponse, status_code=status.HTTP_201_CREATED)
def post_trade(payload: TradeRequest, db: Session = Depends(get_db)) -> TradeResponse:
    try:
        transaction, holding = apply_trade(db, payload)
        db.commit()
        db.refresh(transaction)
        if holding is not None:
            db.refresh(holding)
        state = get_portfolio_state(db)
    except TradeValidationError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Trade processing failed",
        ) from exc

    action_labels = {"BUY": "买入", "SELL": "卖出", "DEPOSIT": "入金", "WITHDRAW": "出金"}
    label = action_labels.get(payload.action, payload.action)

    return TradeResponse(
        transaction_id=transaction.id,
        transaction_timestamp=transaction.timestamp,
        portfolio_state=PortfolioStateSnapshot.model_validate(state),
        holding=HoldingSnapshot.model_validate(holding) if holding is not None else None,
        message=f"{label}操作已成功录入，资金池已更新。",
    )
