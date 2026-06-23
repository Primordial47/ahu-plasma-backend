"""
AHU Holdings — x402 Service Layer
"""

from fastapi import FastAPI, Query, HTTPException
from pydantic import BaseModel
from typing import Optional, List
import os
import sqlite3
import statistics
from datetime import datetime, timedelta

from x402.http.middleware.fastapi import payment_middleware
from x402.http import HTTPFacilitatorClient, FacilitatorConfig, PaymentOption
from x402.server import x402ResourceServer
from x402.http.types import RouteConfig


def init_x402(app: FastAPI):
    PAY_TO = os.getenv("PAY_TO_ADDRESS")
    FACILITATOR = os.getenv("X402_FACILITATOR", "https://x402.org/facilitator")

    if not PAY_TO:
        print("WARNING: PAY_TO_ADDRESS not set — x402 routes will be unprotected")
        return

    facilitator = HTTPFacilitatorClient(FacilitatorConfig(url=FACILITATOR))
    server = x402ResourceServer(facilitator)

    # Register exact scheme — facilitator only supports exact on Base Sepolia (eip155:84532)
    # x402scan requires mainnet networks for registration; this works locally but won't register on x402scan until facilitator supports mainnet
    from x402.mechanisms.evm.exact import ExactEvmServerScheme
    server.register("eip155:84532", ExactEvmServerScheme())

    SUPPORTED_NETWORK = "eip155:84532"
    routes = {
        "GET /api/v1/cycle-state/query": RouteConfig(
            accepts=PaymentOption(scheme="exact", network=SUPPORTED_NETWORK, pay_to=PAY_TO, price="$0.10"),
        ),
        "GET /api/v1/signals/historical": RouteConfig(
            accepts=PaymentOption(scheme="exact", network=SUPPORTED_NETWORK, pay_to=PAY_TO, price="$0.25"),
        ),
        "GET /api/v1/kelly/recommendation": RouteConfig(
            accepts=PaymentOption(scheme="exact", network=SUPPORTED_NETWORK, pay_to=PAY_TO, price="$0.50"),
        ),
    }

    from starlette.middleware.base import BaseHTTPMiddleware
    app.add_middleware(BaseHTTPMiddleware, dispatch=payment_middleware(server=server, routes=routes))
    print(f"x402 middleware initialized — network=Base Sepolia (eip155:84532) pay_to={PAY_TO}")


class CycleStateResponse(BaseModel):
    ticker: str
    session: str
    qt_level: Optional[str]
    price_position: Optional[str]
    entry_vector: Optional[str]
    session_phase: Optional[str]
    tmso: Optional[float]
    mid: Optional[float]
    q3: Optional[float]
    gap_type: Optional[str]
    gap_size: Optional[float]
    smt_confirmed: Optional[bool]
    signal_count: int
    last_updated: str


class SignalRecord(BaseModel):
    signal_id: str
    ticker: str
    action: str
    price: float
    strategy: str
    session_hint: str
    qt_level: Optional[str]
    outcome: Optional[str]
    pnl_r: Optional[float]
    bar_timestamp: str
    cycle_state: Optional[dict]


class HistoricalSignalsResponse(BaseModel):
    ticker: str
    session: str
    total: int
    signals: List[SignalRecord]


class KellyRecommendation(BaseModel):
    ticker: str
    setup: str
    session: str
    total_signals: int
    win_rate: float
    avg_win_r: float
    avg_loss_r: float
    kelly_fraction: float
    expected_value: float
    recommendation: str
    action: str
    note: str


async def get_cycle_state_query(
    ticker: str = Query(..., description="Instrument ticker e.g. MGC, MSIL, SILN6"),
    session: str = Query("london_open", description="Session: london_open | ny_open | asia"),
):
    try:
        from corpus import query_recent_cycle_state
        state = await query_recent_cycle_state(ticker=ticker, session=session)
        if not state:
            raise HTTPException(status_code=404, detail=f"No cycle state data found for {ticker}/{session}")
        return CycleStateResponse(
            ticker=ticker, session=session,
            qt_level=state.get("qt_level"), price_position=state.get("price_position"),
            entry_vector=state.get("entry_vector"), session_phase=state.get("session_phase"),
            tmso=state.get("tmso"), mid=state.get("mid"), q3=state.get("q3"),
            gap_type=state.get("gap_type"), gap_size=state.get("gap_size"),
            smt_confirmed=state.get("smt_confirmed"),
            signal_count=state.get("signal_count", 0), last_updated=state.get("last_updated", ""),
        )
    except ImportError:
        raise HTTPException(status_code=503, detail="Corpus not yet initialized")


