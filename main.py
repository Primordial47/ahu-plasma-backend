"""
AHU Holdings — Trading Signal Backend v3.2 + QT CYCLE INTEGRATION + OpenAPI + x402
---------
- Webhook gate with QT level detection (Q1 TMSO/PMO)
- Quarterly cycle framework validation
- Filtered performance tracking by strategy (London Open vs QT Q1)
- Gate inspection and hot-update endpoints
- ChromaDB signal archive with QT metadata
- Validation agent integration
- OpenAPI documentation with x402 payment integration
"""

import os
import json
import uuid
import asyncio
import httpx
import chromadb
import redis
from datetime import datetime, timezone, timedelta
from typing import Optional
from collections import deque
from fastapi import FastAPI, Request, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.openapi.utils import get_openapi

# from corpus import resolve_outcome as corpus_resolve_outcome
# from corpus_outcome_resolver import CorpusOutcomeResolver, attach_auto_resolved_outcome

# ── Config ────────────────────────────────────────────────────────────────────
WEBHOOK_SECRET      = os.getenv("WEBHOOK_SECRET", "ahu_wealth47_2026")
AUTO_EXECUTE        = os.getenv("AUTO_EXECUTE", "false").lower() == "true"
MAX_SIGNALS         = 200
REDIS_URL           = os.getenv("REDIS_URL", "redis://localhost:6379/0")
REJECTION_LOG       = "signal-corpus/rejected.jsonl"
PAY_TO_ADDRESS      = os.getenv("PAY_TO_ADDRESS", "0x...")  # Base wallet address for x402

# ── Clients ───────────────────────────────────────────────────────────────────
chroma_client     = chromadb.PersistentClient(path="./signal_archive")
signal_collection = chroma_client.get_or_create_collection("signal_history")

# Redis client with fallback
redis_client = None
try:
    redis_client = redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=3)
    redis_client.ping()
    print("[OK] Redis connected")
except Exception as e:
    print(f"[WARN] Redis unavailable: {e}. Using in-memory fallback.")

# In-memory fallback for dedup
_memory_dedup = {}
_memory_dedup_timestamps = {}

# Create signal-corpus directory if needed
os.makedirs("signal-corpus", exist_ok=True)

# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(
    title="AHU Trading Signal Backend",
    version="3.2.0",
    description="Quarterly cycle-aware futures trading signal platform with cycle state snapshots and price resolution",
    contact={
        "name": "AHU Holdings",
        "url": "https://ahu-holdings.com",
        "email": "signals@ahu-holdings.com",
    },
    license_info={
        "name": "Proprietary — AHU Holdings LLC",
        "url": "https://ahu-holdings.com/license",
    },
    tags=[
        {"name": "signals", "description": "Signal ingestion and archival"},
        {"name": "outcomes", "description": "Outcome resolution and recording"},
        {"name": "analytics", "description": "Performance analytics and filtering"},
        {"name": "configuration", "description": "Gate rules and configuration"},
        {"name": "corpus", "description": "Signal corpus queries (x402 paid)"},
    ],
    openapi_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Custom OpenAPI function for x402 guidance ──
def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        description=getattr(app, "description", ""),
        routes=app.routes,
        tags=getattr(app, "openapi_tags", None),
    )
    openapi_schema.setdefault("info", {})["x-guidance"] = (
        "Query recent cycle state, historical signals, and Kelly sizing. "
        "Paid endpoints require USDC payment on Base via x402 per-call."
    )
    # Add contact email for x402scan discovery
    openapi_schema.setdefault("info", {})["contact"] = {"email": "ahu@ahu-holdings.com"}
    # Add Bazaar schema extensions for x402scan discovery
    openapi_schema.setdefault("extensions", {})["bazaar"] = {
        "schema": {
            "properties": {
                "input": {
                    "type": "object",
                    "properties": {
                        "ticker": {"type": "string"},
                        "session": {"type": "string", "enum": ["london_open", "ny_open", "asia"]}
                    },
                    "required": ["ticker"]
                },
                "output": {
                    "type": "object",
                    "properties": {
                        "ticker": {"type": "string"},
                        "session": {"type": "string"},
                        "qt_level": {"type": ["string", "null"]},
                        "price_position": {"type": ["string", "null"]},
                        "entry_vector": {"type": ["string", "null"]},
                        "session_phase": {"type": ["string", "null"]},
                        "tmso": {"type": ["number", "null"]},
                        "mid": {"type": ["number", "null"]},
                        "q3": {"type": ["number", "null"]},
                        "gap_type": {"type": ["string", "null"]},
                        "gap_size": {"type": ["number", "null"]},
                        "smt_confirmed": {"type": ["boolean", "null"]},
                        "signal_count": {"type": "integer"},
                        "last_updated": {"type": "string"}
                    },
                    "required": ["ticker", "session", "signal_count", "last_updated"]
                }
            }
        }
    }
    app.openapi_schema = openapi_schema
    return app.openapi_schema

