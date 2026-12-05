"""Quotes API Endpoints for easy_tdx."""
from __future__ import annotations
from typing import Any
import os
import json
import logging
import threading

logger = logging.getLogger(__name__)
import time
import math
import numpy as np
import pandas as pd
from pydantic import BaseModel
from fastapi import APIRouter, Query
from easy_tdx.stock_lookup import get_stock_name, COMMON_STOCKS
from easy_tdx.market_data import fetch_security_kline, fetch_realtime_pool_quotes
from easy_tdx.MyTT import MA, MACD, RSI, KDJ, BOLL, ZIG, HHV, SUM, TD_SEQUENTIAL, EXPMA

router = APIRouter(prefix="/api/quotes", tags=["quotes"])

def safe_float(val: Any, default: float | None = None) -> float | None:
    """Ensure floats are JSON-compliant and never NaN or Inf."""
    if val is None:
        return default
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return round(f, 2)
    except Exception:
        return default

def safe_pe(val: Any) -> float | None:
    """Ensure PE values are valid non-zero numbers with 1 decimal precision, or None."""
    if val is None:
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f) or f == 0.0:
            return None
        return round(f, 1)
    except Exception:
        return None

def _get_market_suffix(sym: str) -> tuple[str, str]:
    raw_upper = sym.strip().upper()
    if raw_upper.endswith(".SH") or raw_upper.endswith("SH") or raw_upper.startswith("SH"):
        clean = raw_upper.replace(".SH", "").replace("SH", "").replace(".", "")
        return "SH", f"{clean}.SH"
    if raw_upper.endswith(".SZ") or raw_upper.endswith("SZ") or raw_upper.startswith("SZ"):
        clean = raw_upper.replace(".SZ", "").replace("SZ", "").replace(".", "")
        return "SZ", f"{clean}.SZ"
    if raw_upper.endswith(".BJ") or raw_upper.endswith("BJ") or raw_upper.startswith("BJ"):
        clean = raw_upper.replace(".BJ", "").replace("BJ", "").replace(".", "")
        return "BJ", f"{clean}.BJ"
    if raw_upper.endswith(".HY") or raw_upper.endswith("HY") or raw_upper.startswith("HY"):
        clean = raw_upper.replace(".HY", "").replace("HY", "").replace(".", "")
        return "HY", f"{clean}.HY"
    if raw_upper.endswith(".BK") or raw_upper.endswith("BK") or raw_upper.startswith("BK"):
        clean = raw_upper.replace(".BK", "").replace("BK", "").replace(".", "")
        return "HY", f"{clean}.HY"

    clean_sym = raw_upper.replace(".", "").replace("HY", "").replace("BK", "")
    if clean_sym in ("999999", "999998", "999997"):
        return "SH", f"{clean_sym}.SH"
    if clean_sym.startswith("88"):
        return "HY", f"{clean_sym}.HY"
    elif clean_sym.startswith(("50", "51", "52", "56", "58", "60", "68", "99")):
        return "SH", f"{clean_sym}.SH"
    elif clean_sym.startswith(("00", "15", "16", "18", "30", "399")):
        return "SZ", f"{clean_sym}.SZ"
    elif clean_sym.startswith(("4", "83", "87", "92")):
        return "BJ", f"{clean_sym}.BJ"
    return "SZ", f"{clean_sym}.SZ"

def _get_board_tag(sym: str) -> dict[str, str]:
    raw_upper = sym.strip().upper()
    clean = (
        raw_upper
        .replace(".SH", "").replace("SH", "")
        .replace(".SZ", "").replace("SZ", "")
        .replace(".BJ", "").replace("BJ", "")
        .replace(".HY", "").replace("HY", "")
        .replace(".BK", "").replace("BK", "")
        .replace(".", "")
    )
    is_sh = raw_upper.endswith(".SH") or raw_upper.endswith("SH") or raw_upper.startswith("SH")
    if clean == "999688" or (clean == "000688" and is_sh):
        return {"label": "科", "color": "#a855f7"}
    if clean in ("999999", "000300", "399300", "399001") or (clean in ("000001", "000016", "000852", "000905") and is_sh):
        return {"label": "指", "color": "#3b82f6"}
    if clean == "399006":
        return {"label": "创", "color": "#f97316"}
    if clean == "899050":
        return {"label": "北", "color": "#06b6d4"}
    if clean.startswith("88"):
        return {"label": "板", "color": "#ec4899"}
    elif clean.startswith(("300", "301")):
        return {"label": "创", "color": "#f97316"}
    elif clean.startswith("688"):
        return {"label": "科", "color": "#a855f7"}
    elif clean.startswith(("4", "8", "9")):
        return {"label": "北", "color": "#06b6d4"}
    return {"label": "主", "color": "#3b82f6"}

from pydantic import BaseModel

class WatchlistUpdateRequest(BaseModel):
    symbols: list[str]

_REALTIME_QUOTES_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_REALTIME_QUOTES_LOCK = threading.Lock()
REALTIME_TTL = 5.0

_STOCK_CAPITAL_CACHE: dict[str, tuple[float, float, float]] = {}  # clean_sym -> (timestamp, tot_shares_wan, flt_shares_wan)
_STOCK_CAPITAL_LOCK = threading.Lock()

def _get_stock_capital_shares(clean_sym: str) -> tuple[float, float]:
    """返回 (总股本万股, 流通股本万股)。优先查缓存，未命中则从 TDX 财务信息读取。"""
    now = time.time()
    with _STOCK_CAPITAL_LOCK:
        if clean_sym in _STOCK_CAPITAL_CACHE:
            ts, tot_w, flt_w = _STOCK_CAPITAL_CACHE[clean_sym]
            if now - ts < 86400.0:
                return tot_w, flt_w
    try:
        from easy_tdx.market_data import _get_or_create_client
        from easy_tdx.models.enums import Market
        mkt = Market.SH if (clean_sym.startswith(("5", "6", "9")) or clean_sym.startswith("688")) else Market.SZ
        cli = _get_or_create_client()
        df_f = cli.get_finance_info(mkt, clean_sym)
        if df_f is not None and not df_f.empty:
            row = df_f.iloc[0]
            zg = float(row.get("zong_guben") or 0.0)
            lg = float(row.get("liutong_guben") or 0.0)
            tot_w = zg / 10000.0 if zg > 0 else 0.0
            flt_w = lg / 10000.0 if lg > 0 else tot_w
            with _STOCK_CAPITAL_LOCK:
                _STOCK_CAPITAL_CACHE[clean_sym] = (now, tot_w, flt_w)
            return tot_w, flt_w
    except Exception as e:
        logger.debug(f"Failed to fetch TDX finance info for capital shares: {e}")
    return 0.0, 0.0

_STOCK_BOARD_CACHE: dict[str, dict[str, str]] = {}
_BOARD_NAME_MAP: dict[str, str] = {}
_STOCK_BOARD_LOCK = threading.Lock()

