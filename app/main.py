from __future__ import annotations

from contextlib import contextmanager
from typing import List

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session

from app.db import SessionLocal, init_db
from app.schemas import HoldingSnapshot, PortfolioStateSnapshot, TradeRequest, TradeResponse
from app.services import TradeValidationError, apply_trade, get_all_holdings, get_portfolio_state


app = FastAPI(
    title="Alpha Sentinel API",
    version="1.5.0",
    description="Personal asset discipline backend with multi-market cash pool management.",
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


@app.on_event("startup")
def on_startup() -> None:
    init_db()


@app.get("/health")
def healthcheck() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/portfolio", response_model=PortfolioStateSnapshot)
def get_portfolio(db: Session = Depends(get_db)) -> PortfolioStateSnapshot:
    return get_portfolio_state(db)


@app.get("/api/holdings", response_model=List[HoldingSnapshot])
def list_holdings(db: Session = Depends(get_db)) -> List[HoldingSnapshot]:
    return get_all_holdings(db)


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