async def get_historical_signals(
    ticker: str = Query(..., description="Instrument ticker"),
    session: str = Query("london_open", description="Session filter"),
    limit: int = Query(30, description="Number of signals to return", le=100),
    strategy: Optional[str] = Query(None, description="Filter by strategy name"),
):
    try:
        from corpus import query_historical_signals
        signals = await query_historical_signals(ticker=ticker, session=session, limit=limit, strategy=strategy)
        return HistoricalSignalsResponse(ticker=ticker, session=session, total=len(signals), signals=[SignalRecord(**s) for s in signals])
    except ImportError:
        raise HTTPException(status_code=503, detail="Corpus not yet initialized")


async def get_kelly_recommendation(
    ticker: str = Query(..., description="Instrument ticker"),
    setup: str = Query("QT_Q1_SWEEP_REVERSAL", description="Strategy/setup name"),
    session: str = Query("london_open", description="Session"),
):
    try:
        from corpus import compute_kelly
        kelly = await compute_kelly(ticker=ticker, setup=setup, session=session)
        if not kelly or kelly.get("total_signals", 0) < 10:
            return KellyRecommendation(
                ticker=ticker, setup=setup, session=session,
                total_signals=kelly.get("total_signals", 0) if kelly else 0,
                win_rate=0.0, avg_win_r=0.0, avg_loss_r=0.0,
                kelly_fraction=0.0, expected_value=0.0,
                recommendation="insufficient_data", action="wait",
                note=f"Need at least 10 resolved signals. Currently: {kelly.get('total_signals', 0) if kelly else 0}",
            )
        action_map = {
            "full_size": "trade — full position",
            "standard_size": "trade — standard position",
            "reduce_size": "trade — reduce size",
            "inverse_or_skip": "skip or trade inverse",
        }
        recommendation = kelly.get("recommendation", "inverse_or_skip")
        return KellyRecommendation(
            ticker=ticker, setup=setup, session=session,
            total_signals=kelly["total_signals"], win_rate=kelly["win_rate"],
            avg_win_r=kelly["avg_win_r"], avg_loss_r=kelly["avg_loss_r"],
            kelly_fraction=kelly["kelly_fraction"], expected_value=kelly["expected_value"],
            recommendation=recommendation, action=action_map.get(recommendation, "unknown"),
            note=f"Based on {kelly['total_signals']} resolved signals in corpus.",
        )
    except ImportError:
        raise HTTPException(status_code=503, detail="Corpus not yet initialized")


async def x402_well_known():
    base_url = os.getenv("PUBLIC_URL", "https://arrange-preamble-broadly.ngrok-free.dev")
    return {
        "version": 1,
        "resources": [
            f"{base_url}/api/v1/cycle-state/query",
            f"{base_url}/api/v1/signals/historical",
            f"{base_url}/api/v1/kelly/recommendation",
        ],
        "ownershipProofs": [os.getenv("PAY_TO_ADDRESS", "")],
        "instructions": (
            "AHU Holdings Signal Intelligence API. "
            "Quarterly cycle state corpus for MGC/MSIL London Open sessions."
        ),
    }


async def service_info():
    return {
        "service": "AHU Holdings Signal Intelligence",
        "version": "1.0.0",
        "description": "Quarterly cycle state corpus for systematic futures trading",
        "endpoints": {
            "/api/v1/cycle-state/query": {"price": "$0.10", "description": "Current cycle state for ticker/session"},
            "/api/v1/signals/historical": {"price": "$0.25", "description": "Historical signals with outcomes"},
            "/api/v1/kelly/recommendation": {"price": "$0.50", "description": "Kelly criterion sizing recommendation"},
        },
        "instruments": ["MGC", "MSIL", "SILN6", "MGCQ6"],
        "sessions": ["london_open", "ny_open", "asia"],
        "payment": "USDC on Base (testnet via exact scheme)",
    }



