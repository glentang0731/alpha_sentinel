"""app/watchlist.py — Multi-ticker ladder-alert watchlist (Alpha Sentinel)

Design principles:
  • WATCHLIST is the single source of truth — edit this file to add/remove tickers.
  • Each ticker has a list of price nodes (防线). Once a node fires it is permanently
    marked is_triggered=True (in-process state) so it never fires again this session.
  • Alerts are dispatched via asyncio.create_task() — fire-and-forget, never blocks.
  • Price fetching reuses the existing fetch_quotes() + to_yahoo_symbol() from services.py
    so the TTL cache is shared with the holdings dashboard.

Adding a new ticker:
    1. Add a key to WATCHLIST with the raw ticker code (e.g. "NVDA", "0700", "600519").
    2. Set "market" to one of: "US_STOCK", "HK_STOCK", "A_SHARE".
    3. Add one or more nodes with price, label, and percent (仓位建议 %).

Node fields:
    price          Decimal / float — fire when current_price <= this value
    label          str             — human-readable description of the level
    percent        int             — suggested position size (% of capital) for the alert
    is_triggered   bool            — set to True after first fire; never set manually
"""

from __future__ import annotations

import asyncio
import copy
import logging
from decimal import Decimal

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════════════════
# 📋  WATCHLIST CONFIGURATION — edit here to add / modify targets
# ═══════════════════════════════════════════════════════════════════════════════

WATCHLIST: dict[str, dict] = {
    "VRT": {
        "name":   "Vertiv",
        "market": "US_STOCK",
        "nodes":  [
            {"price": 305, "label": "防线1：心理关口与趋势回调",   "percent": 15, "is_triggered": False},
            {"price": 285, "label": "防线2：结构性支撑位",         "percent": 25, "is_triggered": False},
            {"price": 260, "label": "防线3：价值缓冲区（重仓区）", "percent": 40, "is_triggered": False},
        ],
    },
    # ── Add more tickers below ────────────────────────────────────────────────
    # "NVDA": {
    #     "name":   "NVIDIA",
    #     "market": "US_STOCK",
    #     "nodes":  [
    #         {"price": 850, "label": "防线1：回调黄金坑", "percent": 20, "is_triggered": False},
    #     ],
    # },
    "INTC": {
            "name": "Intel",
            "market": "US_STOCK",
            "nodes": [
                {"price": 95.0, "label": "防线1：狂热消退与缺口回补 (10%)", "percent": 10},
                {"price": 82.5, "label": "防线2：前期爆发平台支撑 (20%)", "percent": 20},
                {"price": 65.0, "label": "防线3：核心价值重估区 (30%)", "percent": 30}
            ]
        }
}

# ═══════════════════════════════════════════════════════════════════════════════


async def scan_watchlist() -> None:
    """Fetch current prices for all watchlist tickers and fire ladder alerts.

    Called from the sentinel loop every SCAN_INTERVAL_SEC. Emits a radar
    heartbeat log line for every ticker on every scan so the operator can
    confirm the loop is alive in the uvicorn terminal.
    """
    from app.services import fetch_quotes, to_yahoo_symbol
    from app.notifier import _openclaw

    if not WATCHLIST:
        return

    # Build ticker → yahoo_symbol mapping.
    # US_STOCK: passthrough (VRT → VRT).  HK_STOCK: zfill(4)+.HK.  A_SHARE: .SS/.SZ/.BJ
    symbol_map: dict[str, str] = {
        ticker: to_yahoo_symbol(ticker, entry["market"])
        for ticker, entry in WATCHLIST.items()
    }

    logger.info(
        "[Radar] 🔭 开始扫描 %d 个标的: %s",
        len(symbol_map),
        ", ".join(symbol_map.keys()),
    )

    # Batch-fetch — reuses the TTL cache shared with the holdings dashboard.
    quote_map = fetch_quotes(symbol_map.values())  # {yahoo_sym: (price, name)}

    for ticker, entry in WATCHLIST.items():
        yahoo_sym     = symbol_map[ticker]
        price_result  = quote_map.get(yahoo_sym, (None, None))
        current_price: Decimal | None = price_result[0] if price_result else None
        name          = entry.get("name", ticker)

        # ── No price available ────────────────────────────────────────────────
        if current_price is None:
            logger.warning("[Radar] 标的: %s (%s) | ⚠️ 无法获取价格，本轮跳过", ticker, name)
            continue

        nodes         = entry.get("nodes", [])
        active_nodes  = [n for n in nodes if not n.get("is_triggered")]

        # ── All nodes already triggered ───────────────────────────────────────
        if not active_nodes:
            logger.info(
                "[Radar] 标的: %s (%s) | 现价: %s | ✅ 所有防线已触发，本标的监控完毕",
                ticker, name, current_price,
            )
            continue

        # ── Radar heartbeat: scan each active node and log status ─────────────
        triggered_any = False
        for node in active_nodes:
            node_price = Decimal(str(node["price"]))
            label      = node.get("label", f"防线 {node_price}")
            percent    = node.get("percent", 0)

            if current_price <= node_price:
                # ── 🚨 Target acquired ────────────────────────────────────────
                node["is_triggered"] = True
                triggered_any = True

                logger.warning(
                    "🚨 [Target Acquired] %s (%s) 跌破 %s (%.2f)，执行右脑唤醒！"
                    "  现价: %s  建议仓位: %d%%",
                    ticker, name, label, node_price, current_price, percent,
                )

                reason = (
                    f"【梯次防线触发】{label}\n"
                    f"建议仓位：{percent}%\n"
                    f"当前价：{current_price}  ≤  防线价：{node_price}"
                )
                asyncio.create_task(_openclaw(
                    stock_code=f"{name}（{ticker}）",
                    price=str(current_price),
                    reason=reason,
                ))

            else:
                # ── Normal heartbeat for this node ────────────────────────────
                gap_pct = float((current_price - node_price) / node_price * 100)
                logger.info(
                    "[Radar] 标的: %s | 现价: %s -> 未触及 %s (%.2f)，距防线 +%.1f%%，继续潜伏...",
                    ticker, current_price, label, node_price, gap_pct,
                )

        if not triggered_any:
            # Summary line after scanning all nodes for this ticker
            next_node  = active_nodes[0]   # closest (lowest untriggered) node
            next_price = Decimal(str(next_node["price"]))
            next_label = next_node.get("label", "")
            logger.info(
                "[Radar] %s (%s) 现价 %s | 最近防线: %s @ %.2f | 本轮无触发",
                ticker, name, current_price, next_label, next_price,
            )