app.openapi = custom_openapi

@app.get("/openapi.json", include_in_schema=False)
async def openapi_endpoint():
    return JSONResponse(custom_openapi())

# ── x402 Payment Layer ────────────────────────────────────────────────────────
from x402_service import init_x402, register_x402_routes
init_x402(app)
register_x402_routes(app)

# ── In-memory live feed ───────────────────────────────────────────────────────
signals: deque = deque(maxlen=MAX_SIGNALS)
stats = {"total": 0, "long": 0, "short": 0, "last_ticker": None}

# ── Webhook Gate (EVAL MODE) ──────────────────────────────────────────────────
GATE_RULES = {
    "allowed_tickers": ["MGC", "MGC1!", "MSIL", "SI1!", "XAUUSD", "XAGUSD"],
    "allowed_actions": ["sell"],
    "allowed_sessions": ["london_open"],
    "allowed_strategies": ["QT_Q1_LONDON_OPEN", "LONDON_OPEN_SELL"],
    "secret": "ahu_wealth47_2026",
    "london_open_utc_start": 8,
    "london_open_utc_end": 10,
    "min_price": {"MGC": 2800.0, "MSIL": 20.0},
    "max_price": {"MGC": 4500.0, "MSIL": 60.0},
}

TICKER_ALIASES = {
    "MGC1!": "MGC",
    "SI1!": "MSIL",
    "XAUUSD": "MGC",
    "XAGUSD": "MSIL",
}

def gate_check(payload: dict) -> dict:
    """Validate incoming webhook payload. Returns {passed: bool, reason: str, severity: str}"""
    now_utc = datetime.now(timezone.utc)
    
    # 1. Secret validation
    if payload.get("secret") != GATE_RULES["secret"]:
        return {"passed": False, "reason": "invalid_secret", "severity": "SECURITY"}
    
    # 2. Ticker validation
    raw_ticker = payload.get("ticker", "").upper()
    ticker = TICKER_ALIASES.get(raw_ticker, raw_ticker.replace("1!", ""))
    allowed = [t.replace("1!", "") for t in GATE_RULES["allowed_tickers"]]
    if ticker not in allowed:
        return {"passed": False, "reason": f"ticker_not_allowed:{ticker}", "severity": "FILTER"}
    
    # 3. Direction validation
    action = payload.get("action", "").lower()
    if action not in GATE_RULES["allowed_actions"]:
        return {"passed": False, "reason": f"action_blocked:{action}", "severity": "EDGE_GUARD"}
    
    # 4. Session time validation — London Open only: 8-10 UTC
    hour_utc = now_utc.hour
    in_london_open = GATE_RULES["london_open_utc_start"] <= hour_utc < GATE_RULES["london_open_utc_end"]
    if not in_london_open:
        return {"passed": False, "reason": f"outside_session:hour_utc={hour_utc}", "severity": "SESSION"}
    
    # 5. Price sanity check
    try:
        price = float(payload.get("price", 0))
        if ticker in GATE_RULES["min_price"]:
            if price < GATE_RULES["min_price"][ticker] or price > GATE_RULES["max_price"][ticker]:
                return {"passed": False, "reason": f"price_out_of_range:{price}", "severity": "DATA"}
    except (ValueError, TypeError):
        return {"passed": False, "reason": "invalid_price", "severity": "DATA"}
    
    # 6. Duplicate check
    if is_duplicate_signal(ticker, action, window_seconds=300):
        return {"passed": False, "reason": "duplicate_signal_within_5m", "severity": "DEDUPE"}
    
    return {"passed": True, "reason": "all_checks_passed", "severity": "NONE"}

def is_duplicate_signal(ticker: str, action: str, window_seconds: int = 300) -> bool:
    """Check Redis (or fallback) for identical signal within dedup window."""
    key = f"dedup:{ticker}:{action}"
    now = datetime.now(timezone.utc).timestamp()
    
    if redis_client:
        try:
            exists = redis_client.get(key)
            if exists:
                return True
            redis_client.setex(key, window_seconds, "1")
            return False
        except Exception as e:
            print(f"[WARN] Redis dedup failed: {e}, falling back to memory")
    
    # In-memory fallback
    if key in _memory_dedup_timestamps:
        age = now - _memory_dedup_timestamps[key]
        if age < window_seconds:
            return True
    
    _memory_dedup[key] = "1"
    _memory_dedup_timestamps[key] = now
    return False