def _resolve_stock_board_info(code: str, raw_sym: str = "") -> dict[str, str]:
    """Resolve stock industry sector name and code using TDX MAC get_belong_board."""
    clean = code.strip().upper().replace("SH", "").replace("SZ", "").replace("BJ", "").replace("HY", "").replace(".", "")
    if clean.startswith("88"):
        if clean not in _BOARD_NAME_MAP:
            try:
                from easy_tdx.market_overview import _get_or_create_mac_client
                mac = _get_or_create_mac_client()
                bdf = mac.get_board_list()
                if bdf is not None and not bdf.empty:
                    for _, brow in bdf.iterrows():
                        bcode_str = str(brow.get("code", "")).strip()
                        bname_str = str(brow.get("name", "")).strip()
                        if bcode_str and bname_str:
                            _BOARD_NAME_MAP[bcode_str] = bname_str
            except Exception as e:
                logger.debug(f"Failed to populate board list from MAC client: {e}")
        b_name = _BOARD_NAME_MAP.get(clean) or get_stock_name(clean)
        return {"board_code": clean, "board_name": b_name}
    is_sh = "SH" in (code + raw_sym).upper()
    if clean in ("999999", "399001", "399006", "000300", "899050") or (clean in ("000688", "999688", "000001", "000016", "000852", "000905") and (is_sh or clean == "999688")):
        return {"board_code": clean, "board_name": "宽基指数"}

    cache_key = f"{clean}.SH" if (is_sh and clean.startswith("00")) else clean
    with _STOCK_BOARD_LOCK:
        if cache_key in _STOCK_BOARD_CACHE:
            return _STOCK_BOARD_CACHE[cache_key]
            
    b_code = ""
    b_name = "--"
    try:
        from easy_tdx.market_overview import _get_or_create_mac_client
        mac = _get_or_create_mac_client()
        mkt = 1 if (clean.startswith(("5", "6", "9")) or raw_sym.upper().endswith("SH")) else 0
        df = mac.get_belong_board(mkt, clean)
        if df is not None and not df.empty:
            for _, row in df.iterrows():
                bc = str(row.get("board_code", "")).strip()
                bn = str(row.get("board_name", "")).strip()
                if bc and bn:
                    _BOARD_NAME_MAP[bc] = bn
            hy = df[df["board_type"] == 12]
            if not hy.empty:
                r = hy.iloc[-1]
                b_code = str(r["board_code"])
                b_name = str(r["board_name"])
            else:
                r = df.iloc[-1]
                b_code = str(r["board_code"])
                b_name = str(r["board_name"])
    except Exception:
        pass
        
    res = {"board_code": b_code, "board_name": b_name}
    with _STOCK_BOARD_LOCK:
        _STOCK_BOARD_CACHE[cache_key] = res
    return res



@router.get("/watchlist")
def get_watchlist():
    """Get permanently saved watchlist symbols."""
    from easy_tdx.watchlist_store import load_watchlist, load_watchlist_items
    symbols = load_watchlist()
    items = load_watchlist_items()
    return {
        "status": "success",
        "count": len(symbols),
        "data": symbols,
        "items": items,
    }

@router.post("/watchlist")
def update_watchlist(req: WatchlistUpdateRequest):
    """Permanently persist watchlist symbols."""
    from easy_tdx.watchlist_store import save_watchlist, load_watchlist_items
    symbols = save_watchlist(req.symbols)
    items = load_watchlist_items()
    global _REALTIME_QUOTES_CACHE
    with _REALTIME_QUOTES_LOCK:
        _REALTIME_QUOTES_CACHE = None
    return {
        "status": "success",
        "count": len(symbols),
        "data": symbols,
        "items": items,
    }

@router.post("/watchlist/reset")
def reset_watchlist_endpoint():
    """Reset watchlist to defaults."""
    from easy_tdx.watchlist_store import reset_watchlist
    symbols = reset_watchlist()
    global _REALTIME_QUOTES_CACHE
    with _REALTIME_QUOTES_LOCK:
        _REALTIME_QUOTES_CACHE = None
    return {
        "status": "success",
        "count": len(symbols),
        "data": symbols
    }

@router.get("/realtime")
def get_realtime_quotes(symbols: str | None = Query(None, description="Comma-separated stock symbols for custom watchlist")):
    """Get live pool quotes with stock name and metrics directly from TDX with caching."""
    global _REALTIME_QUOTES_CACHE
    now = time.time()
    
    def _canon_realtime_sym(raw_s: str) -> str:
        u = raw_s.strip().upper()
        if not u:
            return ""
        is_sh = u.startswith("SH") or u.endswith(".SH") or u.endswith("SH")
        d = "".join(ch for ch in u if ch.isdigit())
        if not d:
            return ""
        if d == "999688":
            return "000688.SH"
        if is_sh and d.startswith("00"):
            return f"{d}.SH"
        return d

    clean_syms: list[str] = []
    if symbols:
        raw_list = [_canon_realtime_sym(s) for s in symbols.split(",") if s.strip()]
        seen = set()
        for s in raw_list:
            if s and s not in seen:
                seen.add(s)
                clean_syms.append(s)
    
    # If no symbols provided, check default cache and load persistent watchlist
    if not clean_syms:
        from easy_tdx.watchlist_store import load_watchlist
        clean_syms = [_canon_realtime_sym(s) for s in load_watchlist() if _canon_realtime_sym(s)]
        with _REALTIME_QUOTES_LOCK:
            if _REALTIME_QUOTES_CACHE is not None:
                ts, cached = _REALTIME_QUOTES_CACHE
                if now - ts < REALTIME_TTL:
                    return {"status": "success", "count": len(cached), "data": cached}

    real_quotes = fetch_realtime_pool_quotes(clean_syms)
    quote_map = {}
    for q in real_quotes:
        if q.get("full_symbol"):
            quote_map[q["full_symbol"]] = q
        if q.get("code") and q["code"] not in quote_map:
            quote_map[q["code"]] = q
    data = []
    
    for code in clean_syms:
        name = get_stock_name(code)
        mkt, full_sym = _get_market_suffix(code)
        rq = quote_map.get(full_sym) or quote_map.get(code)
        
        if rq is not None:
            p = rq["price"]
            chg = rq["change_pct"]
            h = rq["high"]
            l = rq["low"]
            v = rq["volume"]
            amt = rq["turnover_wan"]
            total_mv_yi = rq.get("total_mv_yi", 0.0)
            float_mv_yi = rq.get("float_mv_yi", total_mv_yi)
            tot_shares = rq.get("total_shares", 0.0)
            flt_shares = rq.get("float_shares", 0.0)
            to_rate = rq.get("turnover_rate", 0.0)
            vr = rq.get("vol_ratio", 1.0)
            m1 = rq.get("main_net_amount", 0.0)
            m3 = rq.get("main_net_3d", 0.0)
            m5 = rq.get("main_net_5d", 0.0)
            inflow_1d = rq.get("inflow_1d_str", "")
            inflow_3d = rq.get("inflow_3d_str", "")
            inflow_5d = rq.get("inflow_5d_str", "")
            pe_d = rq.get("pe_dynamic")
            pe_t = rq.get("pe_ttm")
            pe_s = rq.get("pe_static")
        else:
            # Direct fallback to real single-security TDX kline
            k_df = fetch_security_kline(code, count=2)
            if k_df is not None and not k_df.empty:
                last_bar = k_df.iloc[-1]
                prev_bar = k_df.iloc[-2] if len(k_df) > 1 else last_bar
                p = round(float(last_bar["close"]), 2)
                h = round(float(last_bar["high"]), 2)
                l = round(float(last_bar["low"]), 2)
                v = int(last_bar["volume"])
                amt = round(float(last_bar.get("amount", 0.0)) / 10000.0, 1)
                prev_close = float(prev_bar["close"])
                chg = round(((p / max(0.01, prev_close)) - 1.0) * 100, 2)
            else:
                p, h, l, v, amt, chg = 0.0, 0.0, 0.0, 0, 0.0, 0.0
            total_mv_yi = 0.0
            float_mv_yi = 0.0
            tot_shares = 0.0
            flt_shares = 0.0
            to_rate = 0.0
            vr = 1.0
            m1, m3, m5 = 0.0, 0.0, 0.0
            inflow_1d, inflow_3d, inflow_5d = "0.0万", "0.0万", "0.0万"
            pe_d, pe_t, pe_s = None, None, None
            
        b_info = _resolve_stock_board_info(code, full_sym)
        from easy_tdx.pattern_recognition import detect_stock_patterns
        patterns = detect_stock_patterns(code)
        status_str = " · ".join(patterns) if patterns else "震荡整理"

        data.append({
            "symbol": code,
            "code": code,
            "name": name,
            "display": f"{code} {name}",
            "full_symbol": full_sym,
            "board_tag": _get_board_tag(code),
            "board_code": b_info["board_code"],
            "board_name": b_info["board_name"],
            "price": p,
            "change_pct": chg,
            "high": h,
            "low": l,
            "volume": v,
            "turnover_wan": amt,
            "turnover_rate": to_rate,
            "total_mv_yi": total_mv_yi,
            "float_mv_yi": float_mv_yi,
            "total_shares": tot_shares,
            "float_shares": flt_shares,
            "pe_dynamic": pe_d,
            "pe_ttm": pe_t,
            "pe_static": pe_s,
            "pe": pe_d or pe_t or pe_s,
            "vol_ratio": vr,
            "main_net_amount": m1,
            "main_net_3d": m3,
            "main_net_5d": m5,
            "inflow_1d_str": inflow_1d,
            "inflow_3d_str": inflow_3d,
            "inflow_5d_str": inflow_5d,
            "status": status_str,
            "patterns": patterns,
        })
        
    if not symbols:
        with _REALTIME_QUOTES_LOCK:
            _REALTIME_QUOTES_CACHE = (now, data)
        
    return {
        "status": "success",
        "count": len(data),
        "data": data
    }

