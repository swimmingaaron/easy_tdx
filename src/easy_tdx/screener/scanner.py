"""Full Market Strategy Screener Scanner for easy_tdx with Real TDX Historical & Live Data.

Supports:
- Multi-tier universes: core (35), hs300 (300), zz500 (500), zz1000 (1000), all (5200+)
- Daily disk caching for fast re-entry
- Progress callbacks for background async task tracking
- Graceful cancellation via stop_event
"""
from __future__ import annotations
import logging
import os
import json
import time
from datetime import date
from pathlib import Path
from typing import Any, Callable
import pandas as pd
import threading

from easy_tdx.strategies.registry import get_strategy
from easy_tdx.stock_lookup import get_stock_name, COMMON_STOCKS
from easy_tdx.market_data import fetch_security_kline
from easy_tdx.screener.universe import get_universe_symbols, CORE_UNIVERSE
from easy_tdx.MyTT import REF, BARSLASTCOUNT, TD_SEQUENTIAL, MA

logger = logging.getLogger(__name__)

DEFAULT_SCAN_UNIVERSE = CORE_UNIVERSE

INTRADAY_CACHE_TTL_SEC: float = 120.0  # 2 minutes during trading hours (09:15-11:30, 13:00-15:05)
POST_MARKET_CACHE_TTL_SEC: float = 43200.0  # 12 hours post-market / weekends

def _get_cache_dir() -> Path:
    """获取选股策略缓存目录（始终定位到当前工作目录/项目根目录下的 data/screener_cache）。"""
    cwd_cache = Path.cwd() / "data" / "screener_cache"
    if cwd_cache.parent.exists():
        cwd_cache.mkdir(parents=True, exist_ok=True)
        return cwd_cache
    repo_root = Path(__file__).resolve().parents[3]
    base = repo_root / "data" / "screener_cache"
    base.mkdir(parents=True, exist_ok=True)
    return base

def _get_cache_file(strategy_name: str, universe: str, period: str = "DAY") -> Path:
    today_str = date.today().strftime("%Y%m%d")
    p_clean = str(period).strip().upper()
    return _get_cache_dir() / f"{strategy_name}_{universe}_{p_clean}_{today_str}.json"

def _load_cache(strategy_name: str, universe: str, period: str = "DAY", expected_total: int = 0, force_refresh: bool = False, lookback_bars: int = 0) -> list[dict[str, Any]] | None:
    if force_refresh:
        return None
    today_str = date.today().strftime("%Y%m%d")
    p_clean = str(period).strip().upper()
    cache_f = _get_cache_file(strategy_name, universe, period=period)

    # 1. 若今日默认缓存不存在，尝试在 data/screener_cache 以及 output 目录下寻找对应候选
    if not cache_f.exists():
        cands = sorted(_get_cache_dir().glob(f"{strategy_name}_{universe}_{p_clean}_*.json"), key=lambda p: p.name, reverse=True)
        if not cands and p_clean == "DAY":
            cands = sorted(_get_cache_dir().glob(f"{strategy_name}_{universe}_*.json"), key=lambda p: p.name, reverse=True)
        
        # 兼容读取 run_scanner.py / run_screener.py 导出到 output/ 下的缓存
        if not cands:
            repo_root = Path(__file__).resolve().parents[3]
            for out_cand in [repo_root / "output", Path.cwd() / "output"]:
                if out_cand.exists():
                    cands = sorted(out_cand.glob(f"scanner_{strategy_name}_{universe}_{p_clean}_*.json"), key=lambda p: p.name, reverse=True)
                    if not cands:
                        cands = sorted(out_cand.glob(f"screener_{strategy_name}_{universe}_{p_clean}_*.json"), key=lambda p: p.name, reverse=True)
                    if not cands and p_clean == "DAY":
                        cands = sorted(out_cand.glob(f"scanner_{strategy_name}_{universe}_*.json"), key=lambda p: p.name, reverse=True)
                        if not cands:
                            cands = sorted(out_cand.glob(f"screener_{strategy_name}_{universe}_*.json"), key=lambda p: p.name, reverse=True)
                    if cands:
                        break
        
        if cands:
            cache_f = cands[0]
            logger.info(f"Fallback to scanner/screener cache: {cache_f.name}")

    if cache_f.exists():
        try:
            mtime = os.path.getmtime(cache_f)
            age = time.time() - mtime
            
            with open(cache_f, "r", encoding="utf-8") as f:
                data = json.load(f)

            # 结构解析兼容：支持标准字典包装结构与纯数组结构
            matches = None
            cached_total = 0
            cached_date = ""

            if isinstance(data, dict):
                matches = data.get("matches") if "matches" in data else data.get("data")
                cached_total = data.get("total_count", 0)
                cached_date = str(data.get("date") or "")
            elif isinstance(data, list):
                matches = data
                cached_total = len(data)

            if matches is not None:
                if lookback_bars > 0:
                    matches = [m for m in matches if int(m.get("days_ago") or 0) <= lookback_bars]

                # 检查是否为当日生成的缓存 (同日扫描结果具有高度复用价值)
                is_same_day = (cached_date == today_str) or (today_str in cache_f.name)
                
                # 在非强制刷新模式下，当日生成的缓存可直接复用，免去盘中 5200+ 只标的耗时重复计算
                if is_same_day:
                    logger.info(f"Directly reusing today's screener cache from {cache_f.name} (age={age:.1f}s, matches={len(matches)})")
                    return matches
                
                # 盘后/周末非同日缓存，允许 12 小时内有效
                from easy_tdx.market_overview import is_trading_time
                max_age = POST_MARKET_CACHE_TTL_SEC if not is_trading_time() else INTRADAY_CACHE_TTL_SEC
                if age < max_age:
                    logger.info(f"Loaded {len(matches)} cached screener results from {cache_f.name} (age={age:.1f}s)")
                    return matches
        except Exception as e:
            logger.warning(f"Failed to read cache {cache_f}: {e}")
    return None

