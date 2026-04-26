from decimal import Decimal

from app.db import SessionLocal, init_db
from app.schemas import TradeRequest
from app.sentinel import run_sentinel_scan
from app.services import apply_trade


init_db()

sample_trades = [
    TradeRequest(ticker="MINIMAX-W", action="buy", price=Decimal("500"), shares=1000),
    TradeRequest(ticker="MINIMAX-W", action="sell", price=Decimal("859"), shares=200),
]

with SessionLocal() as db:
    for trade in sample_trades:
        transaction, holding = apply_trade(db, trade)
        db.commit()
        print(
            {
                "transaction_id": transaction.id,
                "ticker": holding.ticker,
                "current_shares": holding.current_shares,
                "net_invested_capital": str(holding.net_invested_capital),
                "dynamic_cost_per_share": str(holding.dynamic_cost_per_share),
            }
        )

    alerts = run_sentinel_scan(
        db,
        latest_prices={"MINIMAX-W": Decimal("900")},
    )
    print({"alerts": [alert.message for alert in alerts]})