_KLINE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_KLINE_BASE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_KLINE_CACHE_LOCK = threading.Lock()

from easy_tdx.trading_system.engine import calculate_zig_series
from easy_tdx.kline_cache import _STOCK_MAC_CACHE, _STOCK_MAC_LOCK

@router.get("/kline")
def get_kline(
    symbol: str = Query("000001", description="Stock symbol"),
    period: str = Query("DAY", description="K-line period (DAY, 1M, 5M, etc.)"),
    count: int = Query(120, description="Bars count"),
    months: int = Query(6, description="Months range"),
    end_date: str | None = Query(None, description="Cutoff end date for backtest/replay (YYYY-MM-DD or YYYY-MM-DD HH:MM)"),
    adjust: str = Query("QFQ", description="Adjust type: QFQ (前复权, default), HFQ (后复权), NONE (不复权)"),
):
    """Get rich real-time K-line bars directly from TDX feed, moving averages, and technical indicators."""
    raw_sym = symbol.strip()
    clean_sym = (
        raw_sym.upper()
        .replace("SH", "")
        .replace("SZ", "")
        .replace("BJ", "")
        .replace("HY", "")
        .replace("BK", "")
        .replace(".", "")
    )
    if not clean_sym:
        clean_sym = "000001"
        raw_sym = "000001"
        
    n_bars = max(30, min(800, count if count != 120 else (months * 22 if months else 120)))

    # Check in-memory endpoint cache (5s during trade session, 3600s off-hours)
    from easy_tdx.market_overview import is_trading_time
    now = time.time()
    effective_ttl = 5.0 if is_trading_time() else 3600.0
    clean_end_date = end_date.strip().replace("/", "-") if end_date else None
    adj_raw = adjust.default if hasattr(adjust, "default") else adjust
    adj_str = str(adj_raw).strip().upper() if adj_raw else "QFQ"
    mkt, full_sym = _get_market_suffix(raw_sym)
    cache_k = f"{full_sym}_{period.upper()}_{n_bars}_{adj_str}_{clean_end_date}" if clean_end_date else f"{full_sym}_{period.upper()}_{n_bars}_{adj_str}"
    base_k = f"{full_sym}_{period.upper()}_{adj_str}"
    with _KLINE_CACHE_LOCK:
        if cache_k in _KLINE_CACHE:
            ts, cached_res = _KLINE_CACHE[cache_k]
            if now - ts < effective_ttl:
                q_c = cached_res.get("quote", {})
                if not (not clean_sym.startswith("88") and q_c.get("pe_dynamic") is None and q_c.get("pe_ttm") is None):
                    return cached_res
        if not clean_end_date and base_k in _KLINE_BASE_CACHE:
            ts, base_res = _KLINE_BASE_CACHE[base_k]
            if now - ts < effective_ttl:
                q_b = base_res.get("quote", {})
                if not (not clean_sym.startswith("88") and q_b.get("pe_dynamic") is None and q_b.get("pe_ttm") is None):
                    b_data = base_res.get("data", [])
                    if len(b_data) >= n_bars:
                        sliced_data = b_data[-n_bars:]
                        res_slice = dict(base_res)
                        res_slice["data"] = sliced_data
                        res_slice["count"] = len(sliced_data)
                        _KLINE_CACHE[cache_k] = (ts, res_slice)
                        return res_slice
    
    fetch_n = max(800, n_bars)
    if clean_end_date and str(period).upper() in ("1M", "5M", "15M", "30M", "60M", "120M", "1F", "5F", "15F", "30F", "60F", "120F"):
        fetch_n = max(2400, n_bars)
    df = fetch_security_kline(raw_sym, count=fetch_n, period=period, adjust=adj_str)
    if clean_end_date and df is not None and not df.empty and "datetime" in df.columns:
        e_cmp = clean_end_date if len(clean_end_date) > 10 else f"{clean_end_date} 23:59:59"
        if str(df["datetime"].iloc[0]) > e_cmp:
            df = fetch_security_kline(raw_sym, count=4800, period=period, adjust=adj_str)
        if df is not None and not df.empty:
            df = df[df["datetime"].astype(str) <= e_cmp].reset_index(drop=True)
    if clean_sym.startswith("88") and clean_sym not in _BOARD_NAME_MAP:
        _resolve_stock_board_info(clean_sym)
    stock_name = _BOARD_NAME_MAP.get(clean_sym) or get_stock_name(full_sym)
    board = _get_board_tag(full_sym)

    if df is None or df.empty or len(df) == 0:
        return {
            "symbol": clean_sym,
            "name": stock_name or clean_sym,
            "board_tag": board,
            "period": period,
            "count": 0,
            "quote": {},
            "data": []
        }

    c = df["close"].values
    h = df["high"].values
    l = df["low"].values
    v = df["volume"].values

    # Moving averages
    ma5 = MA(c, 5) if len(c) >= 5 else np.full(len(c), np.nan)
    ma10 = MA(c, 10) if len(c) >= 10 else np.full(len(c), np.nan)
    ma20 = MA(c, 20) if len(c) >= 20 else np.full(len(c), np.nan)
    ma30 = MA(c, 30) if len(c) >= 30 else np.full(len(c), np.nan)
    ma60 = MA(c, 60) if len(c) >= 60 else np.full(len(c), np.nan)
    # MA250 均线：日线级别 (DAY) 与周线级别 (WEEK)，在真实数据充足 (>=250根) 时计算
    is_ma250_period = str(period).strip().upper() in ("DAY", "DAILY", "D", "WEEK", "WEEKLY", "W", "W1")
    ma250 = MA(c, 250) if (is_ma250_period and len(c) >= 250) else np.full(len(c), np.nan)

    # Volume & Turnover MAs & ratio (过去5日均量基准不含当日自身)
    v_ma5 = MA(v, 5)
    v_ma10 = MA(v, 10)
    n_len = len(df)
    vol_ratios = np.ones(n_len, dtype=float)
    for i in range(n_len):
        if i == 0:
            vol_ratios[i] = 1.0
        else:
            prev_v = v[max(0, i - 5):i]
            mean_prev_v = float(np.mean(prev_v)) if len(prev_v) > 0 else float(v[i])
            vol_ratios[i] = round(float(v[i]) / max(1.0, mean_prev_v), 2)
    
    amt_vals = df["amount"].values.astype(float) if "amount" in df.columns else (c * v).astype(float)
    amt_ma5 = MA(amt_vals, 5)
    amt_ma10 = MA(amt_vals, 10)

    # Net capital inflow per bar (using normalized price-action spread and trend)
    n_len = len(df)
    net_inflows = np.zeros(n_len, dtype=float)
    for idx in range(n_len):
        c_i = float(c[idx])
        o_i = float(df["open"].iloc[idx])
        h_i = float(h[idx])
        l_i = float(l[idx])
        amt_i = float(amt_vals[idx])
        pre_c_i = float(df["close"].iloc[idx - 1]) if idx > 0 else o_i
        hl_diff = max(0.001, h_i - l_i)
        body_r = (c_i - o_i) / hl_diff
        pos_r = (c_i - l_i) / hl_diff - 0.5
        chg_r = ((c_i / max(0.01, pre_c_i)) - 1.0) * 10.0
        # Realistic net capital inflow ratio in A-share market is bounded in [-0.20, 0.20]
        flow_r = max(-0.20, min(0.20, body_r * 0.08 + pos_r * 0.06 + chg_r * 0.10))
        net_inflows[idx] = round(amt_i * flow_r, 2)

    inflow_ma3 = MA(net_inflows, 3)
    inflow_ma5 = MA(net_inflows, 5)
    inflow_ma10 = MA(net_inflows, 10)
    inflow_sum3 = SUM(net_inflows, 3)
    inflow_sum5 = SUM(net_inflows, 5)
    inflow_sum10 = SUM(net_inflows, 10)

    # Indicators
    dif, dea, macd_hist = MACD(c)
    rsi6 = RSI(c, 6)
    rsi12 = RSI(c, 12)
    k_val, d_val, j_val = KDJ(c, h, l)
    boll_up, boll_mid, boll_low = BOLL(c, 20, 2)
    exp12, exp50 = EXPMA(c, 12, 50)
    
    # TD Sequential (通达信九转与十三转)
    td9_h, td9_l = TD_SEQUENTIAL(c, 9)
    td13_h, td13_l = TD_SEQUENTIAL(c, 13)

    # ZIG Indicator & Strategy Signals (5.0% turning threshold, matching trading_system)
    zig_val = ZIG(c, 5.0)
    zig_days_series = calculate_zig_series(c, 0.05)
    hhv20 = HHV(h, 20)
    n_len = len(df)
    buy_signals = [False] * n_len
    sell_signals = [False] * n_len
    zig_trades = []
    in_pos = False
    buy_price = 0.0
    breakout_level = 0.0
    stop_loss_pct = 5.0
    confirm_pct = 1.0

    for i in range(1, n_len):
        cur_c_flt = float(c[i])
        cur_z_flt = float(zig_val[i]) if i < len(zig_val) else cur_c_flt
        prev_z_flt = float(zig_val[i - 1]) if i - 1 < len(zig_val) else cur_c_flt
        dt_str = str(df["datetime"].iloc[i])

        if in_pos:
            is_stop_loss = (stop_loss_pct > 0) and (cur_c_flt < buy_price * (1.0 - stop_loss_pct / 100.0))
            if cur_z_flt < prev_z_flt or is_stop_loss:
                breakout_level = float(hhv20[i]) if i < len(hhv20) else cur_c_flt
                sell_signals[i] = True
                pnl_pct = round(((cur_c_flt - buy_price) / buy_price) * 100, 2) if buy_price > 0 else 0.0
                zig_trades.append({
                    "action": "SELL",
                    "datetime": dt_str,
                    "price": round(cur_c_flt, 2),
                    "pnl_pct": pnl_pct,
                    "reason": "止损平仓" if is_stop_loss else "见顶卖出"
                })
                in_pos = False
                buy_price = 0.0
        else:
            triggered_buy = False
            b_reason = ""
            if cur_z_flt > prev_z_flt:
                breakout_level = 0.0
                triggered_buy = True
                b_reason = "波谷启动"
            elif breakout_level > 0:
                threshold = breakout_level * (1.0 + confirm_pct / 100.0)
                if cur_c_flt >= threshold:
                    breakout_level = 0.0
                    triggered_buy = True
                    b_reason = "突破回补"

            if triggered_buy:
                buy_signals[i] = True
                in_pos = True
                buy_price = cur_c_flt
                zig_trades.append({
                    "action": "BUY",
                    "datetime": dt_str,
                    "price": round(cur_c_flt, 2),
                    "reason": b_reason
                })

    bars_data = []
    for i in range(len(df)):
        cur_c = safe_float(df["close"].iloc[i], 0.0)
        cur_o = safe_float(df["open"].iloc[i], 0.0)
        cur_h = safe_float(df["high"].iloc[i], 0.0)
        cur_l = safe_float(df["low"].iloc[i], 0.0)
        pre_c = safe_float(df["close"].iloc[i - 1], cur_o) if i > 0 else cur_o
        bar_chg = round(cur_c - pre_c, 2)
        bar_chg_pct = round(((cur_c / max(0.01, pre_c)) - 1.0) * 100, 2)
        bar_amp_pct = round(((cur_h - cur_l) / max(0.01, pre_c)) * 100, 2)

        bars_data.append({
            "datetime": str(df["datetime"].iloc[i]),
            "open": cur_o,
            "high": cur_h,
            "low": cur_l,
            "close": cur_c,
            "pre_close": pre_c,
            "change": bar_chg,
            "change_pct": bar_chg_pct,
            "amplitude_pct": bar_amp_pct,
            "volume": int(df["volume"].iloc[i]),
            "amount": safe_float(amt_vals[i], 0.0),
            "amount_ma5": safe_float(amt_ma5[i]),
            "amount_ma10": safe_float(amt_ma10[i]),
            "net_inflow": safe_float(net_inflows[i]),
            "inflow_sum3": safe_float(inflow_sum3[i]),
            "inflow_sum5": safe_float(inflow_sum5[i]),
            "inflow_sum10": safe_float(inflow_sum10[i]),
            "inflow_ma3": safe_float(inflow_ma3[i]),
            "inflow_ma5": safe_float(inflow_ma5[i]),
            "inflow_ma10": safe_float(inflow_ma10[i]),
            "ma5": safe_float(ma5[i]),
            "ma10": safe_float(ma10[i]),
            "ma20": safe_float(ma20[i]),
            "ma30": safe_float(ma30[i]),
            "ma60": safe_float(ma60[i]),
            "ma250": safe_float(ma250[i]),
            "vol_ma5": safe_float(v_ma5[i]),
            "vol_ma10": safe_float(v_ma10[i]),
            "vol_ratio": safe_float(vol_ratios[i], 1.0),
            "macd_dif": safe_float(dif[i]),
            "macd_dea": safe_float(dea[i]),
            "macd_hist": safe_float(macd_hist[i]),
            "kdj_k": safe_float(k_val[i]),
            "kdj_d": safe_float(d_val[i]),
            "kdj_j": safe_float(j_val[i]),
            "rsi6": safe_float(rsi6[i]),
            "rsi12": safe_float(rsi12[i]),
            "boll_up": safe_float(boll_up[i]),
            "boll_mid": safe_float(boll_mid[i]),
            "boll_low": safe_float(boll_low[i]),
            "expma12": safe_float(exp12[i]),
            "expma50": safe_float(exp50[i]),
            "zig": safe_float(zig_val[i]) if i < len(zig_val) else cur_c,
            "zig_day": int(zig_days_series[i]) if i < len(zig_days_series) else 0,
            "zig_buy": buy_signals[i],
            "zig_sell": sell_signals[i],
            "td9_high": int(td9_h[i]),
            "td9_low": int(td9_l[i]),
            "td13_high": int(td13_h[i]),
            "td13_low": int(td13_l[i]),
        })

    if not bars_data:
        return {
            "symbol": clean_sym,
            "name": stock_name or clean_sym,
            "board_tag": board,
            "period": period,
            "count": 0,
            "quote": {},
            "data": []
        }

    last_bar = bars_data[-1]
    prev_bar = bars_data[-2] if len(bars_data) > 1 else last_bar
    last_price = last_bar["close"]
    prev_price = prev_bar["close"]
    chg = round(last_price - prev_price, 2)
    chg_pct = round(((last_price / max(0.01, prev_price)) - 1.0) * 100, 2)
    amt_yi = round(float(last_bar.get("amount", 0.0)) / 100000000.0, 2)
    
    # Base defaults (初始化为 0，由下方实时快照/财务股本精确计算)
    total_val_yi = 0.0
    float_val_yi = 0.0
    turnover = 0.0
    pe_dynamic = None
    pe_ttm = None
    pe_static = None
    vol_ratio = last_bar.get("vol_ratio", 1.0)
    m1_real = float(last_bar.get("net_inflow", 0.0))
    m3_real = 0.0
    m5_real = 0.0
    m10_real = 0.0

    # Real-time enrichment from TDX MAC quote protocol (cached to eliminate 500ms socket latency on period switches)
    now_q = time.time()
    mac_ttl = 10.0 if is_trading_time() else 3600.0
    mac_cache_key = full_sym
    is_index_sym = (
        clean_sym.startswith(("88", "99", "399", "899"))
        or (mkt == "SH" and clean_sym.startswith("00"))
    )
    cached_mac = None
    with _STOCK_MAC_LOCK:
        if mac_cache_key in _STOCK_MAC_CACHE:
            ts_q, c_val = _STOCK_MAC_CACHE[mac_cache_key]
            if now_q - ts_q < mac_ttl:
                cached_mac = c_val

    # 优先从内存级全市场实时行情缓存匹配，0ms 秒开无网络等待
    if not cached_mac:
        with _REALTIME_QUOTES_LOCK:
            if _REALTIME_QUOTES_CACHE:
                _, q_list = _REALTIME_QUOTES_CACHE
                for q_item in q_list:
                    if q_item.get("full_symbol") == full_sym or (not is_index_sym and (q_item.get("code") == clean_sym or q_item.get("symbol") == clean_sym)):
                        t_cap_yi = float(q_item.get("total_mv_yi") or 0.0)
                        f_cap_yi = float(q_item.get("float_mv_yi") or t_cap_yi)
                        cached_mac = {
                            "total_market_cap_ab": t_cap_yi * 1e8,
                            "total_shares": float(q_item.get("total_shares") or 0.0),
                            "float_shares": float(q_item.get("float_shares") or 0.0),
                            "total_val_yi": t_cap_yi,
                            "float_val_yi": f_cap_yi,
                            "turnover": q_item.get("turnover_rate"),
                            "pe_dynamic": safe_pe(q_item.get("pe_dynamic")) or safe_pe(q_item.get("pe")),
                            "pe_ttm": safe_pe(q_item.get("pe_ttm")),
                            "pe_static": safe_pe(q_item.get("pe_static")),
                            "vol_ratio": q_item.get("vol_ratio", vol_ratio),
                            "main_net_amount": q_item.get("main_net_amount", m1_real),
                            "main_net_3d_amount": q_item.get("main_net_3d", m3_real),
                            "main_net_5d_amount": q_item.get("main_net_5d", m5_real),
                            "main_net_10d_amount": q_item.get("main_net_10d", m10_real),
                        }
                        with _STOCK_MAC_LOCK:
                            _STOCK_MAC_CACHE[mac_cache_key] = (now_q, cached_mac)
                        break

    if cached_mac:
        t_cap = float(cached_mac.get("total_market_cap_ab") or 0.0)
        tot_shares = float(cached_mac.get("total_shares") or 0.0)
        flt_shares = float(cached_mac.get("float_shares") or 0.0)

        # 1. 总市值
        if t_cap > 0:
            total_val_yi = round(t_cap / 1e8, 2)
        elif tot_shares > 0 and last_price > 0:
            total_val_yi = round((tot_shares * 10000.0 * last_price) / 1e8, 2)
        elif cached_mac.get("total_val_yi"):
            total_val_yi = float(cached_mac["total_val_yi"])

        # 2. 流通市值（标准金融定义：无限售流通A股股本 * 现价）
        if flt_shares > 0 and last_price > 0:
            float_val_yi = round((flt_shares * 10000.0 * last_price) / 1e8, 2)
        elif cached_mac.get("float_val_yi"):
            float_val_yi = float(cached_mac["float_val_yi"])
        elif total_val_yi > 0:
            float_val_yi = total_val_yi

        # 3. 换手率（标准定义：成交量 / 流通股本）
        to_val = float(cached_mac.get("turnover") or 0.0)
        if to_val > 0:
            turnover = round(to_val, 2)
        elif flt_shares > 0:
            vol_shares = float(last_bar.get("volume", 0))
            turnover = round((vol_shares / (flt_shares * 10000.0)) * 100.0, 2)

        pe_dynamic = safe_pe(cached_mac.get("pe_dynamic"))
        pe_ttm = safe_pe(cached_mac.get("pe_ttm"))
        pe_static = safe_pe(cached_mac.get("pe_static"))
        vol_ratio = cached_mac.get("vol_ratio", vol_ratio)
        m1_real = cached_mac.get("main_net_amount", 0.0)
        m3_real = cached_mac.get("main_net_3d_amount", 0.0)
        m5_real = cached_mac.get("main_net_5d_amount", 0.0)
        m10_real = cached_mac.get("main_net_10d_amount", 0.0)

        # 核心修复：若快照缓存中缺失 PE 数据，主动向 TDX MAC 协议补齐 PE_DYNAMIC / PE_TTM / PE_STATIC（指数跳过）
        if pe_dynamic is None and pe_ttm is None and not is_index_sym:
            try:
                from easy_tdx.market_overview import _get_or_create_mac_client
                from easy_tdx.codec.bitmap import FieldBit
                mac = _get_or_create_mac_client()
                fields = [FieldBit.PE_DYNAMIC, FieldBit.PE_TTM, FieldBit.PE_STATIC]
                mac_mkt = 1 if mkt == "SH" else (2 if mkt == "BJ" else 0)
                df_pe = mac.get_stock_quotes([(mac_mkt, clean_sym)], fields=fields)
                if df_pe is not None and not df_pe.empty:
                    row_pe = df_pe.iloc[0]
                    p_d = safe_pe(row_pe.get("pe_dynamic"))
                    if p_d is not None:
                        pe_dynamic = p_d
                        cached_mac["pe_dynamic"] = pe_dynamic
                    p_t = safe_pe(row_pe.get("pe_ttm"))
                    if p_t is not None:
                        pe_ttm = p_t
                        cached_mac["pe_ttm"] = pe_ttm
                    p_s = safe_pe(row_pe.get("pe_static"))
                    if p_s is not None:
                        pe_static = p_s
                        cached_mac["pe_static"] = pe_static
            except Exception as e_pe:
                logger.debug(f"Failed to fetch TDX MAC PE for {clean_sym}: {e_pe}")
    else:
        try:
            from easy_tdx.market_overview import _get_or_create_mac_client
            from easy_tdx.codec.bitmap import FieldBit, PresetField
            mac = _get_or_create_mac_client()
            fields = (
                PresetField.BASIC
                + FieldBit.AMOUNT
                + FieldBit.VOL_RATIO
                + FieldBit.TOTAL_MARKET_CAP_AB
                + FieldBit.TOTAL_SHARES
                + FieldBit.FLOAT_SHARES
                + FieldBit.TURNOVER
                + FieldBit.PE_DYNAMIC
                + FieldBit.PE_TTM
                + FieldBit.PE_STATIC
                + FieldBit.CIRCULATING_CAPITAL_Z
                + FieldBit.MAIN_NET_AMOUNT
                + FieldBit.MAIN_NET_3D_AMOUNT
                + FieldBit.MAIN_NET_5D_AMOUNT
                + FieldBit.MAIN_NET_10D_AMOUNT
            )
            mac_mkt = 1 if mkt == "SH" else (2 if mkt == "BJ" else 0)
            df_q = mac.get_stock_quotes([(mac_mkt, clean_sym)], fields=fields)
            if df_q is not None and not df_q.empty:
                row_q = df_q.iloc[0]
                t_cap = float(row_q.get("total_market_cap_ab") or 0.0)
                tot_shares = float(row_q.get("total_shares") or 0.0)
                flt_shares = float(row_q.get("float_shares") or 0.0)
                circ_z = float(row_q.get("circulating_capital_z") or 0.0)
                to_val = float(row_q.get("turnover") or 0.0)

                # 总市值
                if t_cap > 0:
                    total_val_yi = round(t_cap / 1e8, 2)
                elif tot_shares > 0 and last_price > 0:
                    total_val_yi = round((tot_shares * 10000.0 * last_price) / 1e8, 2)

                # 流通市值
                if flt_shares > 0 and last_price > 0:
                    float_val_yi = round((flt_shares * 10000.0 * last_price) / 1e8, 2)
                elif total_val_yi > 0:
                    float_val_yi = total_val_yi

                # 换手率
                if to_val > 0:
                    turnover = round(to_val, 2)
                elif flt_shares > 0:
                    vol_shares = float(last_bar.get("volume", 0))
                    turnover = round((vol_shares / (flt_shares * 10000.0)) * 100.0, 2)

                p_d = safe_pe(row_q.get("pe_dynamic"))
                if p_d is not None:
                    pe_dynamic = p_d
                p_t = safe_pe(row_q.get("pe_ttm"))
                if p_t is not None:
                    pe_ttm = p_t
                p_s = safe_pe(row_q.get("pe_static"))
                if p_s is not None:
                    pe_static = p_s
                vr = float(row_q.get("vol_ratio") or 0.0)
                if vr > 0:
                    vol_ratio = round(vr, 2)

                m1_real = float(row_q.get("main_net_amount") or 0.0)
                m3_real = float(row_q.get("main_net_3d_amount") or 0.0)
                m5_real = float(row_q.get("main_net_5d_amount") or 0.0)
                m10_real = float(row_q.get("main_net_10d_amount") or 0.0)

                with _STOCK_MAC_LOCK:
                    _STOCK_MAC_CACHE[mac_cache_key] = (now_q, {
                        "total_market_cap_ab": t_cap,
                        "total_shares": tot_shares,
                        "float_shares": flt_shares,
                        "total_val_yi": total_val_yi,
                        "float_val_yi": float_val_yi,
                        "turnover": turnover,
                        "circulating_capital_z": circ_z,
                        "pe_dynamic": pe_dynamic,
                        "pe_ttm": pe_ttm,
                        "pe_static": pe_static,
                        "vol_ratio": vol_ratio,
                        "main_net_amount": m1_real,
                        "main_net_3d_amount": m3_real,
                        "main_net_5d_amount": m5_real,
                        "main_net_10d_amount": m10_real,
                    })
        except Exception as e:
            logger.debug(f"Failed to fetch TDX MAC quotes for {clean_sym}: {e}")

    # Fallback to financial report capital shares if market caps still missing (indices skip stock shares)
    if not is_index_sym and (total_val_yi <= 0 or float_val_yi <= 0):
        tot_w, flt_w = _get_stock_capital_shares(clean_sym)
        if tot_w > 0 and last_price > 0 and total_val_yi <= 0:
            total_val_yi = round((tot_w * 10000.0 * last_price) / 1e8, 2)
        if flt_w > 0 and last_price > 0 and float_val_yi <= 0:
            float_val_yi = round((flt_w * 10000.0 * last_price) / 1e8, 2)
        elif total_val_yi > 0 and float_val_yi <= 0:
            float_val_yi = total_val_yi

    if turnover <= 0 and float_val_yi > 0:
        amt_curr = float(last_bar.get("amount", 0.0))
        if amt_curr > 0:
            turnover = round((amt_curr / (float_val_yi * 1e8)) * 100.0, 2)

    # Calibrate net_inflow on daily bars with TDX Level-2 official capital flows
    is_daily_period = str(period).upper() in ("DAY", "DAILY")
    is_minute_period = any(p in str(period).upper() for p in ("1M", "5M", "15M", "30M", "60M", "120M", "MIN", "1F", "5F", "15F", "30F", "60F", "120F")) or str(period) in ("1", "5", "15", "30", "60", "120")

    if not clean_end_date and is_daily_period and bars_data and (m1_real != 0.0 or m3_real != 0.0 or m5_real != 0.0):
        bars_data[-1]["net_inflow"] = round(m1_real, 2)

        # Calibrate 3-day window
        if len(bars_data) >= 3 and m3_real != 0.0:
            diff_3 = m3_real - m1_real
            w3_idx = [-2, -3]
            tot_a_3 = max(1.0, sum(float(bars_data[i].get("amount") or 1.0) for i in w3_idx))
            sum_r_3 = sum(float(bars_data[i].get("net_inflow") or 0.0) for i in w3_idx)
            for i in w3_idx:
                w = float(bars_data[i].get("amount") or 1.0) / tot_a_3
                bars_data[i]["net_inflow"] = round(w * diff_3 + (float(bars_data[i].get("net_inflow") or 0.0) - w * sum_r_3), 2)

        # Calibrate 5-day window
        if len(bars_data) >= 5 and m5_real != 0.0:
            diff_5 = m5_real - (m3_real if m3_real != 0.0 else (m1_real * 3.0))
            w5_idx = [-4, -5]
            tot_a_5 = max(1.0, sum(float(bars_data[i].get("amount") or 1.0) for i in w5_idx))
            sum_r_5 = sum(float(bars_data[i].get("net_inflow") or 0.0) for i in w5_idx)
            for i in w5_idx:
                w = float(bars_data[i].get("amount") or 1.0) / tot_a_5
                bars_data[i]["net_inflow"] = round(w * diff_5 + (float(bars_data[i].get("net_inflow") or 0.0) - w * sum_r_5), 2)

        # Calibrate 10-day window
        if len(bars_data) >= 10 and m10_real != 0.0:
            diff_10 = m10_real - (m5_real if m5_real != 0.0 else (m1_real * 5.0))
            w10_idx = [-(k + 1) for k in range(5, min(10, len(bars_data)))]
            tot_a_10 = max(1.0, sum(float(bars_data[i].get("amount") or 1.0) for i in w10_idx))
            sum_r_10 = sum(float(bars_data[i].get("net_inflow") or 0.0) for i in w10_idx)
            for i in w10_idx:
                w = float(bars_data[i].get("amount") or 1.0) / tot_a_10
                bars_data[i]["net_inflow"] = round(w * diff_10 + (float(bars_data[i].get("net_inflow") or 0.0) - w * sum_r_10), 2)

        # Recompute inflow_ma and inflow_sum after calibration
        calib_flows = [b["net_inflow"] for b in bars_data]
        rec_flows_arr = np.array(calib_flows, dtype=float)
        rec_ma3 = MA(rec_flows_arr, 3)
        rec_ma5 = MA(rec_flows_arr, 5)
        rec_ma10 = MA(rec_flows_arr, 10)
        rec_sum3 = SUM(rec_flows_arr, 3)
        rec_sum5 = SUM(rec_flows_arr, 5)
        rec_sum10 = SUM(rec_flows_arr, 10)
        for b_idx, b in enumerate(bars_data):
            b["inflow_ma3"] = safe_float(rec_ma3[b_idx])
            b["inflow_ma5"] = safe_float(rec_ma5[b_idx])
            b["inflow_ma10"] = safe_float(rec_ma10[b_idx])
            b["inflow_sum3"] = safe_float(rec_sum3[b_idx])
            b["inflow_sum5"] = safe_float(rec_sum5[b_idx])
            b["inflow_sum10"] = safe_float(rec_sum10[b_idx])
        if m3_real != 0.0:
            bars_data[-1]["inflow_sum3"] = round(m3_real, 2)
            bars_data[-1]["inflow_ma3"] = round(m3_real / 3.0, 2)
        if m5_real != 0.0:
            bars_data[-1]["inflow_sum5"] = round(m5_real, 2)
            bars_data[-1]["inflow_ma5"] = round(m5_real / 5.0, 2)
        if m10_real != 0.0:
            bars_data[-1]["inflow_sum10"] = round(m10_real, 2)
            bars_data[-1]["inflow_ma10"] = round(m10_real / 10.0, 2)
        if vol_ratio > 0:
            bars_data[-1]["vol_ratio"] = round(vol_ratio, 2)

    elif is_minute_period and bars_data:
        # Calibrate minute bars per day so that the sum of minute net inflows matches daily net inflow
        from collections import defaultdict
        minute_days = list(dict.fromkeys(b["datetime"].split(" ")[0] for b in bars_data))
        day_target_flows = {}
        try:
            df_day = None
            day_base_k = f"{full_sym}_DAY_{adj_str}"
            with _KLINE_CACHE_LOCK:
                if day_base_k in _KLINE_BASE_CACHE:
                    _, c_res = _KLINE_BASE_CACHE[day_base_k]
                    d_bars = c_res.get("data")
                    if d_bars and len(d_bars) >= len(minute_days):
                        df_day = pd.DataFrame(d_bars)
            if df_day is None:
                df_day = fetch_security_kline(raw_sym, count=max(15, len(minute_days) + 5), period="DAY")
            if df_day is not None and not df_day.empty:
                d_c = df_day["close"].values
                d_h = df_day["high"].values
                d_l = df_day["low"].values
                d_amt = df_day["amount"].values.astype(float) if "amount" in df_day.columns else (d_c * df_day["volume"].values).astype(float)
                d_len = len(df_day)
                d_net_flows = np.zeros(d_len, dtype=float)
                for d_i in range(d_len):
                    c_val = float(d_c[d_i])
                    o_val = float(df_day["open"].iloc[d_i])
                    h_val = float(d_h[d_i])
                    l_val = float(d_l[d_i])
                    amt_val = float(d_amt[d_i])
                    pre_c = float(d_day_close := df_day["close"].iloc[d_i - 1]) if d_i > 0 else o_val
                    hl_d = max(0.001, h_val - l_val)
                    b_r = (c_val - o_val) / hl_d
                    p_r = (c_val - l_val) / hl_d - 0.5
                    cg_r = ((c_val / max(0.01, pre_c)) - 1.0) * 10.0
                    fl_r = max(-0.20, min(0.20, b_r * 0.08 + p_r * 0.06 + cg_r * 0.10))
                    d_net_flows[d_i] = round(amt_val * fl_r, 2)

                # Apply daily Level-2 macro flow calibration on daily bars
                if m1_real != 0.0 or m3_real != 0.0 or m5_real != 0.0:
                    d_net_flows[-1] = round(m1_real, 2)
                    if d_len >= 3 and m3_real != 0.0:
                        diff_3 = m3_real - m1_real
                        a_p1 = float(d_amt[-2]) if d_len >= 2 else 1.0
                        a_p2 = float(d_amt[-3]) if d_len >= 3 else 1.0
                        tot_a_3 = max(1.0, a_p1 + a_p2)
                        d_net_flows[-2] = round(diff_3 * (a_p1 / tot_a_3), 2)
                        d_net_flows[-3] = round(diff_3 * (a_p2 / tot_a_3), 2)
                    if d_len >= 5 and m5_real != 0.0:
                        diff_5 = m5_real - (m3_real if m3_real != 0.0 else (m1_real * 3.0))
                        a_p3 = float(d_amt[-4]) if d_len >= 4 else 1.0
                        a_p4 = float(d_amt[-5]) if d_len >= 5 else 1.0
                        tot_a_5 = max(1.0, a_p3 + a_p4)
                        d_net_flows[-4] = round(diff_5 * (a_p3 / tot_a_5), 2)
                        d_net_flows[-5] = round(diff_5 * (a_p4 / tot_a_5), 2)
                    if d_len >= 10 and m10_real != 0.0:
                        diff_10 = m10_real - (m5_real if m5_real != 0.0 else (m1_real * 5.0))
                        sub_amts = [float(d_amt[-(k+1)]) for k in range(5, min(10, d_len))]
                        tot_a_10 = max(1.0, sum(sub_amts))
                        for k in range(5, min(10, d_len)):
                            d_net_flows[-(k+1)] = round(diff_10 * (float(d_amt[-(k+1)]) / tot_a_10), 2)

                for d_i in range(d_len):
                    d_str = str(df_day["datetime"].iloc[d_i]).split(" ")[0]
                    day_target_flows[d_str] = float(d_net_flows[d_i])
        except Exception as e_day:
            logger.debug(f"Failed to fetch daily bars for minute flow calibration: {e_day}")

        # For the latest day, always ground to m1_real if available
        if minute_days and m1_real != 0.0:
            latest_day = minute_days[-1]
            day_target_flows[latest_day] = float(m1_real)

        # Group minute bars by day and calibrate
        day_to_indices = defaultdict(list)
        for b_i, b in enumerate(bars_data):
            d_key = b["datetime"].split(" ")[0]
            day_to_indices[d_key].append(b_i)

        for d_key, idx_list in day_to_indices.items():
            if d_key not in day_target_flows:
                continue
            target_f = day_target_flows[d_key]
            day_amts = [float(bars_data[i].get("amount") or 0.0) for i in idx_list]
            tot_day_amt = sum(day_amts)
            raw_flows = [float(bars_data[i].get("net_inflow") or 0.0) for i in idx_list]
            sum_raw_flows = sum(raw_flows)

            calib_day_flows = []
            for i_pos, i_bar in enumerate(idx_list):
                amt_j = day_amts[i_pos]
                weight = (amt_j / tot_day_amt) if tot_day_amt > 0 else (1.0 / len(idx_list))
                base_alloc = weight * target_f
                price_action_diff = raw_flows[i_pos] - weight * sum_raw_flows
                f_calib = round(base_alloc + price_action_diff, 2)
                calib_day_flows.append(f_calib)

            # Fix precision rounding discrepancy on the bar with largest trading amount
            rounding_diff = round(target_f - sum(calib_day_flows), 2)
            max_amt_idx = max(range(len(idx_list)), key=lambda k: day_amts[k])
            calib_day_flows[max_amt_idx] = round(calib_day_flows[max_amt_idx] + rounding_diff, 2)

            for i_pos, i_bar in enumerate(idx_list):
                bars_data[i_bar]["net_inflow"] = calib_day_flows[i_pos]

        # Recompute MAs and SUMs for minute bars based on calibrated net_inflow
        calib_flows = [b["net_inflow"] for b in bars_data]
        rec_flows_arr = np.array(calib_flows, dtype=float)
        rec_ma3 = MA(rec_flows_arr, 3)
        rec_ma5 = MA(rec_flows_arr, 5)
        rec_ma10 = MA(rec_flows_arr, 10)
        rec_sum3 = SUM(rec_flows_arr, 3)
        rec_sum5 = SUM(rec_flows_arr, 5)
        rec_sum10 = SUM(rec_flows_arr, 10)
        for b_idx, b in enumerate(bars_data):
            b["inflow_ma3"] = safe_float(rec_ma3[b_idx])
            b["inflow_ma5"] = safe_float(rec_ma5[b_idx])
            b["inflow_ma10"] = safe_float(rec_ma10[b_idx])
            b["inflow_sum3"] = safe_float(rec_sum3[b_idx])
            b["inflow_sum5"] = safe_float(rec_sum5[b_idx])
            b["inflow_sum10"] = safe_float(rec_sum10[b_idx])

    b_info = _resolve_stock_board_info(clean_sym, full_sym)
    board_lbl = board.get("label", "") if isinstance(board, dict) else str(board)
    zs_block = b_info.get("board_name") or board_lbl or ""
    data1 = f"{clean_sym}|{zs_block}"

    from easy_tdx.pattern_recognition import detect_patterns
    patterns = detect_patterns(df, vol_ratio=vol_ratio)
    pattern_status = " · ".join(patterns) if patterns else "震荡整理"

    res = {
        "status": "success",
        "symbol": clean_sym,
        "name": stock_name,
        "display": f"{clean_sym} {stock_name}",
        "full_symbol": full_sym,
        "market": mkt,
        "board_tag": board,
        "board_name": b_info.get("board_name", ""),
        "board_code": b_info.get("board_code", ""),
        "zs_block": zs_block,
        "data1": data1,
        "period": period,
        "adjust": adj_str,
        "patterns": patterns,
        "pattern_status": pattern_status,
        "count": len(bars_data),
        "td_summary": {
            "td9_high": int(td9_h[-1]) if len(td9_h) > 0 else 0,
            "td9_low": int(td9_l[-1]) if len(td9_l) > 0 else 0,
            "td13_high": int(td13_h[-1]) if len(td13_h) > 0 else 0,
            "td13_low": int(td13_l[-1]) if len(td13_l) > 0 else 0,
        },
        "quote": {
            "board_name": b_info.get("board_name", ""),
            "board_code": b_info.get("board_code", ""),
            "price": last_price,
            "change": chg,
            "change_pct": chg_pct,
            "status": pattern_status,
            "patterns": patterns,
            "open": last_bar["open"],
            "high": last_bar["high"],
            "low": last_bar["low"],
            "close": last_bar["close"],
            "volume": last_bar["volume"],
            "amount": last_bar["amount"],
            "turnover_rate": turnover,
            "total_val_yi": total_val_yi,
            "float_val_yi": float_val_yi,
            "pe_dynamic": pe_dynamic,
            "pe_ttm": pe_ttm,
            "pe_static": pe_static,
            "vol_ratio": vol_ratio,
            "main_net_amount": m1_real,
            "main_net_3d": m3_real,
            "main_net_5d": m5_real,
            "main_net_10d": m10_real,
            "net_inflow": last_bar.get("net_inflow", 0.0),
            "ma5": last_bar["ma5"],
            "ma10": last_bar["ma10"],
            "ma20": last_bar["ma20"],
            "ma30": last_bar["ma30"],
            "ma60": last_bar["ma60"],
            "ma250": last_bar.get("ma250"),
            "datetime": last_bar["datetime"]
        },
        "zig_summary": {
            "in_position": in_pos,
            "buy_price": round(buy_price, 2) if in_pos else None,
            "trades_count": len(zig_trades),
            "trades": zig_trades
        },
        "data": bars_data
    }

    with _KLINE_CACHE_LOCK:
        if not clean_end_date:
            _KLINE_BASE_CACHE[base_k] = (now, res)
            _KLINE_CACHE[f"{full_sym}_{period.upper()}_{len(bars_data)}_{adj_str}"] = (now, res)
        if len(bars_data) != n_bars:
            sliced_data = bars_data[-n_bars:]
            res_slice = dict(res)
            res_slice["data"] = sliced_data
            res_slice["count"] = len(sliced_data)
            _KLINE_CACHE[cache_k] = (now, res_slice)
            return res_slice
        _KLINE_CACHE[cache_k] = (now, res)

    return res