def _save_cache(strategy_name: str, universe: str, total_count: int, matches: list[dict[str, Any]], period: str = "DAY") -> None:
    try:
        p_clean = str(period).strip().upper()
        today_str = date.today().strftime("%Y%m%d")
        cache_f = _get_cache_file(strategy_name, universe, period=period)
        payload = {
            "strategy": strategy_name,
            "universe": universe,
            "period": p_clean,
            "total_count": total_count,
            "date": today_str,
            "timestamp": time.time(),
            "matches_count": len(matches),
            "matches": matches
        }
        with open(cache_f, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        logger.info(f"Saved {len(matches)} matches to screener cache {cache_f.name} (scanned={total_count})")

        # 同步写入 output/ 目录供 run_scanner.py 及外部工具直接双向复用
        repo_root = Path(__file__).resolve().parents[3]
        output_dir = repo_root / "output"
        output_dir.mkdir(parents=True, exist_ok=True)
        out_json = output_dir / f"scanner_{strategy_name}_{universe}_{p_clean}_{today_str}.json"
        with open(out_json, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        # 同步导出对应 CSV 报表
        if matches:
            try:
                import pandas as pd
                out_csv = output_dir / f"scanner_{strategy_name}_{universe}_{p_clean}_{today_str}.csv"
                clean_rows = []
                for r in matches:
                    days = r.get("days_ago") or 0
                    latest_chg = r.get("latest_change_pct") if r.get("latest_change_pct") is not None else float(r.get("change_pct") or 0.0)
                    since_chg = float(r.get("since_signal_pct") or 0.0)
                    latest_pat = r.get("latest_pattern_status") or r.get("pattern_status") or "--"
                    trig_pat = r.get("trigger_pattern_status") or r.get("pattern_status") or r.get("status_label") or "--"
                    trig_dt = str(r.get("signal_date") or r.get("trigger_date") or "--")[:10]
                    pat_desc = r.get("pattern_full_desc") or (
                        f"当日:{latest_chg:+.2f}% | 自触发:{since_chg:+.2f}% | {latest_pat}" 
                        if days == 0 
                        else f"当日:{latest_chg:+.2f}% | 自触发:{since_chg:+.2f}% | {latest_pat} | 触发:{trig_dt}({days}天前,形态:{trig_pat})"
                    )
                    clean_rows.append({
                        "代码": r.get("code") or r.get("symbol"),
                        "名称": r.get("name"),
                        "触发价": r.get("price"),
                        "触发日涨跌%": r.get("change_pct"),
                        "当日涨跌%": latest_chg,
                        "自触发涨幅%": since_chg,
                        "触发信号形态": r.get("status_label") or r.get("pattern_status"),
                        "触发日期": r.get("signal_date") or r.get("trigger_date"),
                        "距今交易日": days,
                        "形态特征全景": pat_desc,
                        "策略": r.get("strategy") or strategy_name,
                        "周期": r.get("period") or p_clean,
                    })
                df_out = pd.DataFrame(clean_rows)
                df_out.to_csv(out_csv, index=False, encoding="utf-8-sig")
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"Failed to save screener cache: {e}")

def enrich_stocks_with_inflows(stocks: list[dict[str, Any]]) -> None:
    """Enrich screener matches in-place with real-time 1d/3d/5d net capital inflows from TDX MAC."""
    if not stocks:
        return
    try:
        from easy_tdx.market_data import _get_market, _fmt_pool_money
        from easy_tdx.market_overview import _get_or_create_mac_client
        from easy_tdx.codec.bitmap import FieldBit, PresetField
        
        mac = _get_or_create_mac_client()
        fields = (
            PresetField.BASIC
            + FieldBit.AMOUNT
            + FieldBit.TOTAL_MARKET_CAP_AB
            + FieldBit.MAIN_NET_AMOUNT
            + FieldBit.MAIN_NET_3D_AMOUNT
            + FieldBit.MAIN_NET_5D_AMOUNT
        )
        
        symbols = [s.get("code") or s.get("symbol") for s in stocks if s.get("code") or s.get("symbol")]
        batch_size = 80
        inflow_map: dict[str, tuple[float, float, float, float]] = {}
        for i in range(0, len(symbols), batch_size):
            batch = symbols[i:i+batch_size]
            pairs = [(int(_get_market(code).value), code) for code in batch]
            df = mac.get_stock_quotes(pairs, fields=fields)
            if df is not None and not df.empty:
                for _, row in df.iterrows():
                    c = str(row.get("code", ""))
                    m1 = float(row.get("main_net_amount") or 0.0)
                    m3 = float(row.get("main_net_3d_amount") or 0.0)
                    m5 = float(row.get("main_net_5d_amount") or 0.0)
                    t_cap = float(row.get("total_market_cap_ab") or 0.0)
                    mv_yi = round(t_cap / 100000000.0, 2) if t_cap > 0 else 0.0
                    if mv_yi == 0.0 and row.get("total_shares") and row.get("close"):
                        sh = float(row.get("total_shares") or 0.0)
                        cl = float(row.get("close") or 0.0)
                        if sh > 0 and cl > 0:
                            mv_yi = round(sh * cl / 10000.0, 2)
                    inflow_map[c] = (m1, m3, m5, mv_yi)
                    
        for s in stocks:
            c = s.get("code") or s.get("symbol", "")
            if not s.get("board_name") or not s.get("board_code"):
                try:
                    from easy_tdx.web.routers.quotes import _resolve_stock_board_info
                    b_info = _resolve_stock_board_info(c)
                    b_code = b_info.get("board_code", "")
                    b_name = b_info.get("board_name", "")
                    if b_code:
                        s["board_code"] = b_code
                    if b_name and b_name != "--":
                        s["board_name"] = b_name
                        s["industry"] = b_name
                except Exception:
                    pass
            s.setdefault("board_code", "")
            s.setdefault("board_name", "--")
            s.setdefault("industry", s.get("board_name", "--"))

            if not s.get("patterns"):
                try:
                    from easy_tdx.pattern_recognition import detect_stock_patterns
                    pats = detect_stock_patterns(c)
                    s["patterns"] = pats
                    s["pattern_status"] = " · ".join(pats) if pats else "震荡整理"
                    s["status"] = s["pattern_status"]
                except Exception:
                    s["patterns"] = ["震荡整理"]
                    s["pattern_status"] = "震荡整理"
                    s["status"] = "震荡整理"

            pat_str = s.get("pattern_status") or (s.get("patterns") and " · ".join(s["patterns"])) or "震荡整理"
            s.setdefault("pattern_feature", pat_str)
            s.setdefault("pattern", pat_str)

            if c in inflow_map:
                m1, m3, m5, mv_yi = inflow_map[c]
                s["main_net_amount"] = m1
                s["main_net_3d"] = m3
                s["main_net_5d"] = m5
                s["total_mv"] = mv_yi
                s["total_mv_yi"] = mv_yi
                s["market_cap_yi"] = mv_yi
                s["market_cap_str"] = f"{mv_yi:.2f}亿" if mv_yi > 0 else "--"
                f1 = _fmt_pool_money(m1)
                f3 = _fmt_pool_money(m3)
                f5 = _fmt_pool_money(m5)
                s["inflow_1d_str"] = f1
                s["inflow_3d_str"] = f3
                s["inflow_5d_str"] = f5
                s["flow_1d_str"] = f1
                s["flow_3d_str"] = f3
                s["flow_5d_str"] = f5
            else:
                s.setdefault("main_net_amount", 0.0)
                s.setdefault("main_net_3d", 0.0)
                s.setdefault("main_net_5d", 0.0)
                s.setdefault("total_mv", 0.0)
                s.setdefault("total_mv_yi", 0.0)
                s.setdefault("market_cap_yi", 0.0)
                s.setdefault("market_cap_str", "--")
                s.setdefault("inflow_1d_str", "0.0万")
                s.setdefault("inflow_3d_str", "0.0万")
                s.setdefault("inflow_5d_str", "0.0万")
                s.setdefault("flow_1d_str", "0.0万")
                s.setdefault("flow_3d_str", "0.0万")
                s.setdefault("flow_5d_str", "0.0万")
    except Exception as e:
        logger.debug(f"Failed to enrich screener stocks with inflows: {e}")
        for s in stocks:
            c = s.get("code") or s.get("symbol", "")
            if not s.get("board_name") or not s.get("board_code"):
                try:
                    from easy_tdx.web.routers.quotes import _resolve_stock_board_info
                    b_info = _resolve_stock_board_info(c)
                    b_code = b_info.get("board_code", "")
                    b_name = b_info.get("board_name", "")
                    if b_code:
                        s["board_code"] = b_code
                    if b_name and b_name != "--":
                        s["board_name"] = b_name
                        s["industry"] = b_name
                except Exception:
                    pass
            s.setdefault("board_code", "")
            s.setdefault("board_name", "--")
            s.setdefault("industry", s.get("board_name", "--"))

            if not s.get("patterns"):
                s["patterns"] = ["震荡整理"]
                s["pattern_status"] = "震荡整理"
                s["status"] = "震荡整理"
            pat_str = s.get("pattern_status") or "震荡整理"
            s.setdefault("pattern_feature", pat_str)
            s.setdefault("pattern", pat_str)
            s.setdefault("main_net_amount", 0.0)
            s.setdefault("main_net_3d", 0.0)
            s.setdefault("main_net_5d", 0.0)
            s.setdefault("total_mv", 0.0)
            s.setdefault("total_mv_yi", 0.0)
            s.setdefault("market_cap_yi", 0.0)
            s.setdefault("market_cap_str", "--")
            s.setdefault("inflow_1d_str", "0.0万")
            s.setdefault("inflow_3d_str", "0.0万")
            s.setdefault("inflow_5d_str", "0.0万")
            s.setdefault("flow_1d_str", "0.0万")
            s.setdefault("flow_3d_str", "0.0万")
            s.setdefault("flow_5d_str", "0.0万")

    # 进一步自动补齐量化共振交易系统多因子数据 (买入分, 卖出分, 连续净流入, 换手, 估值分位, 股东集中度, 营业/净利润同比等)
    try:
        from easy_tdx.trading_system.engine import evaluate_universe
        sym_codes = [s.get("code") or s.get("symbol") for s in stocks if s.get("code") or s.get("symbol")]
        if sym_codes:
            ts_res = evaluate_universe(symbols=sym_codes, universe_type="custom", period="day")
            if ts_res:
                ts_map = {r["stock_code"]: r for r in ts_res if "stock_code" in r}
                for s in stocks:
                    c = s.get("code") or s.get("symbol")
                    tr = ts_map.get(c)
                    if tr:
                        s["buy_score"] = tr.get("buy_score", 0)
                        s["sell_score"] = tr.get("sell_score", 0)
                        s["consec_days"] = tr.get("consec_days", 0)
                        s["consec_amount"] = tr.get("consec_amount", 0.0)
                        s["t_rate"] = tr.get("t_rate", 0.0)
                        s["v_rate"] = tr.get("v_rate", 0.0)
                        s["days"] = tr.get("days", 0)
                        s["zig"] = tr.get("zig", 0)
                        s["ystz"] = tr.get("ystz", 0.0)
                        s["sjltz"] = tr.get("sjltz", 0.0)
                        s["pe_percentile"] = tr.get("pe_percentile", 0.0)
                        s["holder_ratio"] = tr.get("holder_ratio", 0.0)
                        s["holder_focus"] = tr.get("holder_focus", "--")
                        s["holders_num"] = tr.get("holders_num", 0)
                        s["holders_str"] = tr.get("holders_str", "--")
                        s["holders_changes"] = tr.get("holders_changes", [])
                        s["pattern_score"] = tr.get("pattern_score", 0)
                        if tr.get("amount") and not s.get("amount"):
                            s["amount"] = tr["amount"]
                        if tr.get("mkt_capt") and not s.get("mkt_capt"):
                            s["mkt_capt"] = tr["mkt_capt"]
                        if tr.get("industry") and tr["industry"] != "--" and (not s.get("industry") or s.get("industry") == "--"):
                            s["industry"] = tr["industry"]
                            s["board_name"] = tr["industry"]
                        if tr.get("board_code") and not s.get("board_code"):
                            s["board_code"] = tr["board_code"]
    except Exception as e:
        logger.debug(f"Failed to enrich screener stocks with trading system data: {e}")

    for s in stocks:
        for k, def_val in [
            ("buy_score", 0), ("sell_score", 0), ("consec_days", 0),
            ("consec_amount", 0.0), ("t_rate", 0.0), ("v_rate", 0.0),
            ("days", 0), ("zig", 0), ("ystz", 0.0), ("sjltz", 0.0),
            ("pe_percentile", 0.0), ("holder_ratio", 0.0), ("holders_num", 0),
            ("pattern_score", 0)
        ]:
            if s.get(k) is None:
                s[k] = def_val
        if not s.get("holder_focus"):
            s["holder_focus"] = "--"
        if not s.get("holders_str"):
            s["holders_str"] = "--"
        if s.get("holders_changes") is None:
            s["holders_changes"] = []

from concurrent.futures import ThreadPoolExecutor, as_completed

_DAILY_KLINE_CACHE: dict[str, tuple[str, float, pd.DataFrame]] = {}
_DAILY_KLINE_LOCK = threading.Lock()


def clear_screener_cache() -> None:
    """Clear in-memory daily kline cache for all strategies."""
    with _DAILY_KLINE_LOCK:
        _DAILY_KLINE_CACHE.clear()
        logger.info("Cleared screener in-memory daily kline cache.")


def _fetch_kline_internal(sym: str, period: str = "DAY", force_refresh: bool = False) -> pd.DataFrame | None:
    today_str = date.today().strftime("%Y%m%d")
    now_ts = time.time()
    p_clean = str(period).strip().upper()
    cache_key = f"{sym}_{p_clean}"
    
    if not force_refresh:
        with _DAILY_KLINE_LOCK:
            if cache_key in _DAILY_KLINE_CACHE:
                d_str, cached_ts, cached_df = _DAILY_KLINE_CACHE[cache_key]
                if d_str == today_str:
                    from easy_tdx.market_overview import is_trading_time
                    max_age = INTRADAY_CACHE_TTL_SEC if is_trading_time() else POST_MARKET_CACHE_TTL_SEC
                    if (now_ts - cached_ts) < max_age:
                        return cached_df

    from easy_tdx.market_data import fetch_security_kline
    fetch_cnt = 140 if p_clean in ("DAY", "WEEK", "MONTH", "SEASON", "YEAR") else (160 if p_clean == "60M" else 240)
    df = fetch_security_kline(sym, count=fetch_cnt, period=p_clean)
    if df is not None and len(df) >= 15:
        with _DAILY_KLINE_LOCK:
            _DAILY_KLINE_CACHE[cache_key] = (today_str, now_ts, df)
        return df
    return None


def _get_or_fetch_daily_kline(sym: str, force_refresh: bool = False) -> pd.DataFrame | None:
    """Backwards compatibility wrapper for daily kline."""
    return _fetch_kline_internal(sym, period="DAY", force_refresh=force_refresh)


def _get_or_fetch_kline(sym: str, period: str = "DAY", force_refresh: bool = False) -> pd.DataFrame | None:
    p_clean = str(period).strip().upper()
    if p_clean == "DAY":
        return _get_or_fetch_daily_kline(sym, force_refresh=force_refresh)
    return _fetch_kline_internal(sym, period=p_clean, force_refresh=force_refresh)


# ── 缠论 4 级联选股周期预设 ───────────────────────────────────────────
# 1. 30F 5F 1F: 筛选条件 大周期30F线出现大买 (默认)
# 2. 日 30F 5F: 筛选条件 大周期日线出现大买
# 3. 周 日 30F: 筛选条件 大周期周线出现大买且保持上升趋势，同时30M出现1买
# 4. 月 周 日: 筛选条件 大周期月线出现大买且保持上升趋势，同时日线出现1买
CHANLUN_PERIOD_PRESETS: dict[str, dict[str, Any]] = {
    "MONTH_WEEK_DAY_2BUY": {
        "key": "MONTH_WEEK_DAY_2BUY",
        "periods": ["MONTH", "WEEK", "DAY"],
        "high_p": "MONTH",
        "high_period": "MONTH",
        "high_name": "月线",
        "kline_period": "MONTH",
        "label": "月 周 日 (2买)",
        "desc": "月周日共振 (月周大买多头趋势共振 + 日线 2买 · 默认推荐)",
    },
    "MONTH_WEEK_DAY_3BUY": {
        "key": "MONTH_WEEK_DAY_3BUY",
        "periods": ["MONTH", "WEEK", "DAY"],
        "high_p": "MONTH",
        "high_period": "MONTH",
        "high_name": "月线",
        "kline_period": "MONTH",
        "label": "月 周 日 (3买)",
        "desc": "月周日共振 (月周大买多头趋势共振 + 日线 3买)",
    },
    "SEASON_MONTH_WEEK_2BUY": {
        "key": "SEASON_MONTH_WEEK_2BUY",
        "periods": ["SEASON", "MONTH", "WEEK"],
        "high_p": "SEASON",
        "high_period": "SEASON",
        "high_name": "季线",
        "kline_period": "SEASON",
        "label": "季 月 周 (2买)",
        "desc": "季月周共振 (季月大买多头趋势共振 + 周线 2买)",
    },
    "SEASON_MONTH_WEEK_3BUY": {
        "key": "SEASON_MONTH_WEEK_3BUY",
        "periods": ["SEASON", "MONTH", "WEEK"],
        "high_p": "SEASON",
        "high_period": "SEASON",
        "high_name": "季线",
        "kline_period": "SEASON",
        "label": "季 月 周 (3买)",
        "desc": "季月周共振 (季月大买多头趋势共振 + 周线 3买)",
    },
    "WEEK_DAY_30F_2BUY": {
        "key": "WEEK_DAY_30F_2BUY",
        "periods": ["WEEK", "DAY", "30F"],
        "high_p": "WEEK",
        "high_period": "WEEK",
        "high_name": "周线",
        "kline_period": "WEEK",
        "label": "周 日 30F (2买)",
        "desc": "周日30F共振 (周日大买多头趋势共振 + 30F 2买)",
    },
    "WEEK_DAY_30F_3BUY": {
        "key": "WEEK_DAY_30F_3BUY",
        "periods": ["WEEK", "DAY", "30F"],
        "high_p": "WEEK",
        "high_period": "WEEK",
        "high_name": "周线",
        "kline_period": "WEEK",
        "label": "周 日 30F (3买)",
        "desc": "周日30F共振 (周日大买多头趋势共振 + 30F 3买)",
    },
    "DAY_30F_5F_2BUY": {
        "key": "DAY_30F_5F_2BUY",
        "periods": ["DAY", "30F", "5F"],
        "high_p": "DAY",
        "high_period": "DAY",
        "high_name": "日线",
        "kline_period": "5M",
        "label": "日 30F 5F (5F 2买)",
        "desc": "日30F5F共振 (日30F多头趋势共振 + 5F 2买)",
    },
    "DAY_30F_5F_3BUY": {
        "key": "DAY_30F_5F_3BUY",
        "periods": ["DAY", "30F", "5F"],
        "high_p": "DAY",
        "high_period": "DAY",
        "high_name": "日线",
        "kline_period": "5M",
        "label": "日 30F 5F (5F 3买)",
        "desc": "日30F5F共振 (日30F多头趋势共振 + 5F 3买)",
    },
    "SEASON_MONTH_WEEK": {
        "key": "SEASON_MONTH_WEEK",
        "periods": ["SEASON", "MONTH", "WEEK"],
        "high_p": "SEASON",
        "high_period": "SEASON",
        "high_name": "季线",
        "kline_period": "SEASON",
        "label": "季 月 周",
        "desc": "季月周 (季月大买多头趋势共振 + 周线 2买/3买)",
    },
    "30F_5F_1F": {
        "key": "30F_5F_1F",
        "periods": ["30F", "5F", "1F"],
        "high_p": "30F",
        "high_period": "30F",
        "high_name": "30F",
        "kline_period": "30M",
        "label": "30F 5F 1F",
        "desc": "30F 5F 1F (30F转折大买 + 1F买点共振)",
    },
    "DAY_30F_5F": {
        "key": "DAY_30F_5F",
        "periods": ["DAY", "30F", "5F"],
        "high_p": "DAY",
        "high_period": "DAY",
        "high_name": "日线",
        "kline_period": "DAY",
        "label": "日 30F 5F",
        "desc": "日30M5F (日线转折大买 + 5M 2买 · 默认)",
    },
    "WEEK_DAY_30F": {
        "key": "WEEK_DAY_30F",
        "periods": ["WEEK", "DAY", "30F"],
        "high_p": "WEEK",
        "high_period": "WEEK",
        "high_name": "周线",
        "kline_period": "WEEK",
        "label": "周 日 30F",
        "desc": "周日30M (周线转折大买且上升趋势 + 30M 1买)",
    },
    "MONTH_WEEK_DAY": {
        "key": "MONTH_WEEK_DAY",
        "periods": ["MONTH", "WEEK", "DAY"],
        "high_p": "MONTH",
        "high_period": "MONTH",
        "high_name": "月线",
        "kline_period": "MONTH",
        "label": "月 周 日",
        "desc": "月周日 (月线转折大买且上升趋势 + 日线 1买)",
    },
}


def _is_top_sell_downtrend(sym: str, period: str = "MONTH", force_refresh: bool = False) -> bool:
    """检查指定周期（月线或周线）是否处于见顶大卖之后的空头杀跌趋势。
    
    判定准则（任何一条满足即判定为见顶大卖下跌）：
    1. 过去 6 根 K 线内最高价到当前最新收盘价的回撤超过 12%，且最新收盘价跌破 5 周期移动均线 (MA5)。
    2. 最近 3 根 K 线构成顶分型（中间一根高点最高、低点最高），且当前收盘价低于顶分型中K线的最低点，且位于 MA5 下方。
    """
    df = _get_or_fetch_kline(sym, period=period, force_refresh=force_refresh)
    if df is None or len(df) < 5:
        return False

    try:
        closes = df["close"].values
        highs = df["high"].values
        lows = df["low"].values
        n = len(closes)

        last_close = float(closes[-1])
        ma5 = float(closes[-5:].mean())

        # 1. 见顶深幅杀跌回撤且跌破 MA5 生命线
        lookback = min(6, n)
        recent_peak = float(highs[-lookback:].max())
        if recent_peak > 0:
            drawdown_pct = (recent_peak - last_close) / recent_peak * 100.0
            if drawdown_pct >= 12.0 and last_close < ma5:
                return True

        # 2. 顶分型破位杀跌：倒数第2根为顶分型顶点，且最新价格跌破顶分型区间且在 MA5 下
        if n >= 4:
            h_prev2, h_prev1, h_cur = highs[-3], highs[-2], highs[-1]
            l_prev2, l_prev1, l_cur = lows[-3], lows[-2], lows[-1]
            if h_prev1 > h_prev2 and h_prev1 > h_cur and l_prev1 > l_prev2 and l_prev1 > l_cur:
                if last_close < min(l_prev1, l_prev2) and last_close < ma5:
                    return True

        return False
    except Exception:
        return False


def _safe_state_val(state: Any, key: str, default: Any = None) -> Any:
    """安全获取 PeriodState 对象或 dict 的属性/键值，防御性防止 AttributeError"""
    if state is None:
        return default
    if isinstance(state, dict):
        return state.get(key, default)
    return getattr(state, key, default)


def parse_chanlun_screener_preset(raw_period: str | None) -> dict[str, Any]:
    """解析缠论选股的级联周期预设。"""
    if not raw_period:
        return CHANLUN_PERIOD_PRESETS["DAY_30F_5F"]

    raw_str = str(raw_period).strip()
    clean = raw_str.upper().replace(" ", "_").replace("-", "_").replace(",", "_")

    # 1. 精确匹配 2BUY / 3BUY 拆分预设
    if "MONTH_WEEK_DAY_2BUY" in clean or ("MONTH" in clean and "WEEK" in clean and "DAY" in clean and ("2BUY" in clean or "2买" in raw_str)):
        return CHANLUN_PERIOD_PRESETS["MONTH_WEEK_DAY_2BUY"]
    if "MONTH_WEEK_DAY_3BUY" in clean or ("MONTH" in clean and "WEEK" in clean and "DAY" in clean and ("3BUY" in clean or "3买" in raw_str)):
        return CHANLUN_PERIOD_PRESETS["MONTH_WEEK_DAY_3BUY"]
    if "SEASON_MONTH_WEEK_2BUY" in clean or ("SEASON" in clean and "MONTH" in clean and "WEEK" in clean and ("2BUY" in clean or "2买" in raw_str)):
        return CHANLUN_PERIOD_PRESETS["SEASON_MONTH_WEEK_2BUY"]
    if "SEASON_MONTH_WEEK_3BUY" in clean or ("SEASON" in clean and "MONTH" in clean and "WEEK" in clean and ("3BUY" in clean or "3买" in raw_str)):
        return CHANLUN_PERIOD_PRESETS["SEASON_MONTH_WEEK_3BUY"]
    if "WEEK_DAY_30F_2BUY" in clean or (("WEEK" in clean and "DAY" in clean and "30F" in clean) and ("2BUY" in clean or "2买" in raw_str)):
        return CHANLUN_PERIOD_PRESETS["WEEK_DAY_30F_2BUY"]
    if "WEEK_DAY_30F_3BUY" in clean or (("WEEK" in clean and "DAY" in clean and "30F" in clean) and ("3BUY" in clean or "3买" in raw_str)):
        return CHANLUN_PERIOD_PRESETS["WEEK_DAY_30F_3BUY"]
    if "DAY_30F_5F_2BUY" in clean or (("DAY" in clean and "30F" in clean and "5F" in clean) and ("2BUY" in clean or "2买" in raw_str)):
        return CHANLUN_PERIOD_PRESETS["DAY_30F_5F_2BUY"]
    if "DAY_30F_5F_3BUY" in clean or (("DAY" in clean and "30F" in clean and "5F" in clean) and ("3BUY" in clean or "3买" in raw_str)):
        return CHANLUN_PERIOD_PRESETS["DAY_30F_5F_3BUY"]

    # 2. 季 月 周 (未指定具体 2/3 买)
    if "SEASON_MONTH_WEEK" in clean or ("SEASON" in clean and "MONTH" in clean and "WEEK" in clean) or ("季" in raw_str and "月" in raw_str and "周" in raw_str) or clean in ("SEASON", "SEASONAL", "S"):
        return CHANLUN_PERIOD_PRESETS["SEASON_MONTH_WEEK"]

    # 3. 30F 5F 1F
    if "30F_5F_1F" in clean or ("30F" in clean and "5F" in clean and "1F" in clean) or clean in ("30M", "30F", "1M", "5M"):
        return CHANLUN_PERIOD_PRESETS["30F_5F_1F"]

    # 4. 日 30F 5F (默认)
    if "DAY_30F_5F" in clean or ("DAY" in clean and "30F" in clean and "5F" in clean) or ("日" in raw_str and "30" in raw_str and "5" in raw_str) or clean in ("DAY", "DAILY", "D"):
        return CHANLUN_PERIOD_PRESETS["DAY_30F_5F"]

    # 5. 周 日 30F (未指定具体 2/3 买)
    if "WEEK_DAY_30F" in clean or ("WEEK" in clean and "DAY" in clean and "30F" in clean) or ("周" in raw_str and "日" in raw_str and "30" in raw_str) or clean in ("WEEK", "WEEKLY", "W"):
        return CHANLUN_PERIOD_PRESETS["WEEK_DAY_30F"]

    # 6. 月 周 日 (未指定具体 2/3 买)
    if "MONTH_WEEK_DAY" in clean or ("MONTH" in clean and "WEEK" in clean and "DAY" in clean) or ("月" in raw_str and "周" in raw_str and "日" in raw_str) or clean in ("MONTH", "MONTHLY", "M"):
        return CHANLUN_PERIOD_PRESETS["MONTH_WEEK_DAY"]

    return CHANLUN_PERIOD_PRESETS["DAY_30F_5F"]


def _evaluate_stock_for_strategy(
    sym: str,
    strategy_name: str,
    st: Any,
    lookback_bars: int,
    period: str = "DAY",
    force_refresh: bool = False
) -> dict[str, Any] | None:
    res_mode = None
    target_buy = None
    if strategy_name == "chanlun_strategy":
        cl_preset = parse_chanlun_screener_preset(period)
        eval_period = cl_preset["kline_period"]
        if "3BUY" in str(period or "").upper() or "3买" in str(period or ""):
            target_buy = "3BUY"
        elif "2BUY" in str(period or "").upper() or "2买" in str(period or ""):
            target_buy = "2BUY"
    elif strategy_name == "chanlun_resonance":
        cl_preset = None
        raw_p = str(period or "").strip().upper()
        raw_str_p = str(period or "").strip()
        if "2BUY" in raw_p or "2买" in raw_str_p:
            target_buy = "2BUY"
        elif "3BUY" in raw_p or "3买" in raw_str_p:
            target_buy = "3BUY"

        if raw_p in ("ALL_CASCADE", "ALL", "CASCADE", "级联"):
            res_mode = "ALL_CASCADE"
            eval_period = "DAY"
        elif "SEASON" in raw_p or "季" in str(period):
            res_mode = "SEASON_MONTH_WEEK"
            eval_period = "WEEK"
        elif ("5F" in raw_p or "5M" in raw_p or "5分" in str(period)) and ("DAY" in raw_p or "30F" in raw_p or "日" in str(period) or raw_p in ("5F", "5M")):
            res_mode = "DAY_30F_5F"
            eval_period = "5M"
        elif ("30F" in raw_p or "30M" in raw_p or "30分" in str(period)) and ("WEEK" in raw_p or "周" in str(period) or raw_p in ("30F", "30M")):
            res_mode = "WEEK_DAY_30F"
            eval_period = "30M"
        elif "MONTH" in raw_p or "月" in str(period):
            res_mode = "MONTH_WEEK_DAY"
            eval_period = "DAY"
        else:
            # 默认共振模式为月周日共振
            res_mode = "MONTH_WEEK_DAY"
            eval_period = "DAY"
    elif strategy_name == "chanlun_dual_resonance":
        cl_preset = None
        eval_period = "DAY"
    else:
        cl_preset = None
        eval_period = period

    df = _get_or_fetch_kline(sym, period=eval_period, force_refresh=force_refresh)
    if df is None or len(df) < 15:
        return None

    try:
        if strategy_name == "chanlun_resonance":
            from easy_tdx.chanlun.resonance import analyze_multi_period_resonance

            if target_buy == "2BUY":
                buy_match_keys = ("2BUY", "2买")
            elif target_buy == "3BUY":
                buy_match_keys = ("3BUY", "3买")
            else:
                buy_match_keys = ("2BUY", "3BUY", "2买", "3买")

            is_3buy_target = (target_buy == "3BUY" or "3BUY" in str(period).upper() or "3买" in str(period))

            if res_mode == "SEASON_MONTH_WEEK":
                # -------------------------------------------------------------
                # 1. 季月周 共振：季月大买多头趋势共振，筛选出周线上出现2买/3买的标的
                # 快速前置过滤：排除月线见顶大卖杀跌 (3类买点免除大级别风控限制)
                # -------------------------------------------------------------
                if not is_3buy_target and _is_top_sell_downtrend(sym, "MONTH", force_refresh=force_refresh):
                    return None

                res_smw = analyze_multi_period_resonance(
                    code=sym,
                    periods=["SEASON", "MONTH", "WEEK"],
                    count=300,
                    force_refresh=force_refresh,
                    screener_mode=True,
                )
                if not res_smw:
                    return None

                high_mmds = [m for m in res_smw.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "high"]
                mid_mmds = [m for m in res_smw.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "mid"]
                low_mmds = [m for m in res_smw.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "low"]

                sum_smw = res_smw.get("summary", {})
                high_state = sum_smw.get("high_state", {})
                mid_state = sum_smw.get("mid_state", {})

                # 季线与月线趋势：3买模式下免去大级别空头笔拦截
                if not is_3buy_target:
                    if _safe_state_val(high_state, "is_bearish", False):
                        return None
                    if high_mmds and not high_mmds[-1].get("is_buy", False) and "3SELL" in str(high_mmds[-1].get("type", "")).upper():
                        return None
                    if _safe_state_val(mid_state, "is_bearish", False):
                        return None
                    if mid_mmds and not mid_mmds[-1].get("is_buy", False) and "3SELL" in str(mid_mmds[-1].get("type", "")).upper():
                        return None

                # 周线上出现目标买点 (2买或3买)：
                # 时效性铁律：周线最新买点必须是目标类型，且最新买卖点不能是卖点(不能已被卖点终结)
                all_week_buys = [m for m in low_mmds if m.get("is_buy", False)]
                if not all_week_buys:
                    return None
                latest_week_buy = all_week_buys[-1]
                if not any(k in str(latest_week_buy.get("type", "")).upper() or k in str(latest_week_buy.get("label", "")) for k in buy_match_keys):
                    return None
                # 周线最新买卖点不能是卖点 (若最新是卖点说明走势已被终结/进入调整)
                if low_mmds and not low_mmds[-1].get("is_buy", False):
                    return None

                target_m = latest_week_buy
                buy_name = "2买" if ("2BUY" in str(target_m.get("type", "")).upper() or "2买" in str(target_m.get("label", ""))) else "3买"
                chan_tag = f"[季月周共振]季月大买·周线{buy_name}"

            elif res_mode == "MONTH_WEEK_DAY":
                # -------------------------------------------------------------
                # 2. 月周日 共振：月周大买多头趋势共振，筛选出日线上出现2买/3买的标的
                # 快速前置过滤：3类买点作为中枢突破启动点，免除月线周线见顶深跌过滤
                # -------------------------------------------------------------
                if not is_3buy_target:
                    if _is_top_sell_downtrend(sym, "MONTH", force_refresh=force_refresh):
                        return None
                    if _is_top_sell_downtrend(sym, "WEEK", force_refresh=force_refresh):
                        return None

                res_mwd = analyze_multi_period_resonance(
                    code=sym,
                    periods=["MONTH", "WEEK", "DAY"],
                    count=300,
                    force_refresh=force_refresh,
                    screener_mode=True,
                )
                if not res_mwd:
                    return None

                high_mmds = [m for m in res_mwd.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "high"]
                mid_mmds = [m for m in res_mwd.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "mid"]
                low_mmds = [m for m in res_mwd.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "low"]

                sum_mwd = res_mwd.get("summary", {})
                high_state = sum_mwd.get("high_state", {})
                mid_state = sum_mwd.get("mid_state", {})

                # 月线与周线趋势：3买模式下免去大级别空头笔与趋势杀跌拦截
                if not is_3buy_target:
                    if _safe_state_val(high_state, "is_bearish", False):
                        return None
                    if high_mmds and not high_mmds[-1].get("is_buy", False) and "3SELL" in str(high_mmds[-1].get("type", "")).upper():
                        return None
                    if _safe_state_val(mid_state, "is_bearish", False):
                        return None
                    if mid_mmds and not mid_mmds[-1].get("is_buy", False) and "3SELL" in str(mid_mmds[-1].get("type", "")).upper():
                        return None

                # 日线上出现目标买点 (2买或3买)：
                # 时效性铁律：日线最新买点必须是目标类型，且最新买卖点不能是卖点
                all_day_buys = [m for m in low_mmds if m.get("is_buy", False)]
                if not all_day_buys:
                    return None
                latest_day_buy = all_day_buys[-1]
                if not any(k in str(latest_day_buy.get("type", "")).upper() or k in str(latest_day_buy.get("label", "")) for k in buy_match_keys):
                    return None
                # 日线最新买卖点不能是卖点
                if low_mmds and not low_mmds[-1].get("is_buy", False):
                    return None

                target_m = latest_day_buy
                buy_name = "2买" if ("2BUY" in str(target_m.get("type", "")).upper() or "2买" in str(target_m.get("label", ""))) else "3买"
                chan_tag = f"[月周日共振]月周大买·日线{buy_name}"

            elif res_mode == "WEEK_DAY_30F":
                # -------------------------------------------------------------
                # 3. 周日30F 共振：周日大买多头趋势共振，筛选出30F上出现2买/3买的标的
                # 快速前置过滤：排除周线见顶大卖杀跌 (3买模式免除)
                # -------------------------------------------------------------
                if not is_3buy_target and _is_top_sell_downtrend(sym, "WEEK", force_refresh=force_refresh):
                    return None

                res_wd30 = analyze_multi_period_resonance(
                    code=sym,
                    periods=["WEEK", "DAY", "30F"],
                    count=300,
                    force_refresh=force_refresh,
                    screener_mode=True,
                )
                if not res_wd30:
                    return None

                high_mmds = [m for m in res_wd30.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "high"]
                mid_mmds = [m for m in res_wd30.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "mid"]
                low_mmds = [m for m in res_wd30.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "low"]

                sum_wd30 = res_wd30.get("summary", {})
                high_state = sum_wd30.get("high_state", {})
                mid_state = sum_wd30.get("mid_state", {})

                # 3买模式下免去大级别空头笔拦截
                if not is_3buy_target:
                    if _safe_state_val(high_state, "is_bearish", False):
                        return None
                    if high_mmds and not high_mmds[-1].get("is_buy", False) and "3SELL" in str(high_mmds[-1].get("type", "")).upper():
                        return None
                    if _safe_state_val(mid_state, "is_bearish", False):
                        return None
                    if mid_mmds and not mid_mmds[-1].get("is_buy", False) and "3SELL" in str(mid_mmds[-1].get("type", "")).upper():
                        return None

                # 30F 上出现目标买点 (2买或3买)：
                # 时效性铁律：30F最新买点必须是目标类型，且最新买卖点不能是卖点
                all_f30_buys = [m for m in low_mmds if m.get("is_buy", False)]
                if not all_f30_buys:
                    return None
                latest_f30_buy = all_f30_buys[-1]
                if not any(k in str(latest_f30_buy.get("type", "")).upper() or k in str(latest_f30_buy.get("label", "")) for k in buy_match_keys):
                    return None
                # 30F 最新买卖点不能是卖点
                if low_mmds and not low_mmds[-1].get("is_buy", False):
                    return None

                target_m = latest_f30_buy
                buy_name = "2买" if ("2BUY" in str(target_m.get("type", "")).upper() or "2买" in str(target_m.get("label", ""))) else "3买"
                chan_tag = f"[周日30F共振]周日大买·30F{buy_name}"

            elif res_mode == "DAY_30F_5F":
                # -------------------------------------------------------------
                # 3.5 日30F5F 共振：日线与30F趋势共振，筛选出5F分钟周期上出现2买/3买的标的
                # -------------------------------------------------------------
                if not is_3buy_target and _is_top_sell_downtrend(sym, "DAY", force_refresh=force_refresh):
                    return None

                res_d30f5 = analyze_multi_period_resonance(
                    code=sym,
                    periods=["DAY", "30F", "5F"],
                    count=300,
                    force_refresh=force_refresh,
                    screener_mode=True,
                )
                if not res_d30f5:
                    return None

                high_mmds = [m for m in res_d30f5.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "high"]
                mid_mmds = [m for m in res_d30f5.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "mid"]
                low_mmds = [m for m in res_d30f5.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "low"]

                sum_d30f5 = res_d30f5.get("summary", {})
                high_state = sum_d30f5.get("high_state", {})
                mid_state = sum_d30f5.get("mid_state", {})

                # 3买模式下免去大级别空头笔拦截，专注筛选精准5F 3买确认
                if not is_3buy_target:
                    if _safe_state_val(high_state, "is_bearish", False):
                        return None
                    if high_mmds and not high_mmds[-1].get("is_buy", False) and "3SELL" in str(high_mmds[-1].get("type", "")).upper():
                        return None
                    if _safe_state_val(mid_state, "is_bearish", False):
                        return None
                    if mid_mmds and not mid_mmds[-1].get("is_buy", False) and "3SELL" in str(mid_mmds[-1].get("type", "")).upper():
                        return None

                # 5F 上出现目标买点 (2买或3买)，且最新买卖点不能已被卖点破坏
                all_f5_buys = [m for m in low_mmds if m.get("is_buy", False)]
                if not all_f5_buys:
                    return None
                latest_f5_buy = all_f5_buys[-1]
                if not any(k in str(latest_f5_buy.get("type", "")).upper() or k in str(latest_f5_buy.get("label", "")) for k in buy_match_keys):
                    return None
                if low_mmds and not low_mmds[-1].get("is_buy", False):
                    return None

                target_m = latest_f5_buy
                buy_name = "2买" if ("2BUY" in str(target_m.get("type", "")).upper() or "2买" in str(target_m.get("label", ""))) else "3买"
                chan_tag = f"[日30F5F共振]日30F多头·5F{buy_name}"

            else:
                # -------------------------------------------------------------
                # 4. 全级别三级联共振 (ALL_CASCADE 兼容模式)
                # -------------------------------------------------------------
                if _is_top_sell_downtrend(sym, "MONTH", force_refresh=force_refresh):
                    return None

                res_mwd = analyze_multi_period_resonance(
                    code=sym,
                    periods=["MONTH", "WEEK", "DAY"],
                    count=300,
                    force_refresh=force_refresh,
                    screener_mode=True,
                )
                if not res_mwd:
                    return None
                high_mwd = [m for m in res_mwd.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "high"]
                low_mwd = [m for m in res_mwd.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "low"]
                if not high_mwd:
                    return None
                sum_mwd = res_mwd.get("summary", {})
                high_state_m = sum_mwd.get("high_state", {})
                mid_state_w = sum_mwd.get("mid_state", {})

                # 1.1 月线最近一次转折是大买
                last_m_high = high_mwd[-1]
                if not last_m_high.get("is_buy", False) or "SELL" in str(last_m_high.get("type", "")).upper() or "卖" in str(last_m_high.get("label", "")):
                    return None
                m_bars_ago = _safe_state_val(high_state_m, "recent_mmd_bars_ago")
                if m_bars_ago is not None and int(m_bars_ago) > 8:
                    return None
                # 1.2 月线保持上升趋势
                if _safe_state_val(high_state_m, "is_bearish", False) or _safe_state_val(mid_state_w, "is_bearish", False):
                    return None
                # 1.3 月线最近一笔是向下笔
                m_bi_dir = str(_safe_state_val(high_state_m, "bi_direction", "")).lower()
                if m_bi_dir not in ("down", "向下", "向下笔"):
                    return None
                # 1.4 同时日线出现 1买
                day_1buys = [
                    m for m in low_mwd
                    if m.get("is_buy") and ("1BUY" in str(m.get("type", "")).upper() or "1买" in str(m.get("label", "")))
                ]
                if not day_1buys:
                    return None
                if low_mwd and not low_mwd[-1].get("is_buy", False):
                    return None

                # 条件 2：周日30M区间套 (WEEK_DAY_30F)
                if _is_top_sell_downtrend(sym, "WEEK", force_refresh=force_refresh):
                    return None
                res_wd30 = analyze_multi_period_resonance(
                    code=sym,
                    periods=["WEEK", "DAY", "30F"],
                    count=300,
                    force_refresh=force_refresh,
                    screener_mode=True,
                )
                if not res_wd30:
                    return None
                high_wd30 = [m for m in res_wd30.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "high"]
                low_wd30 = [m for m in res_wd30.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "low"]
                if not high_wd30:
                    return None
                sum_wd30 = res_wd30.get("summary", {})
                high_state_w = sum_wd30.get("high_state", {})

                # 2.1 周线最近一次转折是大买
                last_w_high = high_wd30[-1]
                if not last_w_high.get("is_buy", False) or "SELL" in str(last_w_high.get("type", "")).upper() or "卖" in str(last_w_high.get("label", "")):
                    return None
                w_bars_ago = _safe_state_val(high_state_w, "recent_mmd_bars_ago")
                if w_bars_ago is not None and int(w_bars_ago) > 8:
                    return None
                # 2.2 周线保持上升趋势
                if _safe_state_val(high_state_w, "is_bearish", False):
                    return None
                # 2.3 周线最近一笔是向下笔
                w_bi_dir = str(_safe_state_val(high_state_w, "bi_direction", "")).lower()
                if w_bi_dir not in ("down", "向下", "向下笔"):
                    return None
                # 2.4 同时 30M 出现 1买
                f30_1buys = [
                    m for m in low_wd30
                    if m.get("is_buy") and ("1BUY" in str(m.get("type", "")).upper() or "1买" in str(m.get("label", "")))
                ]
                if not f30_1buys:
                    return None
                if low_wd30 and not low_wd30[-1].get("is_buy", False):
                    return None

                # 条件 3：日30M5F区间套 (DAY_30F_5F)
                res_d30f5 = analyze_multi_period_resonance(
                    code=sym,
                    periods=["DAY", "30F", "5F"],
                    count=300,
                    force_refresh=force_refresh,
                    screener_mode=True,
                )
                if not res_d30f5:
                    return None
                high_d30f5 = [m for m in res_d30f5.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "high"]
                low_d30f5 = [m for m in res_d30f5.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "low"]
                if not high_d30f5:
                    return None
                sum_d30f5 = res_d30f5.get("summary", {})
                high_state_d = sum_d30f5.get("high_state", {})

                # 3.1 日线最近一次转折是大买
                last_d_high = high_d30f5[-1]
                if not last_d_high.get("is_buy", False) or "SELL" in str(last_d_high.get("type", "")).upper() or "卖" in str(last_d_high.get("label", "")):
                    return None
                d_bars_ago = _safe_state_val(high_state_d, "recent_mmd_bars_ago")
                if d_bars_ago is not None and int(d_bars_ago) > 15:
                    return None
                # 3.2 日线最近一笔是向下笔
                d_bi_dir = str(_safe_state_val(high_state_d, "bi_direction", "")).lower()
                if d_bi_dir not in ("down", "向下", "向下笔"):
                    return None
                # 3.3 同时 5M 出现 2买
                f5_2buys = [
                    m for m in low_d30f5
                    if m.get("is_buy") and ("2BUY" in str(m.get("type", "")).upper() or "2买" in str(m.get("label", "")))
                ]
                if not f5_2buys:
                    return None
                if low_d30f5 and not low_d30f5[-1].get("is_buy", False):
                    return None

                target_m = f5_2buys[-1]
                chan_tag = "[缠论全级别共振]月周日1买+周日30M1买+日30M5F2买"

            last_m = target_m
            label = str(last_m.get("label", ""))
            m_type = str(last_m.get("type", "")).upper()

            sig_df = df.copy()
            sig_date_str = str(last_m.get("date", "")).strip()
            date_col = "datetime" if "datetime" in sig_df.columns else "date"
            dt_series = sig_df[date_col].astype(str)

            match_indices = sig_df.index[dt_series.str.startswith(sig_date_str)]
            if len(match_indices) == 0 and len(sig_date_str) >= 16:
                match_indices = sig_df.index[dt_series.str.startswith(sig_date_str[:16])]
            if len(match_indices) == 0 and len(sig_date_str) >= 10:
                match_ge = sig_df.index[dt_series.str.startswith(sig_date_str[:10]) & (dt_series >= sig_date_str)]
                if len(match_ge) > 0:
                    match_indices = match_ge[:1]
                else:
                    match_indices = sig_df.index[dt_series.str.startswith(sig_date_str[:10])]
            if len(match_indices) == 0 and len(sig_date_str) >= 7 and eval_period in ("MONTH", "SEASON"):
                match_indices = sig_df.index[dt_series.str.startswith(sig_date_str[:7])]
            if len(match_indices) == 0:
                match_indices = sig_df.index[dt_series <= sig_date_str]

            # 严格时效性防线：若买点日期早于K线最早日期或无法定位，说明信号陈旧已失效，直接剔除
            earliest_dt = str(dt_series.iloc[0])[:10]
            if len(match_indices) == 0:
                return None
            if sig_date_str and len(sig_date_str) >= 10 and sig_date_str[:10] < earliest_dt:
                return None

            trigger_loc = sig_df.index.get_loc(match_indices[-1])
            trigger_bar = sig_df.iloc[trigger_loc]
            trigger_idx = match_indices[-1]
            days_ago = len(sig_df) - 1 - trigger_loc

            # 1. 严格时效性控制：根据各周期特征自适应调整回溯窗口
            if res_mode == "SEASON_MONTH_WEEK":
                effective_lookback = max(8, (lookback_bars // 5 + 1)) if lookback_bars > 0 else 12
            elif res_mode == "WEEK_DAY_30F":
                effective_lookback = (lookback_bars * 4) if lookback_bars > 0 else 60
            elif res_mode == "DAY_30F_5F":
                effective_lookback = min(240, max(24, lookback_bars * 48)) if lookback_bars > 0 else 96
            else:
                effective_lookback = lookback_bars if lookback_bars > 0 else 22

            if days_ago > effective_lookback:
                return None

            # 2. 价格与风控防线：3类买点免除大级别止损与涨幅限制风控，由黄金分割0.382标签提供提示
            last_c = float(sig_df.iloc[-1]["close"])
            trigger_p = float(last_m.get("price", 0.0))
            if trigger_p > 0:
                if not is_3buy_target and last_c < trigger_p * 0.95:
                    return None
                since_pct = (last_c - trigger_p) / trigger_p * 100.0
                max_rise = 35.0 if res_mode == "SEASON_MONTH_WEEK" else (30.0 if res_mode == "MONTH_WEEK_DAY" else 25.0)
                if not is_3buy_target and since_pct > max_rise:
                    return None
        elif strategy_name == "chanlun_dual_resonance":
            # -------------------------------------------------------------
            # 缠论二级共振策略：必须全部同时满足下列三个条件：
            # 1. 周日30F：周线最近一笔为向下笔 并且 周线出现1买；
            # 2. 日30F5F：日线最近一笔为向下笔 并且 日线出现1买；
            # 3. 次级别：次级别(30F/5F)出现 2买或者3买。
            # 任何一个条件不满足均一票否决。
            # -------------------------------------------------------------
            from easy_tdx.chanlun.resonance import analyze_multi_period_resonance

            # 条件 1：周日30F区间套 (WEEK_DAY_30F)
            if _is_top_sell_downtrend(sym, "WEEK", force_refresh=force_refresh):
                return None
            res_wd30 = analyze_multi_period_resonance(
                code=sym,
                periods=["WEEK", "DAY", "30F"],
                count=300,
                force_refresh=force_refresh,
                screener_mode=True,
            )
            if not res_wd30:
                return None
            high_wd30 = [m for m in res_wd30.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "high"]
            if not high_wd30:
                return None
            sum_wd30 = res_wd30.get("summary", {})
            high_state_w = sum_wd30.get("high_state", {})

            # 1.1 周线保持良好趋势，非空头
            if high_state_w.get("is_bearish", False):
                return None
            # 1.2 周线最近一笔为向下笔
            w_bi_dir = str(high_state_w.get("bi_direction", "")).lower()
            if w_bi_dir not in ("down", "向下", "向下笔"):
                return None
            # 1.3 周线出现 1买
            w_1buys = [
                m for m in high_wd30
                if m.get("is_buy") and ("1BUY" in str(m.get("type", "")).upper() or "1买" in str(m.get("label", "")))
            ]
            if not w_1buys:
                return None
            # 周线最新买卖点不能被卖点破坏
            if high_wd30 and not high_wd30[-1].get("is_buy", False):
                return None
            w_bars_ago = high_state_w.get("recent_mmd_bars_ago")
            if w_bars_ago is not None and int(w_bars_ago) > 15:
                return None

            # 条件 2：日30F5F区间套 (DAY_30F_5F)
            res_d30f5 = analyze_multi_period_resonance(
                code=sym,
                periods=["DAY", "30F", "5F"],
                count=300,
                force_refresh=force_refresh,
                screener_mode=True,
            )
            if not res_d30f5:
                return None
            high_d30f5 = [m for m in res_d30f5.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "high"]
            if not high_d30f5:
                return None
            sum_d30f5 = res_d30f5.get("summary", {})
            high_state_d = sum_d30f5.get("high_state", {})

            # 2.1 日线最近一笔为向下笔
            d_bi_dir = str(high_state_d.get("bi_direction", "")).lower()
            if d_bi_dir not in ("down", "向下", "向下笔"):
                return None
            # 2.2 日线出现 1买
            d_1buys = [
                m for m in high_d30f5
                if m.get("is_buy") and ("1BUY" in str(m.get("type", "")).upper() or "1买" in str(m.get("label", "")))
            ]
            if not d_1buys:
                return None
            # 日线最新买卖点不能被卖点破坏
            if high_d30f5 and not high_d30f5[-1].get("is_buy", False):
                return None
            d_bars_ago = high_state_d.get("recent_mmd_bars_ago")
            if d_bars_ago is not None and int(d_bars_ago) > 22:
                return None

            # 条件 3：次级别出现 2买或者3买
            # 在日30F5F区间套中，次级别为 30F (mid) 与 5F (low)
            sub_mmds = [
                m for m in res_d30f5.get("unified_chart", {}).get("mmd_marks", [])
                if m.get("level") in ("mid", "low")
            ]
            sub_buys = [
                m for m in sub_mmds
                if m.get("is_buy") and any(k in str(m.get("type", "")).upper() or k in str(m.get("label", "")) for k in ("2BUY", "3BUY", "2买", "3买"))
            ]
            if not sub_buys:
                # 兼容查找周日30F中的30F (low) 2买或3买
                low_wd30_buys = [
                    m for m in res_wd30.get("unified_chart", {}).get("mmd_marks", [])
                    if m.get("level") == "low" and m.get("is_buy") and any(k in str(m.get("type", "")).upper() or k in str(m.get("label", "")) for k in ("2BUY", "3BUY", "2买", "3买"))
                ]
                if not low_wd30_buys:
                    return None
                sub_buys = low_wd30_buys

            # 次级别最新买卖点若为严重卖点破位（如3卖），淘汰
            if sub_mmds and not sub_mmds[-1].get("is_buy", False) and "3SELL" in str(sub_mmds[-1].get("type", "")).upper():
                return None

            # 选取次级别最新的 2买/3买 作为精准进场买点
            target_m = sub_buys[-1]
            last_m = target_m
            label = str(last_m.get("label", ""))
            m_type = str(last_m.get("type", "")).upper()

            sub_name = "30M" if ("30F" in label or "30分" in label or target_m.get("level") == "mid") else "5M"
            buy_name = "2买" if ("2BUY" in m_type or "2买" in label) else "3买"
            chan_tag = f"[缠论二级共振]周线1买+日线1买+{sub_name}{buy_name}"

            sig_df = df.copy()
            sig_date_str = str(last_m.get("date", "")).strip()
            date_col = "datetime" if "datetime" in sig_df.columns else "date"
            dt_series = sig_df[date_col].astype(str)

            match_indices = sig_df.index[dt_series.str.startswith(sig_date_str[:10])]
            if len(match_indices) == 0:
                match_indices = sig_df.index[dt_series <= sig_date_str]

            if len(match_indices) > 0:
                trigger_loc = sig_df.index.get_loc(match_indices[-1])
                trigger_bar = sig_df.iloc[trigger_loc]
                trigger_idx = match_indices[-1]
                days_ago = len(sig_df) - 1 - trigger_loc
            else:
                trigger_bar = sig_df.iloc[-1]
                trigger_idx = sig_df.index[-1]
                trigger_loc = len(sig_df) - 1
                days_ago = 0

            # 1. 严格时效性控制：买点必须在指定时间窗口内 (默认一月前 / 22交易日)
            effective_lookback = lookback_bars if lookback_bars > 0 else 22
            if days_ago > effective_lookback:
                return None

            # 2. 价格与风控防线：3类买点免除大级别止损与涨幅限制风控
            last_c = float(sig_df.iloc[-1]["close"])
            trigger_p = float(last_m.get("price", 0.0))
            is_dual_3buy = ("3BUY" in str(target_buy or "").upper() or "3买" in str(target_buy or "") or "3BUY" in m_type or "3买" in label)
            if trigger_p > 0:
                if not is_dual_3buy and last_c < trigger_p * 0.95:
                    return None
                since_pct = (last_c - trigger_p) / trigger_p * 100.0
                if not is_dual_3buy and since_pct > 25.0:
                    return None
        elif strategy_name == "chanlun_strategy":
            assert cl_preset is not None
            chan_periods = cl_preset["periods"]
            high_name = cl_preset["high_name"]
            high_p = cl_preset["high_p"]
            preset_key = cl_preset.get("key", "DAY_30F_5F")

            # 全局大级别前置防线：三买模式免去月线见顶杀跌限制
            is_cl_3buy = ("3BUY" in str(preset_key).upper() or "3买" in str(cl_preset.get("label", "")) or preset_key == "DAY_30F_5F")
            if not is_cl_3buy and _is_top_sell_downtrend(sym, "MONTH", force_refresh=force_refresh):
                return None

            # 执行三周期缠论立体共振分析，大周期为 high_p (30F / 日 / 周 / 月)
            from easy_tdx.chanlun.resonance import analyze_multi_period_resonance
            chan_res = analyze_multi_period_resonance(
                code=sym,
                periods=chan_periods,
                count=300,
                force_refresh=force_refresh,
                screener_mode=True,
            )
            if not chan_res:
                return None

            unified = chan_res.get("unified_chart", {})
            mmd_marks = unified.get("mmd_marks", [])
            high_mmds = [m for m in mmd_marks if m.get("level") == "high"]
            low_mmds = [m for m in mmd_marks if m.get("level") == "low"]

            if not high_mmds:
                return None

            summary = chan_res.get("summary", {})
            high_state = summary.get("high_state", {})
            mid_state = summary.get("mid_state", {})
            low_state = summary.get("low_state", {})

            # 1. 大级别最近一次转折必须是大买 (last_high 必须是买点，绝不能是卖点破坏)
            last_high = high_mmds[-1]
            if not last_high.get("is_buy", False):
                return None
            if "SELL" in str(last_high.get("type", "")).upper() or "卖" in str(last_high.get("label", "")):
                return None

            # 大周期时效性防线：大买转折不能过于陈旧 (月线 <= 6 根, 周线 <= 8 根, 日线 <= 15 根, 分钟线 <= 30 根)
            high_bars_ago = high_state.get("recent_mmd_bars_ago")
            if high_bars_ago is not None:
                max_high_bars = 6 if high_p == "MONTH" else (8 if high_p == "WEEK" else (15 if high_p == "DAY" else 30))
                if int(high_bars_ago) > max_high_bars:
                    return None

            # 2. 根据各级联区间套策略，严格检验大周期趋势维持与小级别买点
            if "SEASON" in preset_key:
                # 季月周区间套 (SEASON_MONTH_WEEK)
                if high_state.get("is_bearish", False):
                    return None
                if not is_cl_3buy and _is_top_sell_downtrend(sym, "MONTH", force_refresh=force_refresh):
                    return None
                if mid_state.get("is_bearish", False):
                    return None

                all_week_buys = [m for m in low_mmds if m.get("is_buy", False)]
                if not all_week_buys:
                    return None
                latest_week_buy = all_week_buys[-1]
                if target_buy == "3BUY":
                    if not ("3BUY" in str(latest_week_buy.get("type", "")).upper() or "3买" in str(latest_week_buy.get("label", ""))):
                        return None
                elif target_buy == "2BUY":
                    if not ("2BUY" in str(latest_week_buy.get("type", "")).upper() or "2买" in str(latest_week_buy.get("label", ""))):
                        return None
                # 周线最新买卖点不能被卖点破坏
                if low_mmds and not low_mmds[-1].get("is_buy", False):
                    return None

                target_m = latest_week_buy
                b_name = "3买" if ("3BUY" in str(target_m.get("type", "")).upper() or "3买" in str(target_m.get("label", ""))) else ("2买" if "2BUY" in str(target_m.get("type", "")).upper() else "买点")
                chan_tag = f"[季月周]大买共振·周线{b_name}"

            elif "MONTH_WEEK_DAY" in preset_key:
                # 月周日区间套上最近一次转折是大买，月线保持上升趋势，月线最近一笔是向下笔，同时日线出现目标买点
                if high_state.get("is_bearish", False):
                    return None
                if not is_cl_3buy and _is_top_sell_downtrend(sym, "MONTH", force_refresh=force_refresh):
                    return None
                if mid_state.get("is_bearish", False):
                    return None
                m_bi_dir = str(high_state.get("bi_direction", "")).lower()
                if m_bi_dir not in ("down", "向下", "向下笔"):
                    return None

                all_day_buys = [m for m in low_mmds if m.get("is_buy", False)]
                if not all_day_buys:
                    return None
                latest_day_buy = all_day_buys[-1]
                if target_buy == "3BUY":
                    if not ("3BUY" in str(latest_day_buy.get("type", "")).upper() or "3买" in str(latest_day_buy.get("label", ""))):
                        return None
                elif target_buy == "2BUY":
                    if not ("2BUY" in str(latest_day_buy.get("type", "")).upper() or "2买" in str(latest_day_buy.get("label", ""))):
                        return None
                else:
                    if not ("1BUY" in str(latest_day_buy.get("type", "")).upper() or "1买" in str(latest_day_buy.get("label", "")) or "BUY" in str(latest_day_buy.get("type", "")).upper()):
                        return None

                # 日线最近买卖点不能被卖点破坏
                if low_mmds and not low_mmds[-1].get("is_buy", False):
                    return None
                target_m = latest_day_buy
                b_name = "3买" if ("3BUY" in str(target_m.get("type", "")).upper() or "3买" in str(target_m.get("label", ""))) else ("2买" if "2BUY" in str(target_m.get("type", "")).upper() else "1买")
                chan_tag = f"[月周日]大买共振·日线{b_name}"

            elif "WEEK_DAY_30F" in preset_key:
                # 周日30M 区间套上最近一次转折是大买，周线保持上升趋势，周线最近一笔是向下笔，同时30M出现目标买点
                if high_state.get("is_bearish", False):
                    return None
                if not is_cl_3buy and _is_top_sell_downtrend(sym, "WEEK", force_refresh=force_refresh):
                    return None
                w_bi_dir = str(high_state.get("bi_direction", "")).lower()
                if w_bi_dir not in ("down", "向下", "向下笔"):
                    return None

                all_f30_buys = [m for m in low_mmds if m.get("is_buy", False)]
                if not all_f30_buys:
                    return None
                latest_f30_buy = all_f30_buys[-1]
                if target_buy == "3BUY":
                    if not ("3BUY" in str(latest_f30_buy.get("type", "")).upper() or "3买" in str(latest_f30_buy.get("label", ""))):
                        return None
                elif target_buy == "2BUY":
                    if not ("2BUY" in str(latest_f30_buy.get("type", "")).upper() or "2买" in str(latest_f30_buy.get("label", ""))):
                        return None
                else:
                    if not ("1BUY" in str(latest_f30_buy.get("type", "")).upper() or "1买" in str(latest_f30_buy.get("label", "")) or "BUY" in str(latest_f30_buy.get("type", "")).upper()):
                        return None

                if low_mmds and not low_mmds[-1].get("is_buy", False):
                    return None
                target_m = latest_f30_buy
                b_name = "3买" if ("3BUY" in str(target_m.get("type", "")).upper() or "3买" in str(target_m.get("label", ""))) else ("2买" if "2BUY" in str(target_m.get("type", "")).upper() else "1买")
                chan_tag = f"[周日30M]大买共振·30M{b_name}"

            elif "DAY_30F_5F" in preset_key:
                # 日30M5F 区间套上最近一次转折是大买，日线最近一笔是向下笔，同时5M出现2买
                d_bi_dir = str(high_state.get("bi_direction", "")).lower()
                if d_bi_dir not in ("down", "向下", "向下笔"):
                    return None

                all_f5_buys = [m for m in low_mmds if m.get("is_buy", False)]
                if not all_f5_buys:
                    return None
                latest_f5_buy = all_f5_buys[-1]
                if target_buy == "3BUY":
                    if not ("3BUY" in str(latest_f5_buy.get("type", "")).upper() or "3买" in str(latest_f5_buy.get("label", ""))):
                        return None
                elif target_buy == "2BUY":
                    if not ("2BUY" in str(latest_f5_buy.get("type", "")).upper() or "2买" in str(latest_f5_buy.get("label", ""))):
                        return None
                else:
                    if not ("2BUY" in str(latest_f5_buy.get("type", "")).upper() or "2买" in str(latest_f5_buy.get("label", "")) or "BUY" in str(latest_f5_buy.get("type", "")).upper()):
                        return None

                if low_mmds and not low_mmds[-1].get("is_buy", False):
                    return None
                target_m = latest_f5_buy
                b_name = "3买" if ("3BUY" in str(target_m.get("type", "")).upper() or "3买" in str(target_m.get("label", ""))) else "2买"
                chan_tag = f"[日30M5F]大买共振·5M{b_name}"

            elif "30F_5F_1F" in preset_key:
                # 30F_5F_1F 超短日内区间套
                all_f1_buys = [m for m in low_mmds if m.get("is_buy", False)]
                if not all_f1_buys:
                    return None
                latest_f1_buy = all_f1_buys[-1]
                if target_buy == "3BUY":
                    if not ("3BUY" in str(latest_f1_buy.get("type", "")).upper() or "3买" in str(latest_f1_buy.get("label", ""))):
                        return None
                elif target_buy == "2BUY":
                    if not ("2BUY" in str(latest_f1_buy.get("type", "")).upper() or "2买" in str(latest_f1_buy.get("label", ""))):
                        return None
                if low_mmds and not low_mmds[-1].get("is_buy", False):
                    return None
                target_m = latest_f1_buy
                chan_tag = f"[{high_name}]大买共振·1F进场"
            else:
                return None

            last_m = target_m
            label = str(last_m.get("label", ""))
            m_type = str(last_m.get("type", "")).upper()

            sig_df = df.copy()

            # 定位触发日及价格
            sig_date_str = str(last_m.get("date", "")).strip()
            date_col = "datetime" if "datetime" in sig_df.columns else "date"
            dt_series = sig_df[date_col].astype(str)

            match_indices = sig_df.index[dt_series.str.startswith(sig_date_str)]
            if len(match_indices) == 0 and len(sig_date_str) >= 16:
                # 尝试匹配到分钟 "YYYY-MM-DD HH:MM"
                match_indices = sig_df.index[dt_series.str.startswith(sig_date_str[:16])]
            if len(match_indices) == 0 and len(sig_date_str) >= 10:
                # 若为同一天，寻找时间紧随其后的K线 (如 09:31 落在 10:00 K线)
                match_ge = sig_df.index[dt_series.str.startswith(sig_date_str[:10]) & (dt_series >= sig_date_str)]
                if len(match_ge) > 0:
                    match_indices = match_ge[:1]
                else:
                    match_indices = sig_df.index[dt_series.str.startswith(sig_date_str[:10])]
            if len(match_indices) == 0 and len(sig_date_str) >= 7 and cl_preset["kline_period"] == "MONTH":
                # 月线匹配 YYYY-MM
                match_indices = sig_df.index[dt_series.str.startswith(sig_date_str[:7])]
            if len(match_indices) == 0:
                match_indices = sig_df.index[dt_series <= sig_date_str]

            # 严格时效性防线：若买点日期早于K线最早日期或无法定位，说明信号陈旧已失效，直接剔除
            earliest_dt = str(dt_series.iloc[0])[:10]
            if len(match_indices) == 0:
                if sig_date_str and len(sig_date_str) >= 10 and sig_date_str[:10] < earliest_dt:
                    return None
                bars_ago_val = high_state.get("recent_mmd_bars_ago")
                if bars_ago_val is not None and 0 <= int(bars_ago_val) < len(sig_df):
                    days_ago = int(bars_ago_val)
                    trigger_loc = max(0, len(sig_df) - 1 - days_ago)
                    trigger_bar = sig_df.iloc[trigger_loc]
                    trigger_idx = sig_df.index[trigger_loc]
                else:
                    return None
            else:
                trigger_loc = sig_df.index.get_loc(match_indices[-1])
                trigger_bar = sig_df.iloc[trigger_loc]
                trigger_idx = match_indices[-1]
                days_ago = len(sig_df) - 1 - trigger_loc

            # 1. 严格时效性控制：买点必须发生在近期（回溯22个实际交易日，即保证一个月的自然交易日，排除节假日干扰）
            is_min_period = cl_preset["kline_period"] in ("30M", "60M", "120M", "15M", "5M")
            default_limit = 44 if is_min_period else 22
            effective_lookback = lookback_bars if lookback_bars > 0 else default_limit
            if days_ago > effective_lookback:
                return None

            # 2. 价格与风控防线：3类买点免除止损与涨幅透支大级别风控限制
            last_c = float(sig_df.iloc[-1]["close"])
            trigger_p = float(last_m.get("price", 0.0))
            if trigger_p > 0:
                # 止损过滤：跌破买点价 5% 视为买点破坏失效 (3类买点免除)
                if not is_cl_3buy and last_c < trigger_p * 0.95:
                    return None
                # 透支过滤：自买点以来涨幅超 25% 视为已大幅兑现/追高风险，不推荐 (3类买点免除)
                since_pct = (last_c - trigger_p) / trigger_p * 100.0
                if not is_cl_3buy and since_pct > 25.0:
                    return None

            # 3. 区间套次级别共振过滤：
            # 若次级别最新最后点位处于严重卖点破位 (如次级别3卖)，排除
            mid_mmds = [m for m in chan_res.get("unified_chart", {}).get("mmd_marks", []) if m.get("level") == "mid"]
            if mid_mmds:
                last_mid = mid_mmds[-1]
                if not last_mid.get("is_buy", True) and "3SELL" in str(last_mid.get("type", "")).upper():
                    mid_date_str = str(last_mid.get("date", "")).strip()
                    mid_matches = sig_df.index[dt_series.str.startswith(mid_date_str[:10])]
                    if len(mid_matches) > 0:
                        mid_days_ago = len(sig_df) - 1 - sig_df.index.get_loc(mid_matches[-1])
                        if mid_days_ago <= 3:
                            return None
        elif strategy_name == "td_sequential":
            sig_df = st.generate_signals(df)
            if sig_df is None:
                return None
            # 严格以 K 线显示的 TD_SEQUENTIAL 算法为单一基准：
            # 必须保证最新一根 K 线的上升九转序列真实点亮且在第3根日线及以上 (td9_h[-1] >= 3)，
            # 在第3根日线时开始标注，严格过滤掉未达3根 (td9_h[-1] < 3)、未点亮/已中断 (td9_h[-1] == 0) 或已转为下跌低序列 (td9_l[-1] > 0) 的股票
            c_vals = sig_df["close"].values
            td9_h, td9_l = TD_SEQUENTIAL(c_vals, 9)
            cur_h_seq = int(td9_h[-1])
            cur_l_seq = int(td9_l[-1])
            if cur_h_seq < 3 or cur_l_seq > 0:
                return None

            days_ago = cur_h_seq - 3
            if lookback_bars > 0 and days_ago >= lookback_bars:
                return None

            trigger_loc = max(0, len(sig_df) - 1 - days_ago)
            trigger_bar = sig_df.iloc[trigger_loc]
            trigger_idx = sig_df.index[trigger_loc]
        else:
            sig_df = st.generate_signals(df)
            if sig_df is None:
                return None
            if "buy_signal" not in sig_df.columns:
                return None

            window_size = min(lookback_bars, len(sig_df))
            recent_df = sig_df.iloc[-window_size:]
            buy_mask = recent_df["buy_signal"].astype(bool)

            if not buy_mask.any():
                return None

            trigger_idx = buy_mask[buy_mask].index[-1]
            trigger_bar = sig_df.loc[trigger_idx]
            trigger_loc = sig_df.index.get_loc(trigger_idx)
            days_ago = len(sig_df) - 1 - trigger_loc

            # 触发后若已产生卖出破位信号，则该信号已终结或止损，坚决排除
            if "sell_signal" in sig_df.columns:
                recent_sells = sig_df["sell_signal"].iloc[trigger_loc + 1:].astype(bool)
                if recent_sells.any():
                    return None

            # 波浪理论主升3浪专项风控：
            if strategy_name == "wave_theory_impulse":
                # 主升浪必须具备强时效性（启动后10根K线内，避免追高末期）
                if days_ago > 10:
                    return None
                # 当前最新价格不能跌穿 MA20*0.96，否则视为破位回调
                last_c = float(sig_df.iloc[-1]["close"])
                c_vals = sig_df["close"].values
                ma20_last = float(MA(c_vals, min(20, len(c_vals)))[-1])
                if last_c < ma20_last * 0.96:
                    return None

            # 均线四边形加速专项时效与风控控制:
            if strategy_name == "ma_quadrilateral":
                if days_ago > max(22, lookback_bars):
                    return None
                # 1. 信号触发后若已经触发过离场/止损 (sell_signal)，则不可再作为有效标的推荐
                if trigger_loc < len(sig_df) - 1:
                    post_signals = sig_df.iloc[trigger_loc + 1:]
                    if "sell_signal" in post_signals.columns and post_signals["sell_signal"].any():
                        return None

                # 2. 当前最新价格与短中期均线动态监控
                last_c = float(sig_df.iloc[-1]["close"])
                c_vals = sig_df["close"].values
                ma5_last = float(MA(c_vals, min(5, len(c_vals)))[-1])
                ma10_last = float(MA(c_vals, min(10, len(c_vals)))[-1])
                ma20_last = float(MA(c_vals, min(20, len(c_vals)))[-1])

                # 跌破 MA20 趋势生命线直接淘汰
                if last_c < ma20_last * 0.98:
                    return None

                # 若距离信号已过去3天以上，短线已见顶走坏（MA5死叉MA10且收盘在MA10下方），淘汰避免追高或抄底接飞刀
                if days_ago >= 3:
                    if last_c < ma10_last and ma5_last < ma10_last:
                        return None

        # 优化：筛选结果的价格、涨跌幅、成交量和成交额统一显示为触发日当日的日线行情
        if eval_period == "DAY":
            day_df = sig_df
        else:
            day_df = _get_or_fetch_kline(sym, period="DAY", force_refresh=force_refresh)
            if day_df is None or len(day_df) == 0:
                day_df = sig_df

        day_last_bar = day_df.iloc[-1]
        last_bar = day_last_bar
        stock_name = get_stock_name(sym)

        close_price = round(float(day_last_bar["close"]), 2)
        raw_trigger_price = round(float(trigger_bar["close"]), 2)
        vol = int(day_last_bar.get("volume", 0))
        amt_wan = round(float(day_last_bar.get("amount", 0.0)) / 10000.0, 1)

        # 日线今日最新涨跌幅
        if len(day_df) >= 2:
            day_prev_close = float(day_df.iloc[-2]["close"])
            latest_change_pct = round((close_price - day_prev_close) / day_prev_close * 100.0, 2) if day_prev_close > 0 else 0.0
        else:
            latest_change_pct = 0.0

        signal_date = str(trigger_bar.get("datetime", ""))
        if " " in signal_date:
            signal_date = signal_date.split(" ")[0]
        elif len(signal_date) == 8 and signal_date.isdigit():
            signal_date = f"{signal_date[:4]}-{signal_date[4:6]}-{signal_date[6:]}"

        # ── 定位触发日当日的日K线 ──────────────────────────────────────────
        s_date_str = signal_date[:10] if signal_date else ""
        day_dt_strs = day_df["datetime"].astype(str)
        matched_day_indices = day_df.index[day_dt_strs.str.startswith(s_date_str)].tolist() if s_date_str else []

        if matched_day_indices:
            trigger_day_bar = day_df.loc[matched_day_indices[-1]]
            trigger_day_pos = day_df.index.get_loc(matched_day_indices[-1])
        elif days_ago == 0:
            trigger_day_bar = day_last_bar
            trigger_day_pos = len(day_df) - 1
        elif eval_period == "DAY" and 0 <= trigger_loc < len(day_df):
            trigger_day_bar = day_df.iloc[trigger_loc]
            trigger_day_pos = trigger_loc
        elif days_ago > 0 and days_ago < len(day_df):
            trigger_day_bar = day_df.iloc[-1 - days_ago]
            trigger_day_pos = len(day_df) - 1 - days_ago
        else:
            trigger_day_bar = trigger_bar
            trigger_day_pos = trigger_loc

        # 触发日当日价格 (日K线收盘价)
        trigger_day_close = round(float(trigger_day_bar.get("close", raw_trigger_price)), 2)

        # 触发日当日涨跌幅 (相对于触发日前一交易日收盘价)
        if trigger_day_pos > 0 and len(day_df) > trigger_day_pos:
            t_prev_close = float(day_df.iloc[trigger_day_pos - 1]["close"])
            trigger_day_change_pct = round((trigger_day_close - t_prev_close) / t_prev_close * 100.0, 2) if t_prev_close > 0 else 0.0
        elif "change_pct" in trigger_day_bar and pd.notna(trigger_day_bar["change_pct"]):
            trigger_day_change_pct = round(float(trigger_day_bar["change_pct"]), 2)
        elif trigger_loc > 0 and len(sig_df) > trigger_loc:
            sig_prev_close = float(sig_df.iloc[trigger_loc - 1]["close"])
            trigger_day_change_pct = round((raw_trigger_price - sig_prev_close) / sig_prev_close * 100.0, 2) if sig_prev_close > 0 else 0.0
        else:
            trigger_day_change_pct = 0.0

        # 触发日当日成交量与成交额
        trigger_day_vol = int(trigger_day_bar.get("volume", 0))
        trigger_day_amt = float(trigger_day_bar.get("amount", 0.0))
        trigger_day_amt_wan = round(trigger_day_amt / 10000.0, 1)

        # 自信号触发以来的涨跌幅 (以日线最新现价相对于触发价计算)
        since_signal_pct = round((close_price - trigger_day_close) / trigger_day_close * 100.0, 2) if trigger_day_close > 0 else 0.0

        p_clean = str(period).strip().upper()
        period_unit_map = {
            "30F_5F_1F": "根30分K",
            "DAY_30F_5F": "日",
            "WEEK_DAY_30F": "周",
            "MONTH_WEEK_DAY": "月",
            "30M": "根30分K",
            "60M": "根60分K",
            "120M": "根120分K",
            "DAY": "日",
            "WEEK": "周",
            "MONTH": "月",
            "SEASON": "季",
            "YEAR": "年",
        }
        period_name_map = {
            "30F_5F_1F": "30F 5F 1F",
            "DAY_30F_5F": "日 30F 5F",
            "WEEK_DAY_30F": "周 日 30F",
            "MONTH_WEEK_DAY": "月 周 日",
            "30M": "30分钟",
            "60M": "60分钟",
            "120M": "120分钟",
            "DAY": "日线",
            "WEEK": "周线",
            "MONTH": "月线",
            "SEASON": "季线",
            "YEAR": "年线",
        }
        if strategy_name == "chanlun_strategy" and cl_preset is not None:
            p_unit = period_unit_map.get(cl_preset["kline_period"], "期")
            p_name = cl_preset["label"]
        elif strategy_name == "chanlun_resonance":
            if res_mode == "SEASON_MONTH_WEEK":
                p_unit = "周"
                p_name = "周线"
            elif res_mode == "WEEK_DAY_30F":
                p_unit = "根"
                p_name = "30分钟"
            elif res_mode == "MONTH_WEEK_DAY":
                p_unit = "日"
                p_name = "日线"
            else:
                p_unit = "日"
                p_name = "全级别共振"
        elif strategy_name == "chanlun_dual_resonance":
            p_unit = "日"
            p_name = "二级共振"
        else:
            p_unit = period_unit_map.get(p_clean, "期")
            p_name = period_name_map.get(p_clean, p_clean)

        if strategy_name == "td_sequential":
            if cur_h_seq == 3:
                status_label = "今日高3序列" if p_clean == "DAY" else f"最新{p_name}高3"
            elif cur_h_seq == 9:
                status_label = "高9序列 (见顶警示)" if p_clean == "DAY" else f"{p_name}高9 (见顶警示)"
            elif cur_h_seq == 13:
                status_label = "高13序列 (极致反转)" if p_clean == "DAY" else f"{p_name}高13 (极致反转)"
            else:
                unit_text = f"{days_ago}日前启动" if p_clean == "DAY" else f"{days_ago}{p_unit}前启动"
                status_label = f"高{cur_h_seq}序列 ({unit_text})" if p_clean == "DAY" else f"{p_name}高{cur_h_seq}序列 ({unit_text})"
        elif strategy_name == "wave_theory_impulse":
            w_type = str(trigger_bar.get("wave_type") or "3浪确认")
            if days_ago == 0:
                status_label = f"今日{w_type}" if p_clean == "DAY" else f"最新{p_name}{w_type}"
            else:
                status_label = f"{days_ago}日前{w_type}" if p_clean == "DAY" else f"{days_ago}{p_unit}前{w_type}"
        elif strategy_name == "ma_quadrilateral":
            q_type = str(trigger_bar.get("quad_buy_type") or "闭合加速")
            if not q_type:
                q_type = "闭合加速"
            if days_ago == 0:
                status_label = f"今日四边形·{q_type}" if p_clean == "DAY" else f"最新{p_name}四边形·{q_type}"
            else:
                status_label = f"{days_ago}日前四边形·{q_type}" if p_clean == "DAY" else f"{days_ago}{p_unit}前四边形·{q_type}"
        elif strategy_name in ("chanlun_strategy", "chanlun_resonance", "chanlun_dual_resonance"):
            # ── 黄金分割0.382回调判定与醒目提醒 ────────────────────────────────
            # 缠论三类买点核心为突破中枢离开后回抽不跌破ZG。
            # 计算自突破最高点 H 回抽至低点 L 的回调幅度：
            # 回撤幅度 = (H - L) / H
            # 若回调不超过 0.382 (38.2%)，属于极强黄金分割支撑；若超过则提示回调比例与ZG支撑。
            fib_tag = ""
            is_fib_strong = False
            last_high_is_3buy = ("last_high" in locals() and isinstance(last_high, dict) and "3BUY" in str(last_high.get("type", "")).upper())
            is_3buy_point = (
                "3BUY" in str(m_type).upper() or
                "3买" in str(label) or
                "3买" in str(chan_tag) or
                ("3BUY" in str(target_buy or "").upper()) or
                (isinstance(cl_preset, dict) and "3BUY" in str(cl_preset.get("key", "")).upper()) or
                last_high_is_3buy
            )
            retrace_pct = None
            if is_3buy_point and trigger_day_close > 0:
                try:
                    if last_high_is_3buy and "3BUY" not in str(m_type).upper():
                        pullback_low = float(last_high.get("price", trigger_day_close))
                    else:
                        pullback_low = float(last_m.get("price", trigger_day_close))
                    if trigger_day_pos > 0 and len(day_df) > 0:
                        w_start = max(0, trigger_day_pos - 25)
                        h_slice = day_df.iloc[w_start:trigger_day_pos + 1]
                        high_peak = float(h_slice["high"].max())
                        if high_peak > pullback_low > 0:
                            retrace_ratio = (high_peak - pullback_low) / high_peak
                            retrace_pct = round(retrace_ratio * 100.0, 1)
                            if retrace_ratio <= 0.382:
                                is_fib_strong = True
                                fib_tag = f"★回调未超黄金分割0.382({retrace_pct}%<=38.2%)"
                            else:
                                fib_tag = f"回调{retrace_pct}%(中枢ZG支撑)"
                except Exception:
                    pass

            if fib_tag and chan_tag and fib_tag not in chan_tag:
                chan_tag = f"{chan_tag} · {fib_tag}"

            if days_ago == 0:
                status_label = f"最新{chan_tag}"
            else:
                status_label = f"{days_ago}{p_unit}前{chan_tag}"
        else:
            if days_ago == 0:
                status_label = "今日触发" if p_clean == "DAY" else f"最新{p_name}触发"
            else:
                status_label = f"{days_ago}日前触发" if p_clean == "DAY" else f"{days_ago}{p_unit}前触发"

        try:
            from easy_tdx.pattern_recognition import detect_patterns
            patterns = detect_patterns(sig_df)
        except Exception:
            patterns = ["震荡整理"]

        if strategy_name in ("chanlun_strategy", "chanlun_resonance", "chanlun_dual_resonance"):
            patterns = [chan_tag] + [p for p in patterns if "缠论" not in p and "买" not in p and "卖" not in p]
        elif strategy_name == "td_sequential":
            td_badge = f"高{cur_h_seq}序列" if cur_h_seq < 9 else (f"高{cur_h_seq}序列(见顶)" if cur_h_seq == 9 else f"高{cur_h_seq}序列")
            patterns = [td_badge] + [p for p in patterns if "TD" not in p and "序列" not in p]
        elif strategy_name == "wave_theory_impulse":
            w_type = str(trigger_bar.get("wave_type") or "3浪主升")
            w_rise = float(trigger_bar.get("wave1_rise") or 0.0)
            w_retrace = float(trigger_bar.get("wave2_retrace") or 0.0)
            if w_rise > 0 and w_retrace > 0:
                wave_badge = f"{w_type}(1浪+{w_rise}%/回踩{w_retrace}%)"
            else:
                wave_badge = f"{w_type}"
            patterns = [wave_badge] + [p for p in patterns if "浪" not in p]
        elif strategy_name == "ma_quadrilateral":
            q_type = str(trigger_bar.get("quad_buy_type") or "闭合加速")
            if not q_type:
                q_type = "闭合加速"
            q_score = float(trigger_bar.get("quad_regularity") or 0.0)
            q_bot = float(trigger_bar.get("quad_bottom_price") or 0.0)
            if q_bot > 0 and q_score > 0:
                quad_badge = f"四边形·{q_type}(底{q_bot}元/规则度{q_score:.0f}分)"
            elif q_score > 0:
                quad_badge = f"四边形·{q_type}(规则度{q_score:.0f}分)"
            else:
                quad_badge = f"四边形·{q_type}"
            patterns = [quad_badge] + [p for p in patterns if "四边形" not in p]

        pattern_status = " · ".join(patterns) if patterns else "震荡整理"

        # 计算历史触发日的形态特征
        if days_ago == 0:
            trigger_patterns = list(patterns)
        else:
            try:
                from easy_tdx.pattern_recognition import detect_patterns
                trigger_df = sig_df.iloc[:trigger_loc + 1]
                trigger_patterns = detect_patterns(trigger_df)
            except Exception:
                trigger_patterns = ["震荡整理"]

        if strategy_name in ("chanlun_strategy", "chanlun_resonance", "chanlun_dual_resonance"):
            if chan_tag not in trigger_patterns:
                trigger_patterns = [chan_tag] + [p for p in trigger_patterns if "缠论" not in p and "买" not in p and "卖" not in p]
        elif strategy_name == "td_sequential":
            if "高3序列" not in trigger_patterns:
                trigger_patterns = ["高3序列"] + [p for p in trigger_patterns if "TD" not in p and "序列" not in p]
        elif strategy_name == "wave_theory_impulse":
            w_type = str(trigger_bar.get("wave_type") or "3浪主升")
            w_rise = float(trigger_bar.get("wave1_rise") or 0.0)
            w_retrace = float(trigger_bar.get("wave2_retrace") or 0.0)
            if w_rise > 0 and w_retrace > 0:
                wave_badge = f"{w_type}(1浪+{w_rise}%/回踩{w_retrace}%)"
            else:
                wave_badge = f"{w_type}"
            trigger_patterns = [wave_badge] + [p for p in trigger_patterns if "浪" not in p]
        elif strategy_name == "ma_quadrilateral":
            q_type = str(trigger_bar.get("quad_buy_type") or "闭合加速")
            if not q_type:
                q_type = "闭合加速"
            q_score = float(trigger_bar.get("quad_regularity") or 0.0)
            q_bot = float(trigger_bar.get("quad_bottom_price") or 0.0)
            if q_bot > 0 and q_score > 0:
                t_badge = f"四边形·{q_type}(底{q_bot}元/规则度{q_score:.0f}分)"
            elif q_score > 0:
                t_badge = f"四边形·{q_type}(规则度{q_score:.0f}分)"
            else:
                t_badge = f"四边形·{q_type}"
            if t_badge not in trigger_patterns:
                trigger_patterns = [t_badge] + [p for p in trigger_patterns if "四边形" not in p]

        trigger_pattern_status = " · ".join(trigger_patterns) if trigger_patterns else "震荡整理"

        latest_date = str(last_bar.get("datetime", ""))
        if " " in latest_date:
            latest_date = latest_date.split(" ")[0]
        elif len(latest_date) == 8 and latest_date.isdigit():
            latest_date = f"{latest_date[:4]}-{latest_date[4:6]}-{latest_date[6:]}"

        # 构建统一形态特征全景描述 (包含当日涨幅、自触发涨幅、当日形态、触发日及触发形态)
        if days_ago == 0:
            pattern_full_desc = f"当日:{latest_change_pct:+.2f}% | 自触发:{since_signal_pct:+.2f}% | {pattern_status}"
        else:
            pattern_full_desc = f"当日:{latest_change_pct:+.2f}% | 自触发:{since_signal_pct:+.2f}% | {pattern_status} | 触发日:{signal_date}({days_ago}天前,形态:{trigger_pattern_status})"

        res_dict = {
            "symbol": sym,
            "code": sym,
            "name": stock_name,
            "display": f"{sym} {stock_name}",
            "strategy": st.display_name,
            "strategy_id": strategy_name,
            "period": p_clean,
            "period_name": p_name,
            # 统一展示为触发日当日的指标
            "price": trigger_day_close,
            "close": trigger_day_close,
            "trigger_price": trigger_day_close,
            "change_pct": trigger_day_change_pct,
            "pct": trigger_day_change_pct,
            "signal_change_pct": trigger_day_change_pct,
            "volume": trigger_day_vol,
            "amount_wan": trigger_day_amt_wan,
            "amount": trigger_day_amt,
            "patterns": trigger_patterns,
            "pattern_status": trigger_pattern_status,
            "status": trigger_pattern_status,
            "trigger_patterns": trigger_patterns,
            "trigger_pattern_status": trigger_pattern_status,
            "pattern_full_desc": pattern_full_desc,
            # 最新收盘与历史变动辅助信息
            "latest_price": close_price,
            "latest_change_pct": latest_change_pct,
            "latest_volume": vol,
            "latest_amount_wan": amt_wan,
            "latest_patterns": patterns,
            "latest_pattern_status": pattern_status,
            "since_signal_pct": since_signal_pct,
            "days_ago": days_ago,
            "trigger_days_ago": days_ago,
            "status_label": status_label,
            "signal_date": signal_date or "最新交易日",
            "trigger_date": signal_date or "最新交易日",
            "latest_date": latest_date or "最新收盘",
            "fib_tag": fib_tag if "fib_tag" in locals() else "",
            "is_fib_strong": is_fib_strong if "is_fib_strong" in locals() else False,
            "fib_retrace_pct": retrace_pct if "retrace_pct" in locals() else None,
            "total_mv_yi": 0.0,
            "market_cap_yi": 0.0,
            "market_cap_str": "--",
            "industry_name": "--",
            "industry_code": "",
            "industry_category": "",
        }
        try:
            from .industry import get_stock_industry, find_industry
            ind_info = get_stock_industry(sym) or find_industry(sym)
            if ind_info:
                ind_n = ind_info.get("name", "--")
                ind_c = ind_info.get("code", "")
                cat_n = ind_info.get("category", "")
                is_idx = ind_info.get("is_index", False) or sym.startswith("88")
                if is_idx:
                    res_dict["name"] = ind_n
                    res_dict["display"] = f"{sym} {ind_n} [行业指数]"
                    res_dict["industry_name"] = cat_n or ind_n
                    res_dict["industry_code"] = ind_c
                    res_dict["industry_category"] = cat_n
                    res_dict["industry"] = cat_n or ind_n
                    res_dict["board_name"] = ind_n
                    res_dict["board_code"] = ind_c
                    res_dict["is_index"] = True
                else:
                    res_dict["industry_name"] = ind_n
                    res_dict["industry_code"] = ind_c
                    res_dict["industry_category"] = cat_n
                    res_dict["industry"] = ind_n
                    res_dict["board_name"] = ind_n
                    res_dict["board_code"] = ind_c
        except Exception:
            pass
        if strategy_name == "chanlun_resonance":
            if res_mode == "SEASON_MONTH_WEEK":
                res_dict["chan_periods"] = ["SEASON", "MONTH", "WEEK"]
                res_dict["high_period"] = "SEASON"
                res_dict["high_period_name"] = "季线"
                if target_buy == "2BUY":
                    res_dict["period_preset"] = "SEASON_MONTH_WEEK_2BUY"
                    res_dict["period_preset_label"] = "季月周共振 (周线 2买)"
                elif target_buy == "3BUY":
                    res_dict["period_preset"] = "SEASON_MONTH_WEEK_3BUY"
                    res_dict["period_preset_label"] = "季月周共振 (周线 3买)"
                else:
                    res_dict["period_preset"] = "SEASON_MONTH_WEEK"
                    res_dict["period_preset_label"] = "季月周共振 (周线 2买/3买)"
            elif res_mode == "WEEK_DAY_30F":
                res_dict["chan_periods"] = ["WEEK", "DAY", "30F"]
                res_dict["high_period"] = "WEEK"
                res_dict["high_period_name"] = "周线"
                if target_buy == "2BUY":
                    res_dict["period_preset"] = "WEEK_DAY_30F_2BUY"
                    res_dict["period_preset_label"] = "周日30F共振 (30F 2买)"
                elif target_buy == "3BUY":
                    res_dict["period_preset"] = "WEEK_DAY_30F_3BUY"
                    res_dict["period_preset_label"] = "周日30F共振 (30F 3买)"
                else:
                    res_dict["period_preset"] = "WEEK_DAY_30F"
                    res_dict["period_preset_label"] = "周日30F共振 (30F 2买/3买)"
            elif res_mode == "MONTH_WEEK_DAY":
                res_dict["chan_periods"] = ["MONTH", "WEEK", "DAY"]
                res_dict["high_period"] = "MONTH"
                res_dict["high_period_name"] = "月线"
                if target_buy == "2BUY":
                    res_dict["period_preset"] = "MONTH_WEEK_DAY_2BUY"
                    res_dict["period_preset_label"] = "月周日共振 (日线 2买)"
                elif target_buy == "3BUY":
                    res_dict["period_preset"] = "MONTH_WEEK_DAY_3BUY"
                    res_dict["period_preset_label"] = "月周日共振 (日线 3买)"
                else:
                    res_dict["period_preset"] = "MONTH_WEEK_DAY"
                    res_dict["period_preset_label"] = "月周日共振 (日线 2买/3买)"
            else:
                res_dict["chan_periods"] = ["MONTH", "WEEK", "DAY", "30F", "5F"]
                res_dict["high_period"] = "MONTH"
                res_dict["high_period_name"] = "全周期共振"
                res_dict["period_preset"] = "ALL_CASCADE"
                res_dict["period_preset_label"] = "月周日+周日30M+日30M5F全级别共振"
        elif strategy_name == "chanlun_dual_resonance":
            res_dict["chan_periods"] = ["WEEK", "DAY", "30F", "5F"]
            res_dict["high_period"] = "WEEK"
            res_dict["high_period_name"] = "二级共振"
            res_dict["period_preset"] = "DUAL_CASCADE"
            res_dict["period_preset_label"] = "周日30F(周线1买)+日30F5F(日线1买)+次级别2/3买"
        elif strategy_name == "chanlun_strategy" and cl_preset is not None:
            res_dict["chan_periods"] = cl_preset["periods"]
            res_dict["high_period"] = cl_preset["high_p"]
            res_dict["high_period_name"] = cl_preset["high_name"]
            res_dict["period_preset"] = cl_preset.get("key", "30F_5F_1F")
            res_dict["period_preset_label"] = cl_preset["label"]
        return res_dict
    except Exception as e:
        logger.debug(f"Strategy {strategy_name} scan error on {sym}: {e}")
        return None


def _scan_mainline_capital_chanlun(
    symbols: list[str] | None = None,
    universe: str = "all",
    period: str = "DAY",
    lookback_bars: int = 15,
    use_cache: bool = True,
    force_refresh: bool = False,
    progress_callback: Callable[[int, int, int, float], None] | None = None,
    stop_event: threading.Event | None = None,
) -> list[dict[str, Any]]:
    """四维确定性共振选股引擎：看主线(启动/主升强板块) -> 盯资金(1/3日主力净流入+成交额/MA250) -> 辨趋势(缠论结构/买点)。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import numpy as np
    from easy_tdx.market_overview import fetch_realtime_market_summary, fetch_board_members
    from easy_tdx.chanlun.analyser import ChanlunAnalyser

    p_clean = str(period or "DAY").strip().upper()
    is_custom = (symbols is not None and len(symbols) > 0)

    if not is_custom and use_cache and not force_refresh:
        cached = _load_cache("mainline_capital_chanlun", universe, period=p_clean, force_refresh=False, lookback_bars=lookback_bars)
        if cached is not None:
            if progress_callback:
                progress_callback(len(cached), max(1, len(cached)), len(cached), 100.0)
            return cached

    summary = fetch_realtime_market_summary()
    all_boards = (summary.get("concepts") or []) + (summary.get("industries") or [])
    # Prioritize surge / launch / high mainline_score boards, skip ebb boards
    ranked_boards = [
        b for b in all_boards
        if isinstance(b, dict)
        and b.get("code")
        and (b.get("lifecycle") or {}).get("stage") != "ebb"
    ]
    ranked_boards.sort(
        key=lambda x: (
            1 if (x.get("lifecycle") or {}).get("stage") in ("surge", "launch") else 0,
            float(x.get("mainline_score") or 0.0),
            float(x.get("net_inflow_yi") or 0.0),
        ),
        reverse=True,
    )
    top_boards = ranked_boards[:8]

    candidates: dict[str, dict[str, Any]] = {}
    if not is_custom:
        for b in top_boards:
            b_code = str(b.get("code", ""))
            b_name = str(b.get("name", ""))
            b_score = float(b.get("mainline_score") or 50.0)
            b_lc = b.get("lifecycle") or {"stage": "neutral", "label": "震荡轮动", "short_label": "轮动"}
            try:
                members = fetch_board_members(b_code, count=22) or []
            except Exception:
                members = []
            for m in members:
                code = str(m.get("code", "")).strip()
                name = str(m.get("name", "") or get_stock_name(code))
                if not code or "ST" in name.upper() or code.startswith(("8", "4", "92")):
                    continue
                m1 = float(m.get("main_net_amount") or 0.0)
                m3 = float(m.get("main_net_3d") or 0.0)
                m5 = float(m.get("main_net_5d") or 0.0)
                chg = float(m.get("change_pct") or 0.0)
                if (m1 <= 0 and m3 <= 0) or chg < -4.5 or chg > 9.8:
                    continue
                prev = candidates.get(code)
                if prev is None or b_score > prev["board_mainline_score"]:
                    candidates[code] = {
                        "code": code,
                        "name": name,
                        "price": float(m.get("price") or 0.0),
                        "change_pct": chg,
                        "amount_yi": float(m.get("amount_yi") or 0.0),
                        "total_mv_yi": float(m.get("total_mv_yi") or 0.0),
                        "main_net_amount": m1,
                        "main_net_3d": m3,
                        "main_net_5d": m5,
                        "inflow_1d_str": m.get("inflow_1d_str", "0万"),
                        "inflow_3d_str": m.get("inflow_3d_str", "0万"),
                        "inflow_5d_str": m.get("inflow_5d_str", "0万"),
                        "vol": int(m.get("vol") or 0),
                        "board_code": b_code,
                        "board_name": b_name,
                        "board_mainline_score": b_score,
                        "board_lifecycle": b_lc,
                    }

    # If custom symbols or empty board pool, fallback to symbols
    if is_custom or not candidates:
        sym_list = symbols if is_custom else get_universe_symbols(universe, force_refresh=force_refresh)[:100]
        for sym in sym_list:
            c = str(sym).strip().upper().replace("SH", "").replace("SZ", "").replace("BJ", "")
            candidates[c] = {
                "code": c,
                "name": get_stock_name(c),
                "price": 0.0,
                "change_pct": 0.0,
                "amount_yi": 0.0,
                "total_mv_yi": 0.0,
                "main_net_amount": 0.0,
                "main_net_3d": 0.0,
                "main_net_5d": 0.0,
                "inflow_1d_str": "--",
                "inflow_3d_str": "--",
                "inflow_5d_str": "--",
                "vol": 0,
                "board_code": "",
                "board_name": "--",
                "board_mainline_score": 55.0,
                "board_lifecycle": {"stage": "neutral", "label": "震荡轮动", "short_label": "轮动"},
            }

    cand_list = list(candidates.values())
    total_count = len(cand_list)
    if total_count == 0:
        if progress_callback:
            progress_callback(0, 0, 0, 100.0)
        return []

    def _eval_one(item: dict[str, Any]) -> dict[str, Any] | None:
        code = item["code"]
        try:
            df = fetch_security_kline(code, category="day", count=260, force_refresh=force_refresh)
            if df is None or len(df) < 30:
                return None
            closes = df["close"].astype(float).values
            amts = df["amount"].astype(float).values if "amount" in df.columns else df["volume"].astype(float).values * closes
            latest_close = float(closes[-1])
            prev_close = float(closes[-2]) if len(closes) >= 2 else latest_close
            chg_pct = item["change_pct"] if item["price"] > 0 else (
                round((latest_close - prev_close) / prev_close * 100.0, 2) if prev_close > 0 else 0.0
            )
            ma20_arr = MA(closes, 20)
            ma20_val = float(ma20_arr[-1]) if not np.isnan(ma20_arr[-1]) else latest_close
            win_amt = min(250, len(amts))
            amt_ma250 = float(np.mean(amts[-win_amt:])) if win_amt > 0 else 0.0
            amt_ratio = round(float(amts[-1] / amt_ma250), 2) if amt_ma250 > 0 else 1.0

            analyser = ChanlunAnalyser(frequency="DAILY")
            cl_res = analyser.process_klines(df)
            mmds = getattr(cl_res, "mmds", None) or []
            n_bars = len(df)

            recent_buy = None
            recent_buy_idx = -1
            days_ago = 999
            has_recent_sell = False
            for mmd in reversed(mmds):
                bi = getattr(mmd, "bi", None)
                if bi is None or not getattr(bi, "end", None):
                    continue
                k_obj = getattr(bi.end, "k", None)
                idx = int(getattr(k_obj, "k_index", -1)) if k_obj is not None else -1
                if idx < 0 or idx >= n_bars:
                    continue
                m_type = str(getattr(getattr(mmd, "mmd_type", None), "value", "")).lower()
                gap = n_bars - 1 - idx
                if "sell" in m_type and gap <= 3:
                    has_recent_sell = True
                elif "buy" in m_type and recent_buy is None and gap <= max(15, lookback_bars):
                    recent_buy = mmd
                    recent_buy_idx = idx
                    days_ago = gap

            if has_recent_sell:
                return None

            bis = getattr(cl_res, "bis", None) or []
            last_bi_dir = str(getattr(getattr(bis[-1], "direction", None), "value", "")).lower() if bis else ""
            above_ma20 = latest_close >= ma20_val * 0.985

            if recent_buy is None and not (above_ma20 and last_bi_dir == "up"):
                return None

            # 4D Certainty Score (0-100)
            b_score = float(item["board_mainline_score"])
            b_stage = str((item["board_lifecycle"] or {}).get("stage", "neutral"))
            s_mainline = min(30.0, b_score * 0.28 + (6.0 if b_stage == "surge" else (4.0 if b_stage == "launch" else 0.0)))

            m1 = float(item["main_net_amount"])
            m3 = float(item["main_net_3d"])
            m5 = float(item["main_net_5d"])
            s_capital = (10.0 if m1 > 0 else 0.0) + (8.0 if m3 > 0 else 0.0) + (4.0 if m5 > 0 else 0.0)
            s_capital += (8.0 if amt_ratio >= 1.1 else (5.0 if amt_ratio >= 0.9 else 0.0))

            if recent_buy is not None:
                b_type = str(getattr(getattr(recent_buy, "mmd_type", None), "value", "2buy")).upper()
                s_trend = 25.0 if ("3BUY" in b_type or "2BUY" in b_type) else 20.0
                sig_label = f"资金确认·日线{b_type}"
                trig_idx = recent_buy_idx
                trig_dt = str(df["datetime"].iloc[trig_idx])[:10]
                trig_price = float(closes[trig_idx])
                since_chg = round((latest_close - trig_price) / trig_price * 100.0, 2) if trig_price > 0 else 0.0
            else:
                s_trend = 16.0
                sig_label = "主线多头·回踩承接"
                days_ago = 0
                trig_dt = str(df["datetime"].iloc[-1])[:10]
                trig_price = latest_close
                since_chg = 0.0

            s_entry = 15.0 if (-2.0 <= chg_pct <= 6.5) else (8.0 if chg_pct < 9.5 else 3.0)
            certainty_score = round(min(100.0, s_mainline + s_capital + s_trend + s_entry), 1)
            if certainty_score < 56.0:
                return None

            lc_short = (item["board_lifecycle"] or {}).get("short_label", "轮动")
            pat_desc = (
                f"四维分{certainty_score:.0f} | 主线:{item['board_name']}({lc_short}) | "
                f"量比MA250:{amt_ratio:.2f}x | 主力1日:{item['inflow_1d_str']}/3日:{item['inflow_3d_str']} | {sig_label}"
            )
            return {
                "code": code,
                "symbol": code,
                "name": item["name"],
                "price": round(latest_close, 2),
                "change_pct": round(chg_pct, 2),
                "latest_change_pct": round(chg_pct, 2),
                "since_signal_pct": since_chg,
                "volume": item["vol"] or int(df["volume"].iloc[-1]),
                "amount_yi": item["amount_yi"] or round(float(amts[-1]) / 1e8, 2),
                "total_mv_yi": item["total_mv_yi"],
                "market_cap_yi": item["total_mv_yi"],
                "market_cap_str": f"{item['total_mv_yi']:.1f}亿" if item["total_mv_yi"] > 0 else "--",
                "signal_date": trig_dt,
                "trigger_date": trig_dt,
                "days_ago": days_ago,
                "status_label": sig_label,
                "pattern_status": f"🔥四维{certainty_score:.0f}分 · {sig_label}",
                "latest_pattern_status": f"量比MA250 {amt_ratio:.2f}x",
                "pattern_full_desc": pat_desc,
                "patterns": [f"四维{certainty_score:.0f}分", sig_label, f"{item['board_name']}({lc_short})"],
                "board_code": item["board_code"],
                "board_name": item["board_name"],
                "industry": item["board_name"],
                "main_net_amount": m1,
                "main_net_3d": m3,
                "main_net_5d": m5,
                "inflow_1d_str": item["inflow_1d_str"],
                "inflow_3d_str": item["inflow_3d_str"],
                "inflow_5d_str": item["inflow_5d_str"],
                "flow_1d_str": item["inflow_1d_str"],
                "flow_3d_str": item["inflow_3d_str"],
                "flow_5d_str": item["inflow_5d_str"],
                "certainty_score": certainty_score,
                "amt_ratio_ma250": amt_ratio,
                "lifecycle_label": (item["board_lifecycle"] or {}).get("label", "震荡轮动"),
                "strategy": "mainline_capital_chanlun",
                "period": p_clean,
            }
        except Exception as e:
            logger.debug("mainline_capital_chanlun eval failed for %s: %s", code, e)
            return None

    matched: list[dict[str, Any]] = []
    processed = 0
    with ThreadPoolExecutor(max_workers=min(12, max(1, total_count))) as pool:
        futs = {pool.submit(_eval_one, item): item["code"] for item in cand_list}
        for fut in as_completed(futs):
            if stop_event is not None and stop_event.is_set():
                for f in futs:
                    f.cancel()
                break
            processed += 1
            try:
                r = fut.result()
                if r is not None:
                    matched.append(r)
            except Exception:
                pass
            if progress_callback and (processed == 1 or processed % 3 == 0 or processed == total_count):
                progress_callback(processed, total_count, len(matched), round(processed / total_count * 100.0, 1))

    matched.sort(key=lambda x: (-float(x.get("certainty_score") or 0.0), -float(x.get("main_net_amount") or 0.0)))
    if not is_custom and (stop_event is None or not stop_event.is_set()):
        _save_cache("mainline_capital_chanlun", universe, total_count, matched, period=p_clean)
    return matched


def scan_market_strategy(
    strategy_name: str, 
    symbols: list[str] | None = None,
    universe: str = "core",
    period: str = "DAY",
    lookback_bars: int = 22,
    use_cache: bool = True,
    force_refresh: bool = False,
    progress_callback: Callable[[int, int, int, float], None] | None = None,
    stop_event: threading.Event | None = None,
    max_workers: int | None = None
) -> list[dict[str, Any]]:
    """Scan market universe against strategy using real TDX historical bars with multi-threaded concurrency."""
    if not strategy_name or strategy_name.strip() in ("", "default"):
        strategy_name = "chanlun_resonance"

    if strategy_name == "mainline_capital_chanlun":
        return _scan_mainline_capital_chanlun(
            symbols=symbols,
            universe=universe,
            period=period,
            lookback_bars=lookback_bars,
            use_cache=use_cache,
            force_refresh=force_refresh,
            progress_callback=progress_callback,
            stop_event=stop_event,
        )

    if strategy_name == "chanlun_resonance" and (not period or period in ("DAY", "")):
        period = "MONTH_WEEK_DAY_3BUY"
    elif strategy_name == "chanlun_dual_resonance" and (not period or period in ("DAY", "")):
        period = "DUAL_CASCADE"
    elif strategy_name == "chanlun_strategy" and (not period or period in ("DAY", "", "ALL_CASCADE")):
        period = "DAY_30F_5F"

    st = get_strategy(strategy_name)
    
    if symbols is not None and universe == "core":
        universe = "custom"
    elif not symbols:
        symbols = get_universe_symbols(universe, force_refresh=force_refresh)
        
    total_count = len(symbols)
    is_custom_symbols = (universe == "custom")

    # 1. Check disk cache if symbols is not custom and not force_refresh
    if not is_custom_symbols and use_cache and not force_refresh:
        cached = _load_cache(strategy_name, universe, period=period, expected_total=total_count, force_refresh=force_refresh, lookback_bars=lookback_bars)
        if cached is not None:
            if progress_callback:
                progress_callback(total_count, total_count, len(cached), 100.0)
            enrich_stocks_with_inflows(cached)
            return cached

    matched: list[dict[str, Any]] = []

    # Dynamic thread pool sizing (if not explicitly specified)
    if max_workers is None or max_workers <= 0:
        if total_count <= 40:
            pool_workers = min(8, total_count)
        elif total_count <= 500:
            pool_workers = 16
        else:
            pool_workers = 32
    else:
        pool_workers = max(1, min(int(max_workers), 128))

    processed = 0
    with ThreadPoolExecutor(max_workers=pool_workers) as executor:
        futures = {
            executor.submit(_evaluate_stock_for_strategy, sym, strategy_name, st, lookback_bars, period, force_refresh): sym
            for sym in symbols
        }
        for fut in as_completed(futures):
            if stop_event is not None and stop_event.is_set():
                logger.info(f"Scan aborted by stop_event at {processed}/{total_count}")
                for f in futures:
                    f.cancel()
                break

            processed += 1
            try:
                res = fut.result()
                if res is not None:
                    matched.append(res)
            except Exception as e:
                logger.debug(f"Strategy eval worker exception: {e}")

            # Throttled progress callback
            if progress_callback and (processed == 1 or processed % 2 == 0 or processed == total_count):
                pct = round((processed / total_count) * 100.0, 1)
                progress_callback(processed, total_count, len(matched), pct)

    # Sort matches: most recent signals first (days_ago ascending), then by volume descending
    matched.sort(key=lambda x: (x.get("days_ago", 999), -x.get("volume", 0)))
    
    enrich_stocks_with_inflows(matched)

    # Save to disk cache if full universe scan completed without abortion
    if (stop_event is None or not stop_event.is_set()) and not is_custom_symbols:
        _save_cache(strategy_name, universe, total_count, matched, period=period)

    return matched
