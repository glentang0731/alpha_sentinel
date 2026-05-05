"""app/notifier.py — Alpha Sentinel background alert engine (V1.10)

Push channels supported:
  • Bark  (iOS push, self-hosted or official server)
  • Feishu / Lark incoming webhook
  • OpenClaw Gateway → Feishu (via app/openclaw.py, fire-and-forget)

Configuration: fill in BARK_URL and/or FEISHU_WEBHOOK_URL below, then restart.
Both can be active simultaneously; set to "" to disable.

Cooldown: each (ticker, market, signal_type) combo is silenced for 1 hour after
an alert fires, preventing repeat spam during a sustained move.

Constitution compliance:
  • Strategic assets (STRATEGIC_ASSETS set in services.py) are permanently exempt
    from the 止盈触发 alert — consistent with §2.2 Zero-Cost Immunity.
  • 买入触发 alerts apply to ALL assets including strategic ones.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.parse
import urllib.request
from datetime import datetime
from decimal import Decimal
from threading import Lock

# Load .env from project root so OPENCLAW_TOKEN is available before first import.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # python-dotenv is optional; token can also be set in the shell environment

logger = logging.getLogger(__name__)

# ── ⚙️  USER CONFIGURATION ───────────────────────────────────────────────────
# Bark: obtain your device key from https://bark.day.app/ (or your self-hosted
# instance). Full base URL format: "https://api.day.app/YOUR_DEVICE_KEY"
BARK_URL: str = ""

# Feishu / Lark: create an incoming webhook bot in your group and paste the URL.
# Format: "https://open.feishu.cn/open-apis/bot/v2/hook/YOUR_TOKEN"
FEISHU_WEBHOOK_URL: str = ""

# How long to suppress repeat alerts for the same holding + signal (seconds).
ALERT_COOLDOWN_SEC: int = 3600   # 1 hour

# How often the sentinel loop scans for alerts (seconds).
SCAN_INTERVAL_SEC: int = 600     # 10 minutes

# Initial pause after server start before the first scan (lets uvicorn settle).
INITIAL_DELAY_SEC: int = 30
# ─────────────────────────────────────────────────────────────────────────────

_cooldown: dict[str, datetime] = {}
_cooldown_lock = Lock()


def _check_cooldown(key: str) -> bool:
    """Return True (and arm the cooldown) if the alert should fire.

    Returns False when the same alert key already fired within ALERT_COOLDOWN_SEC.
    Thread-safe.
    """
    now = datetime.utcnow()
    with _cooldown_lock:
        last = _cooldown.get(key)
        if last is None or (now - last).total_seconds() >= ALERT_COOLDOWN_SEC:
            _cooldown[key] = now
            return True
        return False


# ── Bark ─────────────────────────────────────────────────────────────────────

def _bark_sync(title: str, body: str) -> None:
    if not BARK_URL:
        return
    base = BARK_URL.rstrip("/")
    url  = f"{base}/{urllib.parse.quote(title, safe='')}/{urllib.parse.quote(body, safe='')}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "AlphaSentinel/1.10"})
        urllib.request.urlopen(req, timeout=6)
        logger.info("[Bark] alert sent — %s", title)
    except Exception as exc:
        logger.warning("[Bark] send failed: %s", exc)


# ── Feishu / Lark ─────────────────────────────────────────────────────────────

def _feishu_sync(title: str, body: str) -> None:
    if not FEISHU_WEBHOOK_URL:
        return
    payload = json.dumps({
        "msg_type": "text",
        "content":  {"text": f"【Alpha Sentinel】{title}\n{body}"},
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            FEISHU_WEBHOOK_URL,
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=6)
        logger.info("[Feishu] alert sent — %s", title)
    except Exception as exc:
        logger.warning("[Feishu] send failed: %s", exc)


# ── Public send function ──────────────────────────────────────────────────────

async def send_alert(title: str, body: str) -> None:
    """Dispatch push to all configured channels (runs sync I/O in thread pool)."""
    loop = asyncio.get_event_loop()
    tasks = []
    if BARK_URL:
        tasks.append(loop.run_in_executor(None, _bark_sync, title, body))
    if FEISHU_WEBHOOK_URL:
        tasks.append(loop.run_in_executor(None, _feishu_sync, title, body))
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    else:
        # No channels configured — log so the user knows alerts would have fired.
        logger.info("[Notifier] (no channel) %s | %s", title, body)


# ── OpenClaw bridge (fire-and-forget wrapper) ─────────────────────────────────

async def _openclaw(stock_code: str, price: str, reason: str) -> None:
    """Thin wrapper so create_task() has a clean coroutine with error isolation."""
    try:
        from app.openclaw import trigger_dora_alert
        await trigger_dora_alert(stock_code=stock_code, price=price, reason=reason)
    except Exception as exc:
        logger.warning("[OpenClaw] wrapper error: %s", exc)


# ── Alert logic ───────────────────────────────────────────────────────────────

async def check_and_alert(snapshots: list) -> None:
    """Evaluate each snapshot against discipline thresholds and fire alerts.

    snapshots: list[HoldingSnapshot]  (imported lazily to avoid circular refs)
    """
    from app.services import PNL_TAKE_PROFIT, PNL_BUY_SIGNAL, STRATEGIC_ASSETS, to_yahoo_symbol

    for h in snapshots:
        if h.pnl_ratio is None or h.current_shares == 0:
            continue

        pnl    = Decimal(str(h.pnl_ratio))
        symbol = to_yahoo_symbol(h.ticker, h.market)
        label  = h.name or h.ticker
        pct    = f"{float(pnl) * 100:+.2f}"

        if pnl >= PNL_TAKE_PROFIT and symbol not in STRATEGIC_ASSETS:
            # Constitution §2.2: strategic assets are permanently immune to 止盈 alerts.
            key = f"{h.ticker}:{h.market}:take_profit"
            if _check_cooldown(key):
                reason = f"盈亏率已达 {pct}%，请执行倒金字塔减仓操作"
                await send_alert("⚡ 止盈触发", f"股票 {label}（{h.ticker}）{reason}。")
                asyncio.create_task(_openclaw(
                    stock_code=label,
                    price=str(h.current_price or "—"),
                    reason=f"⚡ 止盈触发 — {reason}",
                ))

        elif pnl <= PNL_BUY_SIGNAL:
            key = f"{h.ticker}:{h.market}:buy_signal"
            if _check_cooldown(key):
                reason = f"盈亏率已达 {pct}%，请执行正金字塔买入操作"
                await send_alert("▼ 买入触发", f"股票 {label}（{h.ticker}）{reason}。")
                asyncio.create_task(_openclaw(
                    stock_code=label,
                    price=str(h.current_price or "—"),
                    reason=f"▼ 买入触发 — {reason}",
                ))

        # Absolute price floor — independent of pnl_ratio, fires for any market.
        if (
            h.absolute_buy_trigger is not None
            and h.current_price is not None
            and Decimal(str(h.current_price)) <= Decimal(str(h.absolute_buy_trigger))
        ):
            key = f"{h.ticker}:{h.market}:abs_trigger"
            if _check_cooldown(key):
                reason = (
                    f"当前价 {h.current_price} 已击穿绝对买入防线 "
                    f"{h.absolute_buy_trigger}，请立即执行买入"
                )
                await send_alert(
                    "🔴 绝对防线触发",
                    f"股票 {label}（{h.ticker}）{reason}。",
                )
                asyncio.create_task(_openclaw(
                    stock_code=label,
                    price=str(h.current_price),
                    reason=f"🔴 绝对防线触发 — {reason}",
                ))