def log_rejection(reason: str, severity: str, payload: dict):
    """Log rejected alert to JSONL file."""
    rejection_entry = {
        "timestamp": datetime.now(timezone.utc).isoformat() + "Z",
        "reason": reason,
        "severity": severity,
        "payload": payload if severity != "SECURITY" else "REDACTED"
    }
    try:
        with open(REJECTION_LOG, "a") as f:
            json.dump(rejection_entry, f)
            f.write("\n")
    except Exception as e:
        print(f"[WARN] Failed to log rejection: {e}")

def now_iso():
    return datetime.now(timezone.utc).isoformat()

def truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)

def parse_optional_float(value, default: Optional[float] = None) -> Optional[float]:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default

def classify_window(dt_utc: datetime) -> dict:
    et_offset = -4
    dt_et = dt_utc + timedelta(hours=et_offset)
    hour_et = dt_et.hour + dt_et.minute / 60.0
    if 3 <= hour_et < 5:
        return {"label": "London Open", "window_key": "london_open"}
    elif 5 <= hour_et < 10:
        return {"label": "London Session", "window_key": "london_session"}
    return {"label": "Off Hours", "window_key": "off_hours"}

# ═════════════════════════════════════════════════════════════════════════════
# WEBHOOK
# ═════════════════════════════════════════════════════════════════════════════
@app.post("/webhook", tags=["signals"], openapi_extra={"security": []})
async def receive_alert(request: Request):
    """Ingest a TradingView alert or external signal. Public endpoint — no auth required."""
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {str(e)}")

    signal_id = str(uuid.uuid4())
    bypass_gate = truthy(body.get("bypass_gate", False))

    # Gate bypass is for offline/backfill evaluation only; keep secret validation.
    if bypass_gate and body.get("secret") != GATE_RULES["secret"]:
        gate_result = {"passed": False, "reason": "invalid_secret", "severity": "SECURITY"}
    elif bypass_gate:
        gate_result = {"passed": True, "reason": "bypass_gate", "severity": "EVAL"}
    else:
        gate_result = gate_check(body)
    
    if not gate_result["passed"]:
        log_rejection(gate_result["reason"], gate_result["severity"], body)
        return {
            "status": "received",
            "signal_id": signal_id,
            "gate": gate_result["reason"],
            "ingested": False
        }

    # Gate passed — ingest to archive
    action = body.get("action", "").lower()
    ticker = body.get("ticker", "UNKNOWN").upper()
    try:
        price = float(body.get("price", 0))
    except:
        price = 0.0
    
    now_utc = datetime.now(timezone.utc)
    ingested_at = now_utc.isoformat()
    bar_timestamp = body.get("bar_timestamp") or body.get("timestamp") or ingested_at
    window = classify_window(now_utc)
    
    # Extract QT fields if present
    strategy = body.get("strategy", "LONDON_OPEN_SELL")
    source = body.get("source") or request.headers.get("X-Signal-Source") or "tradingview"
    external_id = body.get("external_id") or signal_id
    qt_level = body.get("qt_level", None)
    tmso = body.get("tmso", None)
    pmo = body.get("pmo", None)
    cycle_phase = body.get("cycle_phase", None)
    risk_unit = parse_optional_float(body.get("risk_r"), 8.0) or 8.0
    rr_target = parse_optional_float(body.get("rr_target"), 3.0) or 3.0
    stop_price = parse_optional_float(body.get("stop_price"))
    target_price = parse_optional_float(body.get("target_price"))

    if stop_price is None:
        stop_price = price + risk_unit if action == "sell" else price - risk_unit
    if target_price is None:
        target_price = price - (risk_unit * rr_target) if action == "sell" else price + (risk_unit * rr_target)

    signal = {
        "signal_id": signal_id,
        "timestamp": ingested_at,
        "bar_timestamp": bar_timestamp,
        "ingested_at": ingested_at,
        "resolved_at": None,
        "external_id": external_id,
        "ticker": ticker,
        "action": action,
        "price": price,
        "window": window.get("label", ""),
        "window_key": window.get("window_key", ""),
        "source": source,
        "strategy": strategy,
        "qt_level": qt_level,
        "tmso": tmso,
        "pmo": pmo,
        "cycle_phase": cycle_phase,
        "rec_action": "RIDE",
        "conviction": "HIGH",
        "target_price": target_price,
        "stop_price": stop_price,
        "p_win": 0.842,
        "ev": 868,
        "size_modifier": 1.0,
        "trade": True,
        "outcome": "pending",
        "pnl_r": None,
    }

    # Build metadata for ChromaDB
    metadata = {
        "signal_id": signal_id,
        "external_id": external_id,
        "ticker": ticker,
        "action": action,
        "source": source,
        "window_key": window.get("window_key", ""),
        "price": price,
        "target_price": target_price,
        "stop_price": stop_price,
        "strategy": strategy,
        "outcome": "pending",
        "pnl_r": 0.0,
        "p_win": 0.842,
        "timestamp": ingested_at,
        "bar_timestamp": bar_timestamp,
        "ingested_at": ingested_at,
        "resolved_at": "",
        "bypass_gate": bypass_gate,
    }
    
    # Add QT fields to metadata if present
    if qt_level:
        metadata["qt_level"] = qt_level
    if tmso:
        metadata["tmso"] = tmso
    if pmo:
        metadata["pmo"] = pmo
    if cycle_phase:
        metadata["cycle_phase"] = cycle_phase

    # HLP Sentiment enrichment (Free Hyperliquid source)
    # Only for QT_Q1_LONDON_OPEN sell signals — our primary methodology
    if strategy == "QT_Q1_LONDON_OPEN" and action == "sell":
        try:
            from hlp_sentiment_client import get_current_hlp_zscore
            hlp_zscore = get_current_hlp_zscore()
            if hlp_zscore is not None:
                metadata["hlp_z_score"] = hlp_zscore
                metadata["hlp_signal"] = "retail_short_extreme" if hlp_zscore >= 2.5 else "neutral"
                print(f"[HLP] Signal {signal_id}: z-score={hlp_zscore:.2f}")
            else:
                metadata["hlp_z_score"] = -999.0
                metadata["hlp_signal"] = "neutral"
                print(f"[HLP] Signal {signal_id}: insufficient history (z-score=None)")
        except Exception as e:
            # Silent fail — HLP sentiment is enrichment, not required
            print(f"[HLP] Signal {signal_id}: enrichment error: {e}")
            metadata["hlp_z_score"] = -999.0
            metadata["hlp_signal"] = "neutral"

    try:
        signal_collection.add(
            documents=[f"signal:{ticker}:{action}:{strategy}"],
            metadatas=[metadata],
            ids=[signal_id],
        )
    except Exception as e:
        print(f"[WARN] ChromaDB ingest failed: {e}")

    signals.appendleft(signal)
    stats["total"] += 1

    return {
        "status": "ingested",
        "signal_id": signal_id,
        "gate": "passed",
        "ingested": True,
        "strategy": strategy,
        "source": source,
        "external_id": external_id,
        "bar_timestamp": bar_timestamp,
        "ingested_at": ingested_at,
        "qt_level": qt_level,
        "rec_action": "RIDE",
        "conviction": "HIGH",
        "p_win": 0.842,
        "ev": 868,
        "trade": True,
    }