@router.get("/ladder")
def get_ladder():
    """Get real-time limit up ladder and short-term leader promotion matrix."""
    from easy_tdx.market_ladder import get_market_ladder_and_matrix
    result = get_market_ladder_and_matrix()
    ladder = result.get("ladder", [])
    return {
        "status": "success",
        "stats": result.get("stats", {}),
        "count": sum(len(tier.get("stocks", [])) for tier in ladder),
        "data": ladder
    }

@router.get("/anomalies")
def get_anomalies():
    """Get real-time market anomalies: Auction gap-ups, Intraday rapid surges, and Deviation redline monitors."""
    from easy_tdx.market_anomalies import fetch_realtime_anomalies
    anomalies = fetch_realtime_anomalies()
    return {
        "status": "success",
        "data": anomalies
    }

@router.get("/dashboard")
def get_dashboard_summary():
    """Get real-time market dashboard metrics, sentiment, breadth, and leading industries."""
    from easy_tdx.market_overview import fetch_realtime_market_summary
    data = fetch_realtime_market_summary()
    return {
        "status": "success",
        "data": data
    }

@router.get("/board_stocks")
def get_board_stocks(
    board_code: str = Query(..., description="Board/Sector code, e.g. 881106"),
    count: int = Query(30, ge=1, le=100, description="Max constituent stocks to return")
):
    """Get real-time constituent stocks for an industry/concept board."""
    from easy_tdx.market_overview import fetch_board_members
    stocks = fetch_board_members(board_code, count=count)
    return {
        "status": "success",
        "board_code": board_code,
        "count": len(stocks),
        "data": stocks
    }