async def get_hlp_sentiment():
    db_path = "/app/hlp_history.db"
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute("""
            SELECT ts_ms, net_delta_usd
            FROM hlp_positions
            ORDER BY ts_ms DESC LIMIT 1
        """).fetchone()
        conn.close()

        if not row:
            return {"zScore": None, "signal": "neutral"}

        # Compute rolling stats from last 60 days
        cutoff = int((datetime.now() - timedelta(days=60)).timestamp() * 1000)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT MAX(ts_ms) as ts, net_delta_usd
            FROM hlp_positions
            WHERE ts_ms >= ?
            GROUP BY ts_ms
            ORDER BY ts
        """, (cutoff,)).fetchall()
        conn.close()

        values = [r["net_delta_usd"] for r in rows]
        if len(values) < 14:
            return {"zScore": None, "signal": "neutral"}

        mean = statistics.mean(values)
        stdev = statistics.stdev(values) if len(values) > 1 else 0
        if stdev == 0:
            return {"zScore": 0.0, "signal": "neutral"}

        z = (row["net_delta_usd"] - mean) / stdev
        z = round(z, 2)
        signal = "neutral"
        if z >= 2.5:
            signal = "retail_short_extreme"
        elif z <= -2.5:
            signal = "retail_long_extreme"

        return {"zScore": z, "signal": signal}
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"HLP data unavailable: {e}")


def register_x402_routes(app: FastAPI):
    app.add_api_route(
        "/.well-known/x402", x402_well_known, methods=["GET"],
        tags=["Discovery"], summary="x402scan discovery endpoint",
        include_in_schema=True, openapi_extra={"security": []},
    )
    app.add_api_route(
        "/api/v1/info", service_info, methods=["GET"],
        tags=["Info"], summary="Service info — free",
        include_in_schema=True, openapi_extra={"security": []},
    )
    app.add_api_route(
        "/api/v1/hlp/sentiment", get_hlp_sentiment, methods=["GET"],
        tags=["HLP"], summary="HLP vault sentiment z-score — free",
        include_in_schema=True, openapi_extra={"security": []},
    )
    app.add_api_route(
        "/api/v1/cycle-state/query", get_cycle_state_query, methods=["GET"],
        response_model=CycleStateResponse, tags=["Signal Intelligence"],
        summary="Query current cycle state ($0.10 USDC)",
        responses={
            402: {"description": "Payment required — x402 challenge", "content": {"application/json": {"schema": {"type": "object"}}}},
            200: {"description": "Cycle state data", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/CycleStateResponse"}}}},
            422: {"description": "Validation error", "content": {"application/json": {"schema": {"type": "object"}}}},
        },
        openapi_extra={
            "x-payment-info": {"protocols": ["x402"], "price": {"mode": "fixed", "currency": "USD", "amount": "0.10"}},
            "parameters": [
                {"name": "ticker", "in": "query", "required": True, "schema": {"type": "string"}, "description": "Instrument ticker e.g. MGC, MSIL, SILN6"},
                {"name": "session", "in": "query", "required": False, "schema": {"type": "string", "enum": ["london_open", "ny_open", "asia"]}, "description": "Session: london_open | ny_open | asia"},
            ],
        },
    )
    app.add_api_route(
        "/api/v1/signals/historical", get_historical_signals, methods=["GET"],
        response_model=HistoricalSignalsResponse, tags=["Signal Intelligence"],
        summary="Historical signals with outcomes ($0.25 USDC)",
        responses={
            402: {"description": "Payment required — x402 challenge", "content": {"application/json": {"schema": {"type": "object"}}}},
            200: {"description": "Historical signal records", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/HistoricalSignalsResponse"}}}},
            422: {"description": "Validation error", "content": {"application/json": {"schema": {"type": "object"}}}},
        },
        openapi_extra={
            "x-payment-info": {"protocols": ["x402"], "price": {"mode": "fixed", "currency": "USD", "amount": "0.25"}},
            "parameters": [
                {"name": "ticker", "in": "query", "required": True, "schema": {"type": "string"}, "description": "Instrument ticker"},
                {"name": "session", "in": "query", "required": False, "schema": {"type": "string", "enum": ["london_open", "ny_open", "asia"]}, "description": "Session filter"},
                {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer", "maximum": 100}, "description": "Number of signals to return"},
                {"name": "strategy", "in": "query", "required": False, "schema": {"type": "string"}, "description": "Filter by strategy name"},
            ],
        },
    )
    app.add_api_route(
        "/api/v1/kelly/recommendation", get_kelly_recommendation, methods=["GET"],
        response_model=KellyRecommendation, tags=["Signal Intelligence"],
        summary="Kelly criterion recommendation ($0.50 USDC)",
        responses={
            402: {"description": "Payment required — x402 challenge", "content": {"application/json": {"schema": {"type": "object"}}}},
            200: {"description": "Kelly analysis and sizing recommendation", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/KellyRecommendation"}}}},
            422: {"description": "Validation error", "content": {"application/json": {"schema": {"type": "object"}}}},
        },
        openapi_extra={
            "x-payment-info": {"protocols": ["x402"], "price": {"mode": "fixed", "currency": "USD", "amount": "0.50"}},
            "parameters": [
                {"name": "ticker", "in": "query", "required": True, "schema": {"type": "string"}, "description": "Instrument ticker"},
                {"name": "setup", "in": "query", "required": False, "schema": {"type": "string"}, "description": "Strategy/setup name"},
                {"name": "session", "in": "query", "required": False, "schema": {"type": "string", "enum": ["london_open", "ny_open", "asia"]}, "description": "Session"},
            ],
        },
    )
    print("x402 routes registered:")
    print("  GET /.well-known/x402              [free  — discovery]")
    print("  GET /api/v1/info                   [free  — service info]")
    print("  GET /api/v1/cycle-state/query      [$0.10 — cycle state]")
    print("  GET /api/v1/signals/historical     [$0.25 — historical signals]")
    print("  GET /api/v1/kelly/recommendation   [$0.50 — kelly recommendation]")