@app.post("/outcome", tags=["outcomes"], openapi_extra={"security": []})
async def record_outcome(request: Request):
    """Record a manual trade outcome. Public endpoint."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    signal_id = body.get("signal_id")
    outcome = body.get("outcome", "").lower()
    pnl_r = float(body.get("pnl_r", 0))

    if not signal_id:
        raise HTTPException(status_code=400, detail="signal_id required")
    if outcome not in ("win", "loss", "scratch", "skip_confirmed"):
        raise HTTPException(status_code=400, detail="invalid outcome")

    try:
        existing = signal_collection.get(ids=[signal_id])
        if not existing["ids"]:
            raise HTTPException(status_code=404, detail="signal_id not found")

        meta = existing["metadatas"][0]
        meta["outcome"] = outcome
        meta["pnl_r"] = pnl_r
        meta["resolved_at"] = now_iso()
        signal_collection.update(ids=[signal_id], metadatas=[meta])

        corpus_outcome = {
            "signal_id": signal_id,
            "resolved_at": meta["resolved_at"],
            "auto_resolved": False,
            "outcome": outcome,
            "pnl_r": pnl_r,
        }
        corpus_resolve_outcome(signal_id, corpus_outcome)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {"status": "recorded", "signal_id": signal_id, "outcome": outcome, "pnl_r": pnl_r}

@app.post("/outcome/auto-resolve", tags=["outcomes"], openapi_extra={"security": []})
async def auto_resolve_outcome(request: Request):
    """Auto-resolve a signal using session high/low/close. Public endpoint."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    signal_id = body.get("signal_id")
    session_high = parse_optional_float(body.get("session_high"))
    session_low = parse_optional_float(body.get("session_low"))
    session_close = parse_optional_float(body.get("session_close"))
    session_open = parse_optional_float(body.get("session_open"))

    if not signal_id:
        raise HTTPException(status_code=400, detail="signal_id required")
    if session_high is None or session_low is None:
        raise HTTPException(status_code=400, detail="session_high and session_low are required")

    try:
        existing = signal_collection.get(ids=[signal_id])
        if not existing["ids"]:
            raise HTTPException(status_code=404, detail="signal_id not found")

        meta = existing["metadatas"][0]
        signal_dict = {
            "price": meta.get("price"),
            "stop_price": meta.get("stop_price"),
            "target_price": meta.get("target_price"),
            "action": meta.get("action"),
            "ticker": meta.get("ticker"),
            "timestamp": meta.get("timestamp"),
        }

        resolver = CorpusOutcomeResolver()
        resolution = resolver.resolve_signal_outcome(
            signal_dict,
            session_high=session_high,
            session_low=session_low,
            session_close=session_close,
            session_open=session_open,
        )

        outcome_label = resolution.outcome_label
        pnl_r = resolution.pnl_r
        resolved_at = now_iso()

        meta["outcome"] = outcome_label
        meta["pnl_r"] = pnl_r
        meta["resolved_at"] = resolved_at
        signal_collection.update(ids=[signal_id], metadatas=[meta])

        attach_auto_resolved_outcome(signal_id, resolution)

        return {
            "status": "auto_resolved",
            "signal_id": signal_id,
            "outcome": outcome_label,
            "pnl_r": pnl_r,
            "outcome_type": resolution.outcome_type.value,
            "notes": resolution.notes,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/signals", tags=["analytics"], openapi_extra={"security": []})
async def get_signals(limit: int = Query(default=50)):
    """List recent live signals. Public endpoint."""
    return list(signals)[:limit]

@app.get("/archive", tags=["corpus"], openapi_extra={"security": []})
async def get_archive(limit: int = Query(default=100)):
    """Query the signal archive. Public endpoint."""
    try:
        all_records = signal_collection.get(include=["metadatas"])
        records = []
        for i, sid in enumerate(all_records["ids"]):
            meta = all_records["metadatas"][i]
            records.append({**meta, "signal_id": sid})
        records.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
        return records[:limit]
    except Exception as e:
        return {"error": str(e)}

@app.get("/performance", tags=["analytics"], openapi_extra={"security": []})
async def get_performance():
    """Overall performance across all signals. Public endpoint."""
    try:
        all_records = signal_collection.get(include=["metadatas"])
        metas = all_records["metadatas"]
        completed = [m for m in metas if m.get("outcome", "pending") != "pending"]
        wins = [m for m in completed if m.get("outcome") == "win"]
        losses = [m for m in completed if m.get("outcome") == "loss"]
        total_c = len(completed) or 1
        avg_r = round(sum(float(m.get("pnl_r", 0)) for m in completed) / total_c, 2)
        return {
            "summary": [
                {"metric": "Total Archived", "value": len(metas)},
                {"metric": "Completed", "value": len(completed)},
                {"metric": "Wins", "value": len(wins)},
                {"metric": "Losses", "value": len(losses)},
                {"metric": "Win Rate", "value": f"{round(len(wins)/total_c*100, 1)}%"},
                {"metric": "Avg R", "value": avg_r},
            ]
        }
    except Exception as e:
        return {"error": str(e)}

@app.get("/performance/filtered", tags=["analytics"], openapi_extra={"security": []})
async def filtered_performance():
    """Performance for MGC/MSIL london_open sells only. Public endpoint."""
    try:
        all_records = signal_collection.get(include=["metadatas"])
        metas = all_records["metadatas"]
        
        filtered = []
        for m in metas:
            try:
                price = float(m.get("price", 0))
            except:
                price = 0.0
            
            if (
                m.get("ticker") in ["MGC", "MSIL"] and
                m.get("action") == "sell" and
                m.get("window_key") == "london_open" and
                m.get("source") != "backfill_v2" and
                m.get("outcome") in ["win", "loss"] and
                price < 4000
            ):
                filtered.append(m)
        
        wins = sum(1 for r in filtered if r.get("outcome") == "win")
        losses = sum(1 for r in filtered if r.get("outcome") == "loss")
        total = wins + losses
        
        return {
            "setup": "MGC/MSIL sell, london_open only, live signals",
            "total_resolved": total,
            "wins": wins,
            "losses": losses,
            "win_rate": f"{wins/total*100:.1f}%" if total > 0 else "N/A",
            "data_quality": "live_only",
            "backfill_excluded": True,
            "sample_size_warning": total < 30
        }
    except Exception as e:
        return {"error": str(e)}

@app.get("/performance/qt_q1", tags=["analytics"], openapi_extra={"security": []})
async def filtered_qt_performance():
    """Performance for QT Q1 TMSO entry strategy. Public endpoint."""
    try:
        all_records = signal_collection.get(include=["metadatas"])
        metas = all_records["metadatas"]
        
        filtered = []
        for m in metas:
            if (
                m.get("ticker") in ["MGC", "MSIL"] and
                m.get("action") == "sell" and
                m.get("strategy") == "QT_Q1_LONDON_OPEN" and
                m.get("source") != "backfill_v2" and
                m.get("outcome") in ["win", "loss"]
            ):
                filtered.append(m)
        
        wins = sum(1 for r in filtered if r.get("outcome") == "win")
        losses = sum(1 for r in filtered if r.get("outcome") == "loss")
        total = wins + losses
        
        return {
            "setup": "QT Q1 TMSO Entry (Quarterly Cycle)",
            "total_resolved": total,
            "wins": wins,
            "losses": losses,
            "win_rate": f"{wins/total*100:.1f}%" if total > 0 else "N/A",
            "data_quality": "live_qt_signals",
            "sample_size_warning": total < 30
        }
    except Exception as e:
        return {"error": str(e)}

@app.get("/validation/latest", tags=["configuration"], openapi_extra={"security": []})
async def get_latest_validation():
    """Get latest validation results. Public endpoint."""
    try:
        with open("gate_validation_results.json") as f:
            return json.load(f)
    except:
        return {"status": "no_results", "message": "Run gate_validator.py first"}

@app.post("/gate/rules/apply", tags=["configuration"], openapi_extra={"security": []})
async def apply_new_rules(rule_name: str):
    """Apply a pre-configured gate rule. Public endpoint."""
    config_map = {
        "baseline_8_10_mgc_msil_sell": {
            "london_open_utc_start": 8,
            "london_open_utc_end": 10,
            "allowed_tickers": ["MGC", "MSIL"],
        },
        "tight_window_8_9_mgc_msil_sell": {
            "london_open_utc_start": 8,
            "london_open_utc_end": 9,
            "allowed_tickers": ["MGC", "MSIL"],
        },
        "mgc_only_8_10_sell": {
            "london_open_utc_start": 8,
            "london_open_utc_end": 10,
            "allowed_tickers": ["MGC"],
        },
    }
    
    if rule_name not in config_map:
        raise HTTPException(status_code=400, detail=f"Unknown rule: {rule_name}")
    
    updates = config_map[rule_name]
    for key, value in updates.items():
        if key in GATE_RULES:
            GATE_RULES[key] = value
    
    return {
        "status": "applied",
        "rule_name": rule_name,
        "timestamp": now_iso(),
        "active_rules": GATE_RULES
    }

@app.get("/gate/rules", tags=["configuration"], openapi_extra={"security": []})
async def get_gate_rules():
    """Inspect active gate configuration. Public endpoint."""
    return {
        "allowed_tickers": GATE_RULES["allowed_tickers"],
        "allowed_actions": GATE_RULES["allowed_actions"],
        "allowed_strategies": GATE_RULES.get("allowed_strategies", []),
        "session_window_utc": f"{GATE_RULES['london_open_utc_start']:02d}:00-{GATE_RULES['london_open_utc_end']:02d}:00",
        "dedup_window_seconds": 300,
        "status": "active"
    }

@app.get("/gate/rejections", tags=["configuration"], openapi_extra={"security": []})
async def get_rejections(limit: int = Query(default=50)):
    """View recent rejected alerts. Public endpoint."""
    rejections = []
    if os.path.exists(REJECTION_LOG):
        with open(REJECTION_LOG, "r") as f:
            for line in f:
                try:
                    rejections.append(json.loads(line.strip()))
                except:
                    pass
    return {
        "total": len(rejections),
        "recent": rejections[-limit:]
    }

@app.post("/gate/rules/update", tags=["configuration"], openapi_extra={"security": []})
async def update_gate_rules(updates: dict):
    """Hot-update gate rules without restart. Public endpoint."""
    for key, value in updates.items():
        if key in GATE_RULES:
            GATE_RULES[key] = value
    return {"status": "updated", "rules": GATE_RULES}

# ─── Payment & Subscription Endpoints ──────────────────────────────────────────
from typing import Optional
import jwt
import sqlite3
import time

# Subscription DB
SUB_DB_PATH = "subscriptions.db"

def init_sub_db():
    with sqlite3.connect(SUB_DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                wallet TEXT NOT NULL UNIQUE,
                tier TEXT NOT NULL DEFAULT 'plasma_monthly',
                status TEXT NOT NULL DEFAULT 'active',
                current_period_start INTEGER NOT NULL,
                current_period_end INTEGER NOT NULL,
                payment_tx TEXT,
                facilitator_response TEXT,
                created_at INTEGER DEFAULT (strftime('%s','now')),
                updated_at INTEGER DEFAULT (strftime('%s','now'))
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sub_wallet ON subscriptions(wallet)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sub_status ON subscriptions(status)")
        conn.commit()

# JWT Secret (in production, use env var)
JWT_SECRET = os.getenv("JWT_SECRET", "ahu-plasma-secret-change-in-production")
JWT_ALGORITHM = "HS256"
SESSION_DURATION_HOURS = 24

def create_session_token(wallet: str, tier: str = "plasma_monthly", duration_hours: int = SESSION_DURATION_HOURS) -> str:
    now = int(time.time())
    payload = {
        "sub": wallet.lower(),
        "tier": tier,
        "iat": int(time.time()),
        "exp": int(time.time()) + duration_hours * 3600,
        "scope": ["dashboard", "api:cycle-state", "api:kelly", "api:signals"]
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)

def decode_session_token(token: str) -> Optional[dict]:
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        return {"error": "expired"}
    except jwt.InvalidTokenError:
        return {"error": "invalid"}

def sync_subscription(wallet: str, tx_hash: str, facilitator_resp: dict, tier: str = "plasma_monthly", duration_hours: int = 24):
    now = int(time.time())
    period_end = now + duration_hours * 3600
    with sqlite3.connect(SUB_DB_PATH) as conn:
        conn.execute("""
            INSERT INTO subscriptions (wallet, tier, status, current_period_start, current_period_end, payment_tx, facilitator_response)
            VALUES (?, ?, 'active', ?, ?, ?, ?)
            ON CONFLICT(wallet) DO UPDATE SET
                status = 'active',
                current_period_start = ?,
                current_period_end = ?,
                payment_tx = ?,
                facilitator_response = ?,
                updated_at = ?
        """, wallet, tier, int(time.time()), int(time.time()) + duration_hours * 3600, 
           tx_hash, json.dumps(facilitator_resp),
           int(time.time()), int(time.time()) + duration_hours * 3600,
           tx_hash, json.dumps(facilitator_resp), int(time.time()))
        conn.commit()

def get_subscription(wallet: str) -> Optional[dict]:
    with sqlite3.connect(SUB_DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM subscriptions WHERE wallet = ?", (wallet.lower(),)).fetchone()
        return dict(row) if row else None

# === Payment Endpoints ===

from pydantic import BaseModel
from x402.http import HTTPFacilitatorClient, FacilitatorConfig

class PaymentSessionRequest(BaseModel):
    wallet: str
    tier: str = "plasma_monthly"
    duration_hours: int = 24
    return_url: str = "https://app.plasma.com/dashboard"

class PaymentVerifyRequest(BaseModel):
    payment_tx: str
    wallet: str

# Initialize facilitator client for session creation
FACILITATOR_URL = os.getenv("X402_FACILITATOR", "https://x402.org/facilitator")
facilitator_client = HTTPFacilitatorClient(FacilitatorConfig(url=FACILITATOR_URL))

@app.post("/api/v1/payment/session", tags=["payment"], openapi_extra={"security": []})
async def create_payment_session(req: PaymentSessionRequest):
    """Create x402 payment session for Plasma dashboard access."""
    PAY_TO = os.getenv("PAY_TO_ADDRESS")
    if not PAY_TO:
        raise HTTPException(status_code=500, detail="PAY_TO_ADDRESS not configured")
    
    wallet = req.wallet.lower()
    amount_usd = 0.66  # $20/30 = $0.66/day
    
    try:
        from x402.http import PaymentOption
        from x402.http.types import RouteConfig
        
        # Create payment challenge via facilitator
        payment_option = PaymentOption(
            scheme="exact",
            network="eip155:8453",  # Base mainnet
            pay_to=PAY_TO,
            price=f"${amount_usd:.2f}"
        )
        
        # Create payment challenge ourselves (facilitator only verifies/settles)
        import secrets
        challenge_id = secrets.token_urlsafe(16)
        challenge_data = {
            "x402_version": 1,
            "challenge_id": challenge_id,
            "scheme": "exact",
            "network": "eip155:8453",  # Base mainnet
            "pay_to": PAY_TO,
            "amount_usd": f"{amount_usd:.2f}",
            "description": f"Plasma dashboard access - {req.tier}",
            "expires_at": int(time.time()) + 3600,  # 1 hour
            "metadata": {
                "tier": req.tier,
                "duration_hours": req.duration_hours,
                "wallet": wallet,
                "return_url": req.return_url
            }
        }
        
        # Construct payment URL for user to pay
        # Format: https://pay.x402.org/pay?challenge=<encoded_challenge>
        import base64
        import json
        challenge_json = json.dumps(challenge_data, separators=(',', ':'))
        challenge_b64 = base64.urlsafe_b64encode(challenge_json.encode()).decode().rstrip('=')
        payment_url = f"https://pay.x402.org/pay?challenge={challenge_b64}"
        
        return {
            "payment_url": payment_url,
            "challenge": challenge_data,
            "amount_usd": amount_usd,
            "network": "base",
            "pay_to": PAY_TO,
            "expires_at": challenge_data["expires_at"],
            "tier": req.tier
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create payment session: {str(e)}")

@app.post("/api/v1/payment/verify", tags=["payment"], openapi_extra={"security": []})
async def verify_payment(req: PaymentVerifyRequest):
    """Verify x402 payment and issue session token."""
    PAY_TO = os.getenv("PAY_TO_ADDRESS")
    if not PAY_TO:
        raise HTTPException(status_code=500, detail="PAY_TO_ADDRESS not configured")
    
    wallet = req.wallet.lower()
    
    try:
        # Import x402 payment types
        from x402.schemas import PaymentPayload, PaymentRequirements, PaymentPayloadV1, PaymentRequirementsV1
        
        # Verify payment via facilitator
        # The facilitator's verify method expects a PaymentPayload and PaymentRequirements
        # We need to construct these from the transaction hash
        # Note: This is a simplified implementation - in production you'd fetch the transaction
        # from the blockchain to get the full payload
        
        # For now, we'll use a simplified verification
        # Construct minimal payment payload for verification
        payment_payload = PaymentPayloadV1(
            x402_version=1,
            scheme="exact",
            network="eip155:8453",
            payload={
                "transaction_hash": req.payment_tx,
                "amount_usd": "0.66",
                "pay_to": PAY_TO,
                "network": "eip155:8453",
                "scheme": "exact",
            }
        )
        
        requirements = PaymentRequirementsV1(
            scheme="exact",
            network="eip155:8453",
            pay_to=PAY_TO,
            amount_usd="0.66",
        )
        
        verification = await facilitator_client.verify(payment_payload, requirements)
        
        if not verification.valid:
            raise HTTPException(status_code=400, detail="Payment verification failed")
        
        # Generate session token
        token = create_session_token(wallet, tier="plasma_monthly", duration_hours=24)
        
        # Sync subscription to DB
        sync_subscription(wallet, req.payment_tx, {
            "verified": True,
            "amount": 0.66,
            "network": "eip155:8453"
        })
        
        expires_at = int(time.time()) + 24 * 3600
        
        return {
            "access_token": token,
            "expires_at": expires_at,
            "tier": "plasma_monthly",
            "wallet": wallet
        }
        
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Payment verification failed: {str(e)}")

@app.get("/api/v1/payment/status", tags=["payment"])
async def payment_status(authorization: Optional[str] = None):
    """Check payment/session status."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    
    token = authorization.replace("Bearer ", "")
    decoded = decode_session_token(token)
    
    if "error" in decoded:
        raise HTTPException(status_code=401, detail=decoded["error"])
    
    wallet = decoded.get("sub")
    sub = get_subscription(wallet)
    
    return {
        "valid": True,
        "wallet": wallet,
        "tier": decoded.get("tier"),
        "expires_at": decoded.get("exp"),
        "scope": decoded.get("scope"),
        "subscription": sub
    }

@app.get("/api/v1/subscription/status", tags=["payment"])
async def subscription_status(authorization: Optional[str] = None):
    """Get subscription details for connected wallet."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    
    token = authorization.replace("Bearer ", "")
    decoded = decode_session_token(token)
    
    if "error" in decoded:
        raise HTTPException(status_code=401, detail=decoded["error"])
    
    wallet = decoded.get("sub")
    sub = get_subscription(wallet)
    
    if not sub:
        return {
            "wallet": wallet,
            "has_subscription": False,
            "message": "No subscription found. Visit /api/v1/payment/session to start."
        }
    
    now = int(time.time())
    is_expired = now > sub["current_period_end"]
    
    return {
        "wallet": wallet,
        "has_subscription": True,
        "tier": sub["tier"],
        "status": "expired" if is_expired else sub["status"],
        "current_period_start": sub["current_period_start"],
        "current_period_end": sub["current_period_end"],
        "is_expired": is_expired,
        "payment_tx": sub.get("payment_tx")
    }

# Initialize subscription DB
init_sub_db()

@app.get("/", tags=["signals"], openapi_extra={"security": []})
async def health():
    """Health check and service status. Public endpoint."""
    return {
        "status": "running",
        "version": "3.2.0",
        "eval_mode": True,
        "eval_setup": "MGC/MSIL shorts, London Open + QT Q1 TMSO",
        "signals_live": len(signals),
        "signals_archived": signal_collection.count(),
        "redis_status": "connected" if redis_client else "fallback",
        "strategies_active": ["LONDON_OPEN_SELL", "QT_Q1_LONDON_OPEN"],
        "pay_to_address": PAY_TO_ADDRESS,
    }