@router.get("/stock_profile")
def get_stock_profile(
    symbol: str = Query(..., description="Stock symbol, e.g. 688683"),
    force_refresh: bool = Query(False, description="Bypass cache and force refresh profile data"),
):
    """Get full stock profile including shareholder counts, company information, belonging sectors, and quarterly revenue/profit YoY/QoQ."""
    from easy_tdx.stock_profile import get_stock_full_profile
    data = get_stock_full_profile(symbol, use_cache=not force_refresh)
    return {
        "status": "success",
        "symbol": symbol,
        "data": data
    }


# ==================== K-Line Drawings Storage API ====================
_DRAWINGS_FILE = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "data", "kline_drawings.json")

def _load_all_drawings() -> dict:
    if os.path.exists(_DRAWINGS_FILE):
        try:
            with open(_DRAWINGS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def _save_all_drawings(data: dict):
    os.makedirs(os.path.dirname(_DRAWINGS_FILE), exist_ok=True)
    try:
        with open(_DRAWINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

@router.get("/drawings")
def get_drawings(
    symbol: str = Query(..., description="Stock symbol, e.g. 600887"),
    period: str = Query("DAY", description="K-line period, e.g. DAY, 30M")
):
    """Retrieve saved drawings for a specific stock and period."""
    clean_sym = symbol.strip().upper()
    clean_p = period.strip().upper()
    key = f"{clean_sym}_{clean_p}"
    all_drawings = _load_all_drawings()
    return {
        "status": "success",
        "symbol": clean_sym,
        "period": clean_p,
        "drawings": all_drawings.get(key, [])
    }

class DrawingsPayload(BaseModel):
    symbol: str
    period: str
    drawings: list[dict[str, Any]]

@router.post("/drawings")
def save_drawings(payload: DrawingsPayload):
    """Save drawings for a specific stock and period."""
    clean_sym = payload.symbol.strip().upper()
    clean_p = payload.period.strip().upper()
    key = f"{clean_sym}_{clean_p}"
    all_drawings = _load_all_drawings()
    all_drawings[key] = payload.drawings
    _save_all_drawings(all_drawings)
    return {
        "status": "success",
        "symbol": clean_sym,
        "period": clean_p,
        "count": len(payload.drawings)
    }




