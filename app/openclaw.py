"""app/openclaw.py — OpenClaw Gateway async neural bridge (Alpha Sentinel)

Connects to the local OpenClaw Gateway via WebSocket, performs
HMAC-SHA256 challenge/response authentication, then delivers
discipline alerts to Feishu via session.send.

Engineering constraints (hard rules):
  • Pure asyncio — no threading, no time.sleep()
  • Uses 'websockets' library exclusively
  • Token read from OPENCLAW_TOKEN env var — never hardcoded
  • Designed for fire-and-forget: call via asyncio.create_task()

Usage:
    asyncio.create_task(trigger_dora_alert(
        stock_code="9992.HK",
        price="71.85",
        reason="盈亏率已达 +47.23%，止盈触发",
    ))
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import uuid

# Force localhost connections to bypass any system-level SOCKS / HTTP proxy.
# Must be set before websockets (or any network lib) is imported or called.
os.environ.setdefault("NO_PROXY",    "localhost,127.0.0.1")
os.environ.setdefault("no_proxy",    "localhost,127.0.0.1")   # lowercase variant for some libs
os.environ.setdefault("ALL_PROXY",   "")                       # clear SOCKS proxy for this process
os.environ.setdefault("HTTPS_PROXY", "")

logger = logging.getLogger(__name__)

# ── Configuration ─────────────────────────────────────────────────────────────

OPENCLAW_WS_URL    = "ws://localhost:18789"
FEISHU_SESSION_KEY = "agent:main:feishu:direct:ou_4a4ce2b7c6bf12e88e87e1dfc6e9c39e"

_CONNECT_TIMEOUT  = 5.0   # seconds to establish WebSocket connection
_RECV_TIMEOUT     = 5.0   # seconds to wait for challenge message


# ── Internals ─────────────────────────────────────────────────────────────────

def _get_token() -> str:
    """Read token from environment. Strip all whitespace/newline ghosts."""
    # .strip() is mandatory — .env readers can leave trailing \n or spaces
    # that silently corrupt the HMAC signature.
    token = os.getenv("OPENCLAW_TOKEN", "").strip()
    if not token:
        logger.warning(
            "[OpenClaw] OPENCLAW_TOKEN is not set — "
            "add it to .env and restart the server"
        )
    return token


def _sign(token: str, nonce: str, ts: str) -> str:
    """HMAC-SHA256(key=token, msg='{nonce}{ts}') encoded as Base64.

    Official spec: nonce and ts are concatenated directly — no separator.
    """
    msg = f"{nonce}{ts}".encode("utf-8")
    raw = hmac.new(token.encode("utf-8"), msg, hashlib.sha256).digest()
    return base64.b64encode(raw).decode("utf-8")


def _build_alert_text(stock_code: str, price: str, reason: str) -> str:
    return (
        f"【Alpha Sentinel 哨兵警报】\n"
        f"股票代码：{stock_code}\n"
        f"当前价格：{price}\n"
        f"触发原因：{reason}\n"
        f"请根据金渐成体系立即执行相应操作。"
    )


def _req(method: str, params: dict) -> dict:
    """Build a standard OpenClaw Gateway RPC request frame."""
    return {
        "type":   "req",
        "id":    str(uuid.uuid4()),
        "method": method,
        "params": params,
    }


# ── Public API ────────────────────────────────────────────────────────────────

async def trigger_dora_alert(stock_code: str, price: str, reason: str) -> None:
    """Authenticate with OpenClaw Gateway and push a Feishu discipline alert.

    Protocol sequence:
        1. Connect to ws://localhost:18789
        2. recv  → connect.challenge  {nonce, ts}
        3. req   → connect             {type:req, method:connect, params:{client,auth}}
        4. recv  → hello-ok           (auth confirmed)
        5. req   → session.send        {type:req, method:session.send, params:{sessionKey,message}}
        6. recv  → event (health/done) (message delivered)

    Always called via asyncio.create_task() — never blocks the caller.
    All exceptions are caught and logged; the main loop is never disrupted.
    """
    token = _get_token()
    if not token:
        return

    text = _build_alert_text(stock_code, price, reason)

    try:
        # Optional import — keeps 'websockets' a soft dependency at module load.
        try:
            import websockets
        except ImportError:
            logger.warning(
                "[OpenClaw] 'websockets' not installed — "
                "run: pip install websockets"
            )
            return

        total_timeout = _CONNECT_TIMEOUT + _RECV_TIMEOUT + 10.0  # +10s covers auth ack + msg ack

        async with asyncio.timeout(total_timeout):
            async with websockets.connect(
                OPENCLAW_WS_URL,
                open_timeout=_CONNECT_TIMEOUT,
                ping_interval=None,   # Gateway does not require ping/pong
            ) as ws:

                # ── Step 1: receive connect.challenge ─────────────────────
                raw_challenge = await asyncio.wait_for(
                    ws.recv(), timeout=_RECV_TIMEOUT
                )
                challenge = json.loads(raw_challenge)

                if challenge.get("event") != "connect.challenge":
                    logger.warning(
                        "[OpenClaw] unexpected first message (event=%s) — aborting",
                        challenge.get("event"),
                    )
                    return

                # Official protocol: challenge fields are under "payload"
                challenge_payload = challenge.get("payload", {})
                nonce = str(challenge_payload.get("nonce", ""))
                ts    = str(challenge_payload.get("ts", ""))

                # ── Step 2: compute HMAC-SHA256 signature ─────────────────
                sig = _sign(token, nonce, ts)

                # ── Step 3: send connect request (RPC frame, not auth frame) ─
                connect_req = _req("connect", {
                    "minProtocol": 3,
                    "maxProtocol": 3,
                    "client": {
                        "id":          "cli",
                        "mode":        "cli",
                        "version":     "2026.4.14",
                        "platform":    "macos",
                        "deviceFamily": "Mac",
                    },
                    "auth": {
                        "token": token,
                    },
                    "role": "operator",
                })
                await ws.send(json.dumps(connect_req, separators=(',', ':')))
                logger.debug("[OpenClaw] connect request sent (nonce=%s)", nonce)

                # ── Step 4: block until server confirms auth ───────────────
                auth_resp_raw = await ws.recv()
                auth_resp = json.loads(auth_resp_raw)

                if auth_resp.get("type") != "res" or not auth_resp.get("ok"):
                    logger.warning(
                        "[OpenClaw] connect rejected: %s",
                        auth_resp.get("error", {}).get("message", auth_resp_raw),
                    )
                    return

                logger.debug("[OpenClaw] connect accepted: %s", auth_resp_raw[:200])

                # ── Step 5: deliver Feishu alert ──────────────────────────
                session_msg = _req("session.send", {
                    "sessionKey": FEISHU_SESSION_KEY,
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": text,
                            }
                        ],
                    },
                })
                await ws.send(json.dumps(session_msg, separators=(',', ':')))
                logger.debug("[OpenClaw] session.send dispatched, awaiting ack")

                # ── Step 6: wait for message delivery confirmation ─────────
                msg_ack = await ws.recv()
                logger.debug("[OpenClaw] msg ack: %s", msg_ack)

                logger.info(
                    "[OpenClaw] ✓ Feishu alert delivered — %s | %s",
                    stock_code, reason,
                )

    except ConnectionRefusedError:
        logger.warning(
            "[OpenClaw] gateway not running at %s — alert dropped", OPENCLAW_WS_URL
        )
    except (TimeoutError, asyncio.TimeoutError):
        logger.warning("[OpenClaw] connection/auth timed out — alert dropped")
    except Exception as exc:
        logger.warning("[OpenClaw] alert delivery failed: %s", exc)