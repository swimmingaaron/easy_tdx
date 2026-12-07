"""缠论多周期立体共振买卖点计算引擎与数据格式化模块。

支持周期：
    月线 (MONTH) | 周线 (WEEK) | 日线 (DAY) | 120F (120分钟) |
    60F (60分钟) | 30F (30分钟) | 15F (15分钟) | 5F (5分钟) | 1F (1分钟)

核心能力：
1. 三周期立体共振买卖点识别引擎 (ThreePeriodResonanceEngine)；
2. 大/中级别分型、笔、中枢向基准小级别的坐标精确对齐映射；
3. 支持历史截断回溯 (Backtracking / Replay)；
4. 格式化生成 ECharts / Web 前端图表所需的统一立体结构及各周期独立分屏结构。
"""

from __future__ import annotations

import bisect
import gc
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from concurrent.futures import ThreadPoolExecutor
import numpy as np
import math
import pandas as pd

from easy_tdx.chanlun.analyser import ChanlunAnalyser, ChanlunResult
from easy_tdx.chanlun.types import BI, FX, MMD, ZS, Direction, FXType, MMDType
from easy_tdx.chanlun.resample import convert_kline_frequency, can_resample_from
from easy_tdx.chanlun.kline_cache import get_global_kline_disk_cache, _STOCK_MAC_CACHE, _STOCK_MAC_LOCK
from easy_tdx.market_data import fetch_security_kline
from easy_tdx.stock_lookup import get_stock_name
from easy_tdx.MyTT import RSI, KDJ, EXPMA, MA, MACD


def _normalize_chanlun_symbol(code: str) -> str:
    """规范化缠论标的代码，严格保留上交所 00xxxx 指数的 .SH 后缀（如 000688.SH 科创50），避免与深市同名个股（如 000688 国城矿业）冲突。"""
    raw = str(code or "").strip().upper()
    if not raw:
        return "000001"
    is_sh = raw.startswith("SH") or raw.endswith(".SH") or raw.endswith("SH")
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return "000001"
    if digits == "999688":
        return "000688.SH"
    if is_sh and digits.startswith("00"):
        return f"{digits}.SH"
    return digits


def safe_float(val: Any, default: float | None = None) -> float | None:
    if val is None:
        return default
    try:
        fv = float(val)
        if math.isnan(fv) or math.isinf(fv):
            return default
        return round(fv, 2)
    except Exception:
        return default


def safe_float_list(arr: Any) -> list[float | None]:
    if arr is None:
        return []
    if isinstance(arr, np.ndarray):
        if arr.dtype.kind in ("f", "i", "u"):
            arr_clean = np.where(np.isfinite(arr), np.round(arr, 2), np.nan)
            return [None if np.isnan(x) else float(x) for x in arr_clean]
    return [safe_float(v) for v in arr]


def calculate_inflow_data(
    df: pd.DataFrame,
    clean_code: str | None = None,
    is_backtracking: bool = False,
    is_daily: bool = True,
) -> dict[str, list[float | None]]:
    """参考 K 线弹窗 (quotes.py) 算法计算逐根 K 线主力资金净流入及移动平均线，并在日线实时态用 Level-2 官方主力净流入校准。"""
    if df.empty or len(df) == 0:
        return {"net_inflow": [], "ma3": [], "ma5": [], "ma10": []}

    c = df["close"].values.astype(float)
    o = df["open"].values.astype(float)
    h = df["high"].values.astype(float)
    l = df["low"].values.astype(float)
    v = df["volume"].values.astype(float) if "volume" in df.columns else np.zeros(len(df), dtype=float)

    if "amount" in df.columns:
        amt_vals = df["amount"].values.astype(float)
        mask = np.isnan(amt_vals) | (amt_vals <= 0)
        amt_vals[mask] = (c * v)[mask]
    else:
        amt_vals = (c * v).astype(float)

    n_len = len(df)
    if n_len == 0:
        return {"net_inflow": [], "ma3": [], "ma5": [], "ma10": []}

    # 高性能 NumPy 向量化计算，极速替代逐根 Python 循环 (单次计算耗时从 100ms 降至 0.04ms)
    hl_diff = np.maximum(0.001, h - l)
    pre_c = np.empty_like(c)
    pre_c[0] = o[0]
    pre_c[1:] = c[:-1]
    body_r = (c - o) / hl_diff
    pos_r = (c - l) / hl_diff - 0.5
    chg_r = ((c / np.maximum(0.01, pre_c)) - 1.0) * 10.0
    flow_r = np.clip(body_r * 0.08 + pos_r * 0.06 + chg_r * 0.10, -0.20, 0.20)
    net_inflows = np.round(amt_vals * flow_r, 2)

    # 仅在非历史回溯且日线个股模式下，使用通达信 Level-2 官方主力净流入进行权威校准（指数跳过校准）
    is_index_code = bool(
        clean_code and (
            clean_code.upper().endswith(".SH")
            or clean_code.upper().startswith(("SH00", "88", "99", "399", "899"))
        )
    )
    if not is_backtracking and is_daily and clean_code and not is_index_code and n_len > 0:
        m1_real = 0.0
        m3_real = 0.0
        m5_real = 0.0
        try:
            now_q = time.time()
            with _STOCK_MAC_LOCK:
                if clean_code in _STOCK_MAC_CACHE:
                    ts_q, c_val = _STOCK_MAC_CACHE[clean_code]
                    if now_q - ts_q < 3600.0:
                        m1_real = float(c_val.get("main_net_amount") or 0.0)
                        m3_real = float(c_val.get("main_net_3d_amount") or 0.0)
                        m5_real = float(c_val.get("main_net_5d_amount") or 0.0)
        except Exception:
            pass

        if m1_real == 0.0 and m3_real == 0.0 and m5_real == 0.0:
            try:
                from easy_tdx.market_data import _get_or_create_mac_client
                from easy_tdx.codec.bitmap import FieldBit, PresetField
                mac = _get_or_create_mac_client()
                fields = (
                    PresetField.BASIC
                    + FieldBit.AMOUNT
                    + FieldBit.MAIN_NET_AMOUNT
                    + FieldBit.MAIN_NET_3D_AMOUNT
                    + FieldBit.MAIN_NET_5D_AMOUNT
                )
                mac_mkt = 1 if (clean_code.startswith(("5", "6", "9")) or clean_code.startswith("sh")) else 0
                df_q = mac.get_stock_quotes([(mac_mkt, clean_code)], fields=fields)
                if df_q is not None and not df_q.empty:
                    row_q = df_q.iloc[0]
                    m1_real = float(row_q.get("main_net_amount") or 0.0)
                    m3_real = float(row_q.get("main_net_3d_amount") or 0.0)
                    m5_real = float(row_q.get("main_net_5d_amount") or 0.0)
                    try:
                        with _STOCK_MAC_LOCK:
                            _STOCK_MAC_CACHE[clean_code] = (
                                time.time(),
                                {
                                    "main_net_amount": m1_real,
                                    "main_net_3d_amount": m3_real,
                                    "main_net_5d_amount": m5_real,
                                },
                            )
                    except Exception:
                        pass
            except Exception as e_calib:
                logging.getLogger("chanlun.resonance").debug("Level-2 inflow calib fetch failed: %s", e_calib)

        if m1_real != 0.0 or m3_real != 0.0 or m5_real != 0.0:
            net_inflows[-1] = round(m1_real, 2)

            # Calibrate 3-day window
            if n_len >= 3 and m3_real != 0.0:
                diff_3 = m3_real - m1_real
                w3_idx = [-2, -3]
                tot_a_3 = max(1.0, float(amt_vals[w3_idx[0]]) + float(amt_vals[w3_idx[1]]))
                sum_r_3 = float(net_inflows[w3_idx[0]]) + float(net_inflows[w3_idx[1]])
                for i in w3_idx:
                    w = float(amt_vals[i]) / tot_a_3
                    net_inflows[i] = round(w * diff_3 + (net_inflows[i] - w * sum_r_3), 2)

            # Calibrate 5-day window
            if n_len >= 5 and m5_real != 0.0:
                diff_5 = m5_real - (m3_real if m3_real != 0.0 else (m1_real * 3.0))
                w5_idx = [-4, -5]
                tot_a_5 = max(1.0, float(amt_vals[w5_idx[0]]) + float(amt_vals[w5_idx[1]]))
                sum_r_5 = float(net_inflows[w5_idx[0]]) + float(net_inflows[w5_idx[1]])
                for i in w5_idx:
                    w = float(amt_vals[i]) / tot_a_5
                    net_inflows[i] = round(w * diff_5 + (net_inflows[i] - w * sum_r_5), 2)

    inflow_ma3 = MA(net_inflows, 3)
    inflow_ma5 = MA(net_inflows, 5)
    inflow_ma10 = MA(net_inflows, 10)

    return {
        "net_inflow": [round(float(v_val), 2) for v_val in net_inflows],
        "ma3": safe_float_list(inflow_ma3),
        "ma5": safe_float_list(inflow_ma5),
        "ma10": safe_float_list(inflow_ma10),
    }


def build_merged_chart_data(
    low_res: ChanlunResult,
    base_df: pd.DataFrame,
    dates: list[str],
    high_bis: list[dict],
    high_zss: list[dict],
    mid_bis: list[dict],
    mid_zss: list[dict],
    mmd_marks: list[dict],
    res_marks: list[dict],
    clean_code: str | None = None,
    is_backtracking: bool = False,
    is_daily: bool = True,
    fractal_marks: list[dict] | None = None,
) -> dict[str, Any]:
    """严格按照缠论标准包含关系，构建合并后的 K 线图及关联的笔、中枢、买卖点、指标数据。"""
    cklines = getattr(low_res, "cklines", []) or []
    n_ck = len(cklines)
    n_base = len(base_df)

    if n_ck == 0 or n_base == 0:
        return {
            "dates": [],
            "candles": [],
            "volumes": [],
            "amounts": [],
            "high_bis": [],
            "high_zss": [],
            "mid_bis": [],
            "mid_zss": [],
            "low_bis": [],
            "low_zss": [],
            "fractal_marks": [],
            "mmd_marks": [],
            "res_marks": [],
            "macd": {"hist": [], "dif": [], "dea": [], "marks": []},
            "macd_marks": [],
            "macd_div_lines": [],
            "rsi": {"rsi6": [], "rsi12": [], "rsi24": []},
            "kdj": {"k": [], "d": [], "j": []},
            "expma": {"exp12": [], "exp50": []},
            "inflow": {"net_inflow": [], "ma3": [], "ma5": [], "ma10": []},
        }

    raw_to_ck_idx: dict[int, int] = {}
    date_to_ck_idx: dict[str, int] = {}
    ck_dates: list[str] = []
    ck_candles: list[list[float]] = []
    ck_volumes: list[list[Any]] = []
    ck_amounts: list[list[Any]] = []

    base_vols = base_df["volume"].values if "volume" in base_df.columns else np.zeros(n_base)
    base_amts = base_df["amount"].values if "amount" in base_df.columns else None
    base_closes = base_df["close"].values if "close" in base_df.columns else np.zeros(n_base)

    for ck_i, ck in enumerate(cklines):
        # 记录每根 raw kline 所属的 ck_i
        for k in ck.klines:
            raw_to_ck_idx[k.index] = ck_i
            if 0 <= k.index < len(dates):
                date_to_ck_idx[dates[k.index]] = ck_i

        # 确定该根合并 K 线的坐标日期 (取末根原始 K 线日期)
        last_k_idx = ck.klines[-1].index if ck.klines else ck.k_index
        if 0 <= last_k_idx < len(dates):
            d_str = dates[last_k_idx]
        else:
            d_str = low_res._fmt_dt(ck.date)
        ck_dates.append(d_str)

        # 按照缠论理论合并：基于缠论的 K 线只有最高和最低，没有上下影线
        # 向上实体：open=low, close=high（从最低填满到最高，上影线=0，下影线=0）
        # 向下实体：open=high, close=low（从最高填满到最低，上影线=0，下影线=0）
        c_low = round(float(ck.low), 2)
        c_high = round(float(ck.high), 2)
        is_up = (ck.direction == "up") if ck.direction else (ck.close >= ck.open)

        if is_up:
            ck_candles.append([c_low, c_high, c_low, c_high])
        else:
            ck_candles.append([c_high, c_low, c_low, c_high])

        # 成交量与成交额累加
        v_sum = sum(float(base_vols[k.index]) for k in ck.klines if k.index < len(base_vols))
        if base_amts is not None:
            a_sum = sum(
                float(base_amts[k.index])
                if pd.notna(base_amts[k.index]) and float(base_amts[k.index]) > 0
                else float(base_vols[k.index] * base_closes[k.index])
                for k in ck.klines
                if k.index < len(base_amts)
            )
        else:
            a_sum = v_sum * float(ck.close)

        is_up = 1 if ck.close >= ck.open else -1
        ck_volumes.append([ck_i, round(v_sum, 2), is_up])
        ck_amounts.append([ck_i, round(a_sum, 2), is_up])

    # 1. 当前基准级别的笔与中枢（严格依据包含合并后的 cklines 索引）
    ck_low_bis = [
        {
            "start": [ck_dates[bi.start.k.index], round(bi.start.val, 2)],
            "end": [ck_dates[bi.end.k.index], round(bi.end.val, 2)],
            "direction": bi.direction.value,
            "done": bi.is_done(),
        }
        for bi in low_res.bis
        if 0 <= bi.start.k.index < n_ck and 0 <= bi.end.k.index < n_ck
    ]

    ck_low_zss = [
        {
            "start_date": ck_dates[zs.start.k.index],
            "end_date": ck_dates[zs.end.k.index],
            "zg": round(zs.zg, 2),
            "zd": round(zs.zd, 2),
            "gg": round(zs.gg, 2),
            "dd": round(zs.dd, 2),
        }
        for zs in low_res.zss
        if zs.start and zs.end
        and 0 <= zs.start.k.index < n_ck
        and 0 <= zs.end.k.index < n_ck
    ]

    # 日期映射辅助函数：将 raw 日期映射为最匹配的 ck_date
    def map_raw_date_to_ck_date(d_val: str) -> str:
        if not ck_dates or not d_val:
            return d_val
        if d_val in date_to_ck_idx:
            return ck_dates[date_to_ck_idx[d_val]]
        idx = bisect.bisect_right(ck_dates, d_val) - 1
        idx = max(0, min(n_ck - 1, idx))
        return ck_dates[idx]

    # 2. 映射大级别与中级别笔到合并 K 线坐标系
    ck_high_bis = []
    for b in high_bis:
        s_date = map_raw_date_to_ck_date(b["start"][0])
        e_date = map_raw_date_to_ck_date(b["end"][0])
        ck_high_bis.append({
            "start": [s_date, b["start"][1]],
            "end": [e_date, b["end"][1]],
            "direction": b.get("direction", ""),
            "done": b.get("done", True),
        })

    ck_mid_bis = []
    for b in mid_bis:
        s_date = map_raw_date_to_ck_date(b["start"][0])
        e_date = map_raw_date_to_ck_date(b["end"][0])
        ck_mid_bis.append({
            "start": [s_date, b["start"][1]],
            "end": [e_date, b["end"][1]],
            "direction": b.get("direction", ""),
            "done": b.get("done", True),
        })

    # 3. 映射大级别与中级别中枢
    ck_high_zss = [
        {
            **zs,
            "start_date": map_raw_date_to_ck_date(zs["start_date"]),
            "end_date": map_raw_date_to_ck_date(zs["end_date"]),
        }
        for zs in high_zss
    ]

    ck_mid_zss = [
        {
            **zs,
            "start_date": map_raw_date_to_ck_date(zs["start_date"]),
            "end_date": map_raw_date_to_ck_date(zs["end_date"]),
        }
        for zs in mid_zss
    ]

    # 4. 买卖点与共振标记映射
    ck_mmd_marks = []
    for m in mmd_marks:
        raw_d = m.get("date") or (m.get("coord")[0] if m.get("coord") else "")
        ck_d = map_raw_date_to_ck_date(raw_d)
        m_copy = dict(m)
        m_copy["date"] = ck_d
        if "coord" in m_copy and len(m_copy["coord"]) == 2:
            m_copy["coord"] = [ck_d, m_copy["coord"][1]]
        ck_mmd_marks.append(m_copy)

    ck_res_marks = []
    for r in res_marks:
        raw_d = r.get("date") or (r.get("coord")[0] if r.get("coord") else "")
        ck_d = map_raw_date_to_ck_date(raw_d)
        r_copy = dict(r)
        r_copy["date"] = ck_d
        if "coord" in r_copy and len(r_copy["coord"]) == 2:
            r_copy["coord"] = [ck_d, r_copy["coord"][1]]
        ck_res_marks.append(r_copy)

    ck_fractal_marks = []
    if fractal_marks:
        for f in fractal_marks:
            raw_d = f.get("date") or (f.get("coord")[0] if f.get("coord") else "")
            ck_d = map_raw_date_to_ck_date(raw_d)
            f_copy = dict(f)
            f_copy["date"] = ck_d
            if "coord" in f_copy and len(f_copy["coord"]) == 2:
                f_copy["coord"] = [ck_d, f_copy["coord"][1]]
            ck_fractal_marks.append(f_copy)

    # 5. 副图技术指标重算（严格基于 cklines 数据序列）
    ck_c = np.array([ck.close for ck in cklines], dtype=float)
    ck_h = np.array([ck.high for ck in cklines], dtype=float)
    ck_l = np.array([ck.low for ck in cklines], dtype=float)

    dif_s, dea_s, hist_s = MACD(ck_c, 12, 26, 9)
    ck_macd_dif = [round(float(v), 3) if pd.notna(v) else 0.0 for v in dif_s]
    ck_macd_dea = [round(float(v), 3) if pd.notna(v) else 0.0 for v in dea_s]
    ck_macd_hist = [round(float(v), 3) for v in hist_s]

    r6 = RSI(ck_c, 6)
    r12 = RSI(ck_c, 12)
    r24 = RSI(ck_c, 24)
    ck_rsi = {
        "rsi6": safe_float_list(r6),
        "rsi12": safe_float_list(r12),
        "rsi24": safe_float_list(r24),
    }

    kv, dv, jv = KDJ(ck_c, ck_h, ck_l, 9, 3, 3)
    ck_kdj = {
        "k": safe_float_list(kv),
        "d": safe_float_list(dv),
        "j": safe_float_list(jv),
    }

    e12, e50 = EXPMA(ck_c, 12, 50)
    ck_expma = {
        "exp12": safe_float_list(e12),
        "exp50": safe_float_list(e50),
    }

    ck_df = pd.DataFrame({
        "close": ck_c,
        "open": [ck.open for ck in cklines],
        "high": ck_h,
        "low": ck_l,
        "volume": [v[1] for v in ck_volumes],
        "amount": [a[1] for a in ck_amounts],
    })
    ck_inflow = calculate_inflow_data(
        ck_df,
        clean_code=clean_code,
        is_backtracking=is_backtracking,
        is_daily=is_daily,
    )

    return {
        "dates": ck_dates,
        "candles": ck_candles,
        "volumes": ck_volumes,
        "amounts": ck_amounts,
        "high_bis": ck_high_bis,
        "high_zss": ck_high_zss,
        "mid_bis": ck_mid_bis,
        "mid_zss": ck_mid_zss,
        "low_bis": ck_low_bis,
        "low_zss": ck_low_zss,
        "mmd_marks": ck_mmd_marks,
        "fractal_marks": ck_fractal_marks,
        "res_marks": ck_res_marks,
        "macd": {
            "hist": ck_macd_hist,
            "dif": ck_macd_dif,
            "dea": ck_macd_dea,
            "marks": [],
        },
        "macd_marks": [],
        "macd_div_lines": [],
        "rsi": ck_rsi,
        "kdj": ck_kdj,
        "expma": ck_expma,
        "inflow": ck_inflow,
    }


logger = logging.getLogger("chanlun.resonance")

# 全量母数据集内存缓存池，供历史回溯与切片极速复用（彻底消除回溯时的网络请求）
# key: (clean_code, period) -> (cached_at: float, df: pd.DataFrame)
_RESONANCE_RAW_KLINE_CACHE: OrderedDict[tuple[str, str], tuple[float, pd.DataFrame]] = OrderedDict()
# 回溯态分析结果按根数预算限容 LRU 缓存池（防止 5F 自动播放高根数连续回溯撑爆内存）
# key: (clean_code, tuple(p_list), cutoff_str, requested_low_cnt, include_merged, include_levels) -> (bar_weight, result_dict)
_RESONANCE_BACKTRACK_ANALYSIS_CACHE: OrderedDict[tuple[Any, ...], tuple[int, dict[str, Any]]] = OrderedDict()
# 实时态分析结果智能缓存池，相同标的、周期、最新K线时点与收盘价时 0ms 瞬间返回
# key: (clean_code, tuple(p_list), base_cnt, latest_bar_time, latest_bar_close, include_merged, include_levels) -> (cached_at, bar_weight, result_dict)
_RESONANCE_REALTIME_ANALYSIS_CACHE: OrderedDict[tuple[Any, ...], tuple[float, int, dict[str, Any]]] = OrderedDict()
# 单周期 ChanlunResult 微型槽位缓存：按 (clean_code, period) 单槽位覆盖，5F 逐根回放时季/月/周/日/30F 0ms 复用，5F 自动覆写旧槽位零累积
_PERIOD_CHANLUN_RESULT_CACHE: OrderedDict[tuple[str, str], tuple[tuple[Any, ...], ChanlunResult]] = OrderedDict()
# 单窗口组装结果微型槽位缓存：按 (clean_code, tuple(p_triple), win_cnt) 单槽位覆盖，未变动的窗1/窗2/窗3 零分配直接复用
_WINDOW_ASSEMBLE_CACHE: OrderedDict[tuple[Any, ...], tuple[tuple[Any, ...], dict[str, Any]]] = OrderedDict()

_RESONANCE_CACHE_LOCK = threading.Lock()
_PERIOD_CHANLUN_RESULT_LOCK = threading.Lock()
_WINDOW_ASSEMBLE_LOCK = threading.Lock()
_GC_EVICT_LOCK = threading.Lock()
_GC_EVICT_COUNTER = 0

BACKTRACK_CACHE_TTL = 3600.0  # 回溯态母数据缓存有效期（1小时），确保沉浸式复盘期间 100% 内存切片
REALTIME_CACHE_TTL = 20.0     # 实时态短期缓存（20秒）

MAX_RAW_KLINE_ENTRIES = 120
MAX_BT_CACHE_ENTRIES = 24
MAX_BT_CACHE_BARS = 28000
MAX_RT_CACHE_ENTRIES = 24
MAX_RT_CACHE_BARS = 32000
MAX_QUAD_CACHE_ENTRIES = 10
MAX_QUAD_CACHE_BARS = 24000
MAX_PERIOD_RESULT_ENTRIES = 24
MAX_WINDOW_ASSEMBLE_ENTRIES = 16
MAX_WINDOW_ASSEMBLE_BARS = 20000


def _maybe_gc_after_evict(evicted_bars: int) -> None:
    """高根数回溯帧淘汰后节流触发周期性 GC，及时归还 ChanlunResult / 字典占用的内存。"""
    global _GC_EVICT_COUNTER
    if evicted_bars < 2000:
        return
    need_gc = False
    with _GC_EVICT_LOCK:
        _GC_EVICT_COUNTER += 1
        if _GC_EVICT_COUNTER >= 8:
            _GC_EVICT_COUNTER = 0
            need_gc = True
    if need_gc:
        gc.collect()


def _put_raw_kline_cache(key: tuple[str, str], ts: float, df: pd.DataFrame, force: bool = False) -> None:
    with _RESONANCE_CACHE_LOCK:
        prev_entry = _RESONANCE_RAW_KLINE_CACHE.get(key)
        if not prev_entry or len(df) >= len(prev_entry[1]) or force:
            _RESONANCE_RAW_KLINE_CACHE[key] = (ts, df)
            _RESONANCE_RAW_KLINE_CACHE.move_to_end(key)
            while len(_RESONANCE_RAW_KLINE_CACHE) > MAX_RAW_KLINE_ENTRIES:
                _RESONANCE_RAW_KLINE_CACHE.popitem(last=False)


def _df_signature(df: pd.DataFrame | None) -> tuple[Any, ...]:
    if df is None or df.empty:
        return (0, "", "", 0.0)
    n = len(df)
    dt_col = "datetime" if "datetime" in df.columns else ("date" if "date" in df.columns else None)
    first_dt = str(df[dt_col].iloc[0]) if dt_col else ""
    last_dt = str(df[dt_col].iloc[-1]) if dt_col else ""
    last_close = round(float(df["close"].iloc[-1]), 4) if "close" in df.columns else 0.0
    return (n, first_dt, last_dt, last_close)


def clear_resonance_kline_cache(code: str | None = None) -> None:
    """清理缠论多周期母数据缓存及回溯与实时结果缓存。"""
    clean = _normalize_chanlun_symbol(code) if code else None
    with _RESONANCE_CACHE_LOCK:
        if clean:
            for k in [k for k in _RESONANCE_RAW_KLINE_CACHE if k[0] == clean]:
                _RESONANCE_RAW_KLINE_CACHE.pop(k, None)
            for k in [k for k in _RESONANCE_BACKTRACK_ANALYSIS_CACHE if k[0] == clean]:
                _RESONANCE_BACKTRACK_ANALYSIS_CACHE.pop(k, None)
            for k in [k for k in _RESONANCE_REALTIME_ANALYSIS_CACHE if k[0] == clean]:
                _RESONANCE_REALTIME_ANALYSIS_CACHE.pop(k, None)
        else:
            _RESONANCE_RAW_KLINE_CACHE.clear()
            _RESONANCE_BACKTRACK_ANALYSIS_CACHE.clear()
            _RESONANCE_REALTIME_ANALYSIS_CACHE.clear()
    with _QUAD_RESONANCE_CACHE_LOCK:
        if clean:
            for k in [k for k in _QUAD_RESONANCE_CACHE if k[0] == clean]:
                _QUAD_RESONANCE_CACHE.pop(k, None)
        else:
            _QUAD_RESONANCE_CACHE.clear()
    with _PERIOD_CHANLUN_RESULT_LOCK:
        if clean:
            for k in [k for k in _PERIOD_CHANLUN_RESULT_CACHE if k[0] == clean]:
                _PERIOD_CHANLUN_RESULT_CACHE.pop(k, None)
        else:
            _PERIOD_CHANLUN_RESULT_CACHE.clear()
    with _WINDOW_ASSEMBLE_LOCK:
        if clean:
            for k in [k for k in _WINDOW_ASSEMBLE_CACHE if k[0] == clean]:
                _WINDOW_ASSEMBLE_CACHE.pop(k, None)
        else:
            _WINDOW_ASSEMBLE_CACHE.clear()


# ==============================================================================
# 1. 周期规范与定义
# ==============================================================================

PERIOD_SPECS: dict[str, dict[str, Any]] = {
    "SEASON": {
        "aliases": ["SEASON", "QUARTER", "QUARTERLY", "季线", "季", "Q"],
        "weight": 100,
        "market_cat": "SEASON",
        "chan_freq": "quarterly",
        "label": "季线 (SEASON)",
        "short_name": "季线",
        "date_fmt": "%Y-%m",
    },
    "MONTH": {
        "aliases": ["MONTH", "MONTHLY", "月线", "月", "M"],
        "weight": 90,
        "market_cat": "MONTH",
        "chan_freq": "monthly",
        "label": "月线 (MONTH)",
        "short_name": "月线",
        "date_fmt": "%Y-%m",
    },
    "WEEK": {
        "aliases": ["WEEK", "WEEKLY", "周线", "周", "W"],
        "weight": 80,
        "market_cat": "WEEK",
        "chan_freq": "weekly",
        "label": "周线 (WEEK)",
        "short_name": "周线",
        "date_fmt": "%Y-%m-%d",
    },
    "DAY": {
        "aliases": ["DAY", "DAILY", "日线", "日", "D"],
        "weight": 70,
        "market_cat": "DAY",
        "chan_freq": "daily",
        "label": "日线 (DAY)",
        "short_name": "日线",
        "date_fmt": "%Y-%m-%d",
    },
    "120F": {
        "aliases": ["120F", "120M", "120MIN", "120", "120分钟", "2H"],
        "weight": 60,
        "market_cat": "120M",
        "chan_freq": "120min",
        "label": "120分钟 (120F)",
        "short_name": "120F",
        "date_fmt": "%m-%d %H:%M",
    },
    "60F": {
        "aliases": ["60F", "60M", "60MIN", "60", "60分钟", "1H"],
        "weight": 50,
        "market_cat": "60M",
        "chan_freq": "60min",
        "label": "60分钟 (60F)",
        "short_name": "60F",
        "date_fmt": "%m-%d %H:%M",
    },
    "30F": {
        "aliases": ["30F", "30M", "30MIN", "30", "30分钟"],
        "weight": 40,
        "market_cat": "30M",
        "chan_freq": "30min",
        "label": "30分钟 (30F)",
        "short_name": "30F",
        "date_fmt": "%m-%d %H:%M",
    },
    "15F": {
        "aliases": ["15F", "15M", "15MIN", "15", "15分钟"],
        "weight": 30,
        "market_cat": "15M",
        "chan_freq": "15min",
        "label": "15分钟 (15F)",
        "short_name": "15F",
        "date_fmt": "%m-%d %H:%M",
    },
    "5F": {
        "aliases": ["5F", "5M", "5MIN", "5", "5分钟"],
        "weight": 20,
        "market_cat": "5M",
        "chan_freq": "5min",
        "label": "5分钟 (5F)",
        "short_name": "5F",
        "date_fmt": "%m-%d %H:%M",
    },
    "1F": {
        "aliases": ["1F", "1M", "1MIN", "1", "1分钟"],
        "weight": 10,
        "market_cat": "1M",
        "chan_freq": "1min",
        "label": "1分钟 (1F)",
        "short_name": "1F",
        "date_fmt": "%m-%d %H:%M",
    },
}


def normalize_period(user_input: str) -> str:
    """将用户输入的任意周期名（如 '周线', '30M', '30F'）规范化为标准键名。"""
    raw = str(user_input).strip().upper()
    for key, spec in PERIOD_SPECS.items():
        if raw in [a.upper() for a in spec["aliases"]]:
            return key
    raise ValueError(
        f"未知周期 '{user_input}'，可选周期包括: "
        f"{', '.join(PERIOD_SPECS.keys())}"
    )


def parse_three_periods(periods_input: list[str] | str | None) -> list[str]:
    """解析并校验周期。支持单周期 (返回 [P, P, P]) 或三周期 (按大到小排序返回)。"""
    if periods_input is None:
        return ["DAY", "30F", "5F"]

    if isinstance(periods_input, str):
        parts = [p.strip() for p in periods_input.replace("，", ",").split(",") if p.strip()]
    else:
        parts = [str(p).strip() for p in periods_input if str(p).strip()]

    if len(parts) == 1:
        p = normalize_period(parts[0])
        return [p, p, p]
    elif len(parts) == 3:
        normalized = [normalize_period(p) for p in parts]
        if len(set(normalized)) != 3:
            raise ValueError(f"选择的 3 个周期不能重复: {normalized}")
        return sorted(normalized, key=lambda k: PERIOD_SPECS[k]["weight"], reverse=True)
    else:
        raise ValueError(f"周期数必须为 1（单周期）或 3（三级联），当前输入了 {len(parts)} 个: {periods_input}")


def _to_dt(val: Any) -> datetime:
    """安全极速将任意时间格式 (str, pd.Timestamp, datetime) 转为 Python datetime。"""
    if isinstance(val, datetime):
        return val
    if isinstance(val, pd.Timestamp):
        return val.to_pydatetime()
    s = str(val).strip()
    n = len(s)
    if n >= 10 and s[4] == '-' and s[7] == '-':
        try:
            year = int(s[0:4])
            month = int(s[5:7])
            day = int(s[8:10])
            hour = int(s[11:13]) if n >= 13 and s[10] in (' ', 'T') else 0
            minute = int(s[14:16]) if n >= 16 and s[13] == ':' else 0
            second = int(s[17:19]) if n >= 19 and s[16] == ':' else 0
            return datetime(year, month, day, hour, minute, second)
        except Exception:
            pass
    try:
        return pd.to_datetime(s).to_pydatetime()
    except Exception:
        return datetime.now()


def _fmt_dt(val: Any, is_intraday: bool = False) -> str:
    """安全快速格式化日期。"""
    if isinstance(val, str):
        s = val.strip()
        if len(s) >= 10 and s[4] == '-' and s[7] == '-':
            return s[:16] if is_intraday else s[:10]
    dt = _to_dt(val)
    return dt.strftime("%Y-%m-%d %H:%M") if is_intraday else dt.strftime("%Y-%m-%d")


# ==============================================================================
# 2. 三周期立体共振买卖点引擎
# ==============================================================================


@dataclass
class PeriodState:
    """某一周期在特定时间戳下的走势状态。"""

    period: str
    bar_index: int
    bar_date: str
    price: float
    current_bi_direction: str  # "up" / "down" / "none"
    current_bi_start_val: float = 0.0
    current_bi_end_val: float = 0.0
    recent_mmd_type: str = ""
    recent_mmd_date: str = ""
    recent_mmd_bars_ago: int = 999
    is_bullish: bool = False
    is_bearish: bool = False
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "period": self.period,
            "period_label": PERIOD_SPECS.get(self.period, {}).get("short_name", self.period),
            "bar_index": self.bar_index,
            "bar_date": self.bar_date,
            "price": round(self.price, 2),
            "bi_direction": self.current_bi_direction,
            "recent_mmd": self.recent_mmd_type.upper() if self.recent_mmd_type else "",
            "recent_mmd_bars_ago": self.recent_mmd_bars_ago,
            "is_bullish": self.is_bullish,
            "is_bearish": self.is_bearish,
            "detail": self.detail,
        }


@dataclass
class ResonanceSignal:
    """三周期共振买卖点事件。"""

    timestamp: str  # 小级别触发时间
    price: float  # 小级别触发价格
    direction: str  # "BUY" 或 "SELL"
    grade: str  # "AAA" / "AA" / "A"
    pattern_name: str  # 共振形态名称
    high_period: str
    mid_period: str
    low_period: str
    high_state: PeriodState
    mid_state: PeriodState
    low_state: PeriodState
    low_bar_idx: int  # 小级别图上的 K 线索引
    mid_bar_idx: int
    high_bar_idx: int
    description: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "price": round(self.price, 2),
            "direction": self.direction,
            "grade": self.grade,
            "pattern_name": self.pattern_name,
            "high_period": self.high_period,
            "mid_period": self.mid_period,
            "low_period": self.low_period,
            "low_bar_idx": self.low_bar_idx,
            "high_state": self.high_state.to_dict(),
            "mid_state": self.mid_state.to_dict(),
            "low_state": self.low_state.to_dict(),
            "description": self.description,
        }


# 各周期有效买卖点回溯窗口（根数），根据 K 线时间粒度动态配置
# 原则：覆盖约 1~2 周的交易时间
_PERIOD_MMD_WINDOW: dict[str, int] = {
    "SEASON": 2,   # 季线：2根 ≈ 半年
    "MONTH": 3,    # 月线：3根 ≈ 一个季度
    "WEEK":  6,    # 周线：6根 ≈ 1.5个月
    "DAY":  20,    # 日线：20根 ≈ 1个月
    "120F": 40,   # 120分钟：40根 ≈ 1周
    "60F":  60,   # 60分钟：60根 ≈ 1.5周
    "30F": 80,    # 30分钟：80根 ≈ 2周
    "15F": 100,   # 15分钟：100根
    "5F":  150,   # 5分钟：150根 ≈ 3天
    "1F":  300,   # 1分钟：300根
}


class ThreePeriodResonanceEngine:
    """三周期缠论共振买卖点识别引擎。"""

    def __init__(
        self,
        high_period: str,
        mid_period: str,
        low_period: str,
        results: dict[str, ChanlunResult],
    ):
        self.p_high = high_period
        self.p_mid = mid_period
        self.p_low = low_period
        self.res_high = results[high_period]
        self.res_mid = results[mid_period]
        self.res_low = results[low_period]

        # 预先构建各周期时间戳索引与买卖点时间轴，加速状态检索到 O(log N)
        self._period_cache: dict[str, dict[str, Any]] = {}
        for p in (high_period, mid_period, low_period):
            res = results.get(p)
            if not res or not res.klines:
                self._period_cache[p] = {
                    "klines": [],
                    "k_dts": [],
                    "bis": [],
                    "bi_starts": [],
                    "mmd_entries": [],
                    "mmd_dts": [],
                    "is_intra": "min" in p.lower() or "f" in p.lower() or "m" in p.lower(),
                    "mmd_window": _PERIOD_MMD_WINDOW.get(p, 20),
                }
                continue

            k_dts = [_to_dt(k.date) for k in res.klines]
            bis = res.bis or []
            bi_starts = [bi.start.k.k_index for bi in bis]

            mmd_entries = []
            for mmd in (res.mmds or []):
                if mmd.bi:
                    mmd_entries.append((_to_dt(mmd.bi.end.k.date), mmd))
            mmd_entries.sort(key=lambda x: x[0])
            mmd_dts = [x[0] for x in mmd_entries]

            self._period_cache[p] = {
                "klines": res.klines,
                "k_dts": k_dts,
                "bis": bis,
                "bi_starts": bi_starts,
                "mmd_entries": mmd_entries,
                "mmd_dts": mmd_dts,
                "is_intra": "min" in p.lower() or "f" in p.lower() or "m" in p.lower(),
                "mmd_window": _PERIOD_MMD_WINDOW.get(p, 20),
            }

    def get_period_state_at(self, period: str, target_dt: Any) -> PeriodState:
        """评估指定周期在某一时间戳 target_dt 的多空状态。"""
        target_obj = _to_dt(target_dt)
        cache = self._period_cache.get(period)
        if not cache or not cache["klines"]:
            return PeriodState(period, -1, "", 0.0, "none")

        klines = cache["klines"]
        k_dts = cache["k_dts"]

        # 二分查找 target_obj 对应的最大 bar_idx (k_dts[i] <= target_obj)
        pos = bisect.bisect_right(k_dts, target_obj) - 1
        if pos < 0:
            bar_idx = 0
        else:
            bar_idx = min(pos, len(klines) - 1)

        cur_k = klines[bar_idx]
        is_intra = cache["is_intra"]
        cur_date_str = _fmt_dt(cur_k.date, is_intraday=is_intra)

        # 二分查找当前活跃笔 (bi.start.k.k_index <= bar_idx)
        active_bi = None
        bi_starts = cache["bi_starts"]
        if bi_starts:
            bi_pos = bisect.bisect_right(bi_starts, bar_idx) - 1
            if bi_pos >= 0:
                active_bi = cache["bis"][bi_pos]

        bi_dir = active_bi.direction.value if active_bi else "none"
        bi_s_val = active_bi.start.val if active_bi else 0.0
        bi_e_val = active_bi.end.val if active_bi else 0.0

        # 二分查找 target_obj 之前的最近买卖点
        mmd_dts = cache["mmd_dts"]
        last_mmd = None
        if mmd_dts:
            mmd_pos = bisect.bisect_right(mmd_dts, target_obj) - 1
            if mmd_pos >= 0:
                last_mmd = cache["mmd_entries"][mmd_pos][1]

        mmd_type = last_mmd.mmd_type.value if last_mmd else ""
        mmd_dt = (
            _fmt_dt(last_mmd.bi.end.k.date, is_intraday=is_intra)
            if last_mmd and last_mmd.bi
            else ""
        )
        bars_ago = (
            (bar_idx - last_mmd.bi.end.k.k_index)
            if last_mmd and last_mmd.bi
            else 999
        )

        # 动态有效买卖点回溯窗口（根据周期K线粒度自适应）
        mmd_window: int = cache.get("mmd_window", 20)

        is_bullish = False
        is_bearish = False
        detail_msg = []

        # 判断逻辑（优先级从高到低）：
        # 1. 近期有买点信号（在有效窗口内）→ 多头
        # 2. 近期有卖点信号（在有效窗口内）→ 空头
        # 3. 当前活跃笔方向（兜底）→ 仅作辅助参考
        #
        # 注意：买卖点信号优先于笔方向判断，
        # 因为笔方向只反映最近一笔走势，可能在大趋势下的回调中显示反向笔
        if mmd_type in ("1buy", "2buy", "3buy") and bars_ago <= mmd_window:
            is_bullish = True
            detail_msg.append(f"{mmd_type.upper()}确立({bars_ago}根前)")

        if mmd_type in ("1sell", "2sell", "3sell") and bars_ago <= mmd_window:
            is_bearish = True
            detail_msg.append(f"{mmd_type.upper()}确立({bars_ago}根前)")

        # 买卖点过期或无买卖点时，用笔方向兜底
        if not is_bullish and not is_bearish:
            if bi_dir == "up":
                is_bullish = True
                detail_msg.append("向上笔运行中（无近期信号）")
            elif bi_dir == "down":
                is_bearish = True
                detail_msg.append("向下笔运行中（无近期信号）")

        # 冲突时：买卖点信号优先于笔方向
        if is_bullish and is_bearish:
            # 优先取更近的买卖点；若距离相同则笔方向决定
            if mmd_type in ("1buy", "2buy", "3buy"):
                is_bearish = False
            elif mmd_type in ("1sell", "2sell", "3sell"):
                is_bullish = False
            elif bi_dir == "up":
                is_bearish = False
            else:
                is_bullish = False

        return PeriodState(
            period=period,
            bar_index=bar_idx,
            bar_date=cur_date_str,
            price=cur_k.close,
            current_bi_direction=bi_dir,
            current_bi_start_val=bi_s_val,
            current_bi_end_val=bi_e_val,
            recent_mmd_type=mmd_type,
            recent_mmd_date=mmd_dt,
            recent_mmd_bars_ago=bars_ago,
            is_bullish=is_bullish,
            is_bearish=is_bearish,
            detail="; ".join(detail_msg) if detail_msg else "无明显单边倾向",
        )

    def scan_resonances(self) -> list[ResonanceSignal]:
        """扫描在小级别上触发的三周期共振买卖点，并去重。

        去重规则：同一 K 线位置（bar_idx）同方向（BUY/SELL）只保留等级最高的信号。
        等级顺序：AAA > AA > A
        """
        raw_resonances: list[ResonanceSignal] = []
        low_res = self.res_low

        trigger_events = []
        for mmd in low_res.mmds:
            if not mmd.bi:
                continue
            trigger_events.append({
                "type": mmd.mmd_type.value,
                "dt": mmd.bi.end.k.date,
                "price": mmd.bi.end.val,
                "bar_idx": mmd.bi.end.k.k_index,
                "is_buy": "buy" in mmd.mmd_type.value,
                "msg": mmd.msg,
            })

        trigger_events = sorted(trigger_events, key=lambda x: _to_dt(x["dt"]))

        is_intra = (
            "min" in self.p_low.lower()
            or "f" in self.p_low.lower()
            or "m" in self.p_low.lower()
        )

        for ev in trigger_events:
            target_dt = ev["dt"]
            is_buy = ev["is_buy"]

            low_state = self.get_period_state_at(self.p_low, target_dt)
            mid_state = self.get_period_state_at(self.p_mid, target_dt)
            high_state = self.get_period_state_at(self.p_high, target_dt)

            if is_buy:
                if mid_state.is_bullish and high_state.is_bullish:
                    grade, name = self._classify_resonance(
                        "BUY", high_state, mid_state, ev["type"]
                    )
                    desc = (
                        f"【{name}】\n"
                        f"- {PERIOD_SPECS[self.p_high]['short_name']}(大): {high_state.detail}\n"
                        f"- {PERIOD_SPECS[self.p_mid]['short_name']}(中): {mid_state.detail}\n"
                        f"- {PERIOD_SPECS[self.p_low]['short_name']}(小): 触发 {ev['type'].upper()} ({ev['price']:.2f})"
                    )
                    raw_resonances.append(
                        ResonanceSignal(
                            timestamp=_fmt_dt(target_dt, is_intraday=is_intra),
                            price=ev["price"],
                            direction="BUY",
                            grade=grade,
                            pattern_name=name,
                            high_period=self.p_high,
                            mid_period=self.p_mid,
                            low_period=self.p_low,
                            high_state=high_state,
                            mid_state=mid_state,
                            low_state=low_state,
                            low_bar_idx=ev["bar_idx"],
                            mid_bar_idx=mid_state.bar_index,
                            high_bar_idx=high_state.bar_index,
                            description=desc,
                        )
                    )
            else:
                if mid_state.is_bearish and high_state.is_bearish:
                    grade, name = self._classify_resonance(
                        "SELL", high_state, mid_state, ev["type"]
                    )
                    desc = (
                        f"【{name}】\n"
                        f"- {PERIOD_SPECS[self.p_high]['short_name']}(大): {high_state.detail}\n"
                        f"- {PERIOD_SPECS[self.p_mid]['short_name']}(中): {mid_state.detail}\n"
                        f"- {PERIOD_SPECS[self.p_low]['short_name']}(小): 触发 {ev['type'].upper()} ({ev['price']:.2f})"
                    )
                    raw_resonances.append(
                        ResonanceSignal(
                            timestamp=_fmt_dt(target_dt, is_intraday=is_intra),
                            price=ev["price"],
                            direction="SELL",
                            grade=grade,
                            pattern_name=name,
                            high_period=self.p_high,
                            mid_period=self.p_mid,
                            low_period=self.p_low,
                            high_state=high_state,
                            mid_state=mid_state,
                            low_state=low_state,
                            low_bar_idx=ev["bar_idx"],
                            mid_bar_idx=mid_state.bar_index,
                            high_bar_idx=high_state.bar_index,
                            description=desc,
                        )
                    )

        # 去重：同 bar_idx + 同方向只保留等级最高的信号
        return _dedup_resonances(raw_resonances)

    def _classify_resonance(
        self,
        direction: str,
        high: PeriodState,
        mid: PeriodState,
        low_mmd: str,
    ) -> tuple[str, str]:
        p_names = f"{PERIOD_SPECS[self.p_high]['short_name']}·{PERIOD_SPECS[self.p_mid]['short_name']}·{PERIOD_SPECS[self.p_low]['short_name']}"

        if direction == "BUY":
            h_type = high.recent_mmd_type
            m_type = mid.recent_mmd_type
            if "1buy" in h_type and "1buy" in m_type and "1buy" in low_mmd:
                return "AAA", f"★ [{p_names}] 区间套·极值底背驰全共振"
            if "2buy" in h_type and "2buy" in m_type and "2buy" in low_mmd:
                return "AAA", f"★ [{p_names}] 全二买稳健主升共振"
            if "3buy" in h_type and "3buy" in m_type and "3buy" in low_mmd:
                return "AAA", f"★ [{p_names}] 全三买主升浪爆发共振"

            # 核心区间套模型：大/次级别处于底区，次级别/小级别2买二次确认 (稳健起涨)
            if "1buy" in h_type and "2buy" in low_mmd:
                return "AAA", f"★ [{p_names}] 区间套·次级别稳健二买确认"
            if "1buy" in m_type and "2buy" in low_mmd:
                return "AAA", f"★ [{p_names}] 区间套·次一买小二买共振"
            if ("1buy" in h_type or "1buy" in m_type) and "1buy" in low_mmd:
                return "AAA", f"★ [{p_names}] 区间套·极值底背驰共振点"

            if "3buy" in low_mmd:
                return "AA", f"★ [{p_names}] 三类买点中枢突破起爆"
            if "2buy" in low_mmd:
                return "AA", f"★ [{p_names}] 次级别稳健二买起跑"
            if "1buy" in low_mmd:
                return "AA", f"★ [{p_names}] 区间套极值底背驰拐点"

            return "A", f"★ [{p_names}] 多周期多头趋势共振买点"
        else:
            h_type = high.recent_mmd_type
            m_type = mid.recent_mmd_type
            if "1sell" in h_type and "1sell" in m_type and "1sell" in low_mmd:
                return "AAA", f"▼ [{p_names}] 区间套·极高顶背驰全共振"
            if "2sell" in h_type and "2sell" in m_type and "2sell" in low_mmd:
                return "AAA", f"▼ [{p_names}] 全二卖破位共振"
            if "3sell" in h_type and "3sell" in m_type and "3sell" in low_mmd:
                return "AAA", f"▼ [{p_names}] 全三卖破位下杀共振"

            # 核心区间套卖点：大级别1卖出顶，次级别/小级别2卖破位确认
            if "1sell" in h_type and "2sell" in low_mmd:
                return "AAA", f"▼ [{p_names}] 区间套·次级别清仓二卖破位"
            if "1sell" in m_type and "2sell" in low_mmd:
                return "AAA", f"▼ [{p_names}] 区间套·次一卖小二卖破位点"
            if ("1sell" in h_type or "1sell" in m_type) and "1sell" in low_mmd:
                return "AAA", f"▼ [{p_names}] 区间套·极高顶背驰共振点"

            if "1sell" in low_mmd:
                return "AA", f"▼ [{p_names}] 区间套极高顶背驰拐点"
            if "2sell" in low_mmd:
                return "AA", f"▼ [{p_names}] 次级别清仓二卖反弹不过"
            if "3sell" in low_mmd:
                return "AA", f"▼ [{p_names}] 三类卖点破位下杀共振"

            return "A", f"▼ [{p_names}] 多周期空头破位共振卖点"


# ==============================================================================
# 3. 跨级别笔与中枢向基准周期的对齐映射
# ==============================================================================


def _dedup_resonances(resonances: list[ResonanceSignal]) -> list[ResonanceSignal]:
    """去重共振信号：同 bar_idx + 同方向只保留等级最高的信号。

    等级顺序：AAA > AA > A
    """
    _grade_order = {"AAA": 3, "AA": 2, "A": 1}
    best: dict[tuple[int, str], ResonanceSignal] = {}
    for r in resonances:
        key = (r.low_bar_idx, r.direction)
        existing = best.get(key)
        if existing is None or _grade_order.get(r.grade, 0) > _grade_order.get(existing.grade, 0):
            best[key] = r
    return sorted(best.values(), key=lambda r: r.low_bar_idx)


def map_pivot_to_base(
    dt_val: Any,
    val: float,
    is_high: bool,
    period_key: str,
    base_df: pd.DataFrame,
    base_dts: pd.Series,
    base_dts_list: list[datetime] | None = None,
    fx_obj: Any = None,
) -> int:
    """将较高级别的笔分型端点精确映射到基准小周期的某根 K 线索引。
    
    对于同波段或包含处理合并后的极端高低点，智能定位到在基准周期上实际触及该极值价格的 K 线，
    使大级别、次级别、小级别的顶点或底点在视觉与数学坐标上精准落在同一根 K 线周期上。
    """
    p_dt = _to_dt(dt_val)
    n_bars = len(base_df)
    if n_bars == 0:
        return 0
    if p_dt < base_dts.iloc[0]:
        return -1
    if p_dt > base_dts.iloc[-1]:
        return n_bars - 1

    # 1. 如果提供了分型对象且其合并 K 线包含多根原始 K 线，优先定位到实际达到极值价格的原始 K 线时间
    anchor_dt = p_dt
    if fx_obj is not None and hasattr(fx_obj, "k") and hasattr(fx_obj.k, "klines") and fx_obj.k.klines:
        for raw_k in fx_obj.k.klines:
            raw_target = raw_k.high if is_high else raw_k.low
            if abs(raw_target - val) < 1e-4:
                anchor_dt = _to_dt(raw_k.date)
                break

    # 2. 根据周期类型确定基准周期的候选搜索时间窗口
    p_upper = period_key.upper()
    if p_upper in ("SEASON", "QUARTER", "QUARTERLY", "Q"):
        mask = (base_dts.dt.year == anchor_dt.year) & ((base_dts.dt.month - 1) // 3 == (anchor_dt.month - 1) // 3)
    elif p_upper in ("MONTH", "M"):
        mask = (base_dts.dt.year == anchor_dt.year) & (base_dts.dt.month == anchor_dt.month)
    elif p_upper in ("WEEK", "W"):
        w_start = (anchor_dt - pd.Timedelta(days=6)).date()
        w_end = (anchor_dt + pd.Timedelta(days=1)).date()
        mask = (base_dts.dt.date >= w_start) & (base_dts.dt.date <= w_end)
    elif p_upper in ("DAY", "D"):
        mask = base_dts.dt.date == anchor_dt.date()
    else:
        # 分钟周期 (如 120F, 60F, 30F, 15F, 5F, 1F)
        delta_m = 30
        if "120" in p_upper:
            delta_m = 120
        elif "60" in p_upper:
            delta_m = 60
        elif "30" in p_upper:
            delta_m = 30
        elif "15" in p_upper:
            delta_m = 15
        elif "5" in p_upper:
            delta_m = 5
        elif "1" in p_upper:
            delta_m = 1

        t_min = anchor_dt - pd.Timedelta(minutes=delta_m)
        t_max = anchor_dt + pd.Timedelta(seconds=59)
        mask = (base_dts >= t_min) & (base_dts <= t_max)

    if mask is not None:
        idxs = np.where(mask)[0]
        if len(idxs) > 0:
            target_col = "high" if is_high else "low"
            sub_vals = base_df[target_col].iloc[idxs].values
            diffs = np.abs(sub_vals - val)
            # 优先精确匹配极值价格（浮点容差 1e-3）
            if np.min(diffs) < 1e-3:
                match_positions = np.where(diffs < 1e-3)[0]
                return int(idxs[match_positions[0]])
            elif is_high:
                return int(idxs[np.argmax(sub_vals)])
            else:
                return int(idxs[np.argmin(sub_vals)])

    # 高速二分查找最邻近索引 (O(log N)) 作为保底
    if base_dts_list is not None and len(base_dts_list) == n_bars:
        pos = bisect.bisect_left(base_dts_list, anchor_dt)
        if pos == 0:
            return 0
        if pos >= n_bars:
            return n_bars - 1
        diff1 = abs((base_dts_list[pos - 1] - anchor_dt).total_seconds())
        diff2 = abs((base_dts_list[pos] - anchor_dt).total_seconds())
        return pos - 1 if diff1 <= diff2 else pos

    diffs = np.abs((base_dts - anchor_dt).dt.total_seconds().values)
    return int(np.argmin(diffs))




# ==============================================================================
# 4. 核心主函数：多周期立体分析与数据结构组织
# ==============================================================================


def _calc_backtrack_fetch_count(
    p_name: str,
    base_cnt: int,
    cutoff_dt: datetime | None,
    max_cap: int,
) -> int:
    """回溯模式下根据 cutoff_dt 距今天数估算需要向前多拉取的 K 线根数，确保覆盖截止日期并留足历史根数。"""
    if cutoff_dt is None:
        return min(base_cnt, max_cap)
    try:
        now_dt = datetime.now()
        c_dt = cutoff_dt.to_pydatetime() if hasattr(cutoff_dt, "to_pydatetime") else cutoff_dt
        if getattr(c_dt, "tzinfo", None) is not None:
            c_dt = c_dt.replace(tzinfo=None)
        gap_days = max(0, (now_dt - c_dt).days)
    except Exception:
        gap_days = 0
    if gap_days <= 0:
        return min(base_cnt, max_cap)

    gap_trade_days = int(gap_days * 0.72) + 5
    p_up = p_name.upper()
    if p_up in ("1F", "1M"):
        gap_bars = gap_trade_days * 240
    elif p_up in ("5F", "5M"):
        gap_bars = gap_trade_days * 48
    elif p_up in ("15F", "15M"):
        gap_bars = gap_trade_days * 16
    elif p_up in ("30F", "30M"):
        gap_bars = gap_trade_days * 8
    elif p_up in ("60F", "60M"):
        gap_bars = gap_trade_days * 4
    elif p_up in ("120F", "120M"):
        gap_bars = gap_trade_days * 2
    elif p_up in ("DAY", "D"):
        gap_bars = gap_trade_days
    elif p_up in ("WEEK", "W"):
        gap_bars = int(gap_days / 7) + 4
    elif p_up in ("MONTH", "M"):
        gap_bars = int(gap_days / 30) + 2
    else:
        gap_bars = int(gap_days / 90) + 2

    return min(max_cap, max(base_cnt, base_cnt + gap_bars))


def analyze_multi_period_resonance(
    code: str = "000001",
    periods: list[str] | str | None = None,
    count: int = 300,
    cutoff_date: str | None = None,
    force_refresh: bool = False,
    screener_mode: bool = False,
    precomputed_results: dict[str, ChanlunResult] | None = None,
    precomputed_dfs: dict[str, pd.DataFrame] | None = None,
    full_timeline_dfs: dict[str, pd.DataFrame] | None = None,
    include_merged: bool = True,
    include_levels: bool = True,
    cache_result: bool = True,
) -> dict[str, Any]:
    """执行三周期缠论立体共振分析，支持历史回溯与实时计算。

    Args:
        code: 证券代码（如 000001, 600519）
        periods: 3 个周期组合（如 ["DAY", "30F", "5F"] 或 "DAY,30F,5F"，默认 "DAY,30F,5F"）
        count: 基准最小周期 K 线根数（默认 300）
        cutoff_date: 回溯截止日期时间（若提供则只计算 <= 该时间的数据，模拟历史当下）
        force_refresh: 是否强制穿透缓存获取最新实时行情
        screener_mode: 选股极速模式（跳过图表与技术指标组装，专注于中枢与买卖点判定）
    """
    clean_code = _normalize_chanlun_symbol(code)

    p_list = parse_three_periods(periods)
    high_p, mid_p, low_p = p_list[0], p_list[1], p_list[2]
    stock_name = get_stock_name(clean_code) or "标的资产"
    board_name = "--"
    board_code = ""
    try:
        from easy_tdx.web.routers.quotes import _resolve_stock_board_info
        b_info = _resolve_stock_board_info(clean_code, clean_code)
        board_name = b_info.get("board_name") or "--"
        board_code = b_info.get("board_code") or ""
    except Exception:
        pass

    is_backtracking = bool(cutoff_date and str(cutoff_date).strip())
    cutoff_str = str(cutoff_date).strip() if is_backtracking else ""
    if is_backtracking:
        parsed_dt = _to_dt(cutoff_str)
        # 若只提供了日期部分 (例如 '2026-09-11' 或长度 <= 10，不包含具体时分秒)，
        # 表示回溯至该交易日全天（收盘态）。需将截断时点扩展至当天 23:59:59，
        # 避免分钟级子周期 (30F, 5F, 1F 等) 因 00:00:00 早于 09:30 开盘时间而被全部错误过滤。
        if len(cutoff_str) <= 10 or (" " not in cutoff_str and "T" not in cutoff_str):
            cutoff_dt = parsed_dt.replace(hour=23, minute=59, second=59)
        else:
            cutoff_dt = parsed_dt
    else:
        cutoff_dt = None
    now_ts = time.time()

    _MINUTE_PERIODS = ("5F", "5M", "1F", "1M", "15F", "15M", "30F", "30M", "60F", "60M", "120F", "120M")
    low_max_cap = 12000 if low_p in _MINUTE_PERIODS else (60 if low_p in ("SEASON", "QUARTER") else (120 if low_p == "MONTH" else (350 if low_p == "WEEK" else 3200)))
    requested_low_cnt = min(max(int(count or 400), 400), low_max_cap) if low_p not in ("SEASON", "QUARTER", "MONTH", "WEEK") else low_max_cap

    # 历史回溯极速缓存：必须纳入 requested_low_cnt / include_merged / include_levels
    backtrack_cache_key = (clean_code, tuple(p_list), cutoff_str, requested_low_cnt, include_merged, include_levels)
    if is_backtracking and not force_refresh and cache_result:
        with _RESONANCE_CACHE_LOCK:
            if backtrack_cache_key in _RESONANCE_BACKTRACK_ANALYSIS_CACHE:
                _RESONANCE_BACKTRACK_ANALYSIS_CACHE.move_to_end(backtrack_cache_key)
                logger.debug(
                    "回溯直接命中内存分析结果缓存: code=%s periods=%s cutoff=%s count=%s",
                    clean_code, p_list, cutoff_str, requested_low_cnt
                )
                return _RESONANCE_BACKTRACK_ANALYSIS_CACHE[backtrack_cache_key][1]

    # 4.1 请求 K 线基准根数（严格对齐周期特性深度规划）:
    # 季线 (SEASON): 最大拉取 60 根（覆盖约 15 年）；
    # 月线 (MONTH): 最大安全拉取 120 根（覆盖 10 年，既完全满足缠论大中枢构建，又彻底避开 2002 年远古减法负价区）；
    # 5F 分钟线 : 维持 12000 根（覆盖约 1 年历史大周期）； 30M 15F 1F 分钟线 : 维持 3000 根
    if screener_mode:
        req_counts = {
            high_p: 60 if high_p in ("SEASON", "QUARTER") else (120 if high_p == "MONTH" else (250 if high_p == "WEEK" else 500)),
            mid_p: 120 if mid_p == "MONTH" else (250 if mid_p == "WEEK" else 500),
            low_p: 250 if low_p == "WEEK" else 500,
        }
    else:
        req_counts = {
            high_p: 60 if high_p in ("SEASON", "QUARTER") else (120 if high_p == "MONTH" else (350 if high_p == "WEEK" else 800)),
            mid_p: 120 if mid_p == "MONTH" else (350 if mid_p == "WEEK" else 800),
            low_p: 350 if low_p == "WEEK" else 800,
        }
    is_single_period = (high_p == mid_p == low_p)
    # 5F / 30F / 15F / 1F 分钟线动态适配：由调用者传入的 count 驱动（支持缩放动态按需扩充，默认 800 根秒出）
    # 基准周期 (low_p) 严格由 count 驱动
    req_counts[low_p] = min(max(count, 800), 12000 if low_p in ("5F", "5M", "1F", "1M", "15F", "15M", "30F", "30M", "60F", "60M", "120F", "120M") else 3200)
    if not is_single_period:
        # 多周期立体共振组合（如 30F, 5F, 1F）：高/中级别仅需覆盖 low_p 时间跨度 + 缠论指标温和预热缓冲区
        low_cnt = req_counts[low_p]
        if low_p in ("1F", "1M"):
            cover_days = low_cnt / 240.0
        elif low_p in ("5F", "5M"):
            cover_days = low_cnt / 48.0
        elif low_p in ("15F", "15M"):
            cover_days = low_cnt / 16.0
        elif low_p in ("30F", "30M"):
            cover_days = low_cnt / 8.0
        elif low_p in ("60F", "60M"):
            cover_days = low_cnt / 4.0
        else:
            cover_days = float(low_cnt)

        for p in (mid_p, high_p):
            if p in ("5F", "5M"):
                p_needed = int(cover_days * 48 + 350)
                req_counts[p] = max(800, min(p_needed, 6000))
            elif p in ("15F", "15M"):
                p_needed = int(cover_days * 16 + 250)
                req_counts[p] = max(800, min(p_needed, 4000))
            elif p in ("30F", "30M"):
                p_needed = int(cover_days * 8 + 200)
                req_counts[p] = max(800, min(p_needed, 3000))
            elif p in ("60F", "60M", "120F", "120M"):
                p_needed = int(cover_days * 4 + 150)
                req_counts[p] = max(500, min(p_needed, 1500))
            elif p in ("DAY", "D"):
                p_needed = int(cover_days + 150)
                req_counts[p] = max(350, min(p_needed, 800))
            elif p in ("WEEK", "W"):
                req_counts[p] = 350
            elif p in ("MONTH", "M"):
                req_counts[p] = 120
            elif p in ("SEASON", "QUARTER"):
                req_counts[p] = 60

    # 回溯模式下强制禁用 force_refresh，彻底阻断向行情服务器重复更新 K 线
    effective_force_refresh = False if is_backtracking else force_refresh

    is_single_period = (high_p == mid_p == low_p)

    # 4.2 规划多周期加载（借鉴 chanlun-pro 低到高合成与并发拉取策略）：
    # 判断 mid_p / high_p 是否可由 low_p 重采样合成，避免冗余远程网络 I/O
    resample_plan: dict[str, str] = {}
    needed_fetch_periods: list[str] = [low_p]

    if not is_single_period:
        for p in (mid_p, high_p):
            if low_p in ("1F", "1M") and p in ("30F", "30M", "60F", "60M", "120F", "120M", "DAY"):
                if p not in needed_fetch_periods:
                    needed_fetch_periods.append(p)
            elif can_resample_from(low_p, p):
                resample_plan[p] = low_p
            elif p not in needed_fetch_periods:
                needed_fetch_periods.append(p)

    def _fetch_one_period(p_name: str) -> tuple[str, pd.DataFrame]:
        spec_item = PERIOD_SPECS[p_name]
        needed_cnt = req_counts[p_name]
        if p_name in ("SEASON", "QUARTER"):
            target_cnt = 60  # 季线最大拉取 60 根
            max_cap = 60
        elif p_name == "MONTH":
            target_cnt = 120  # 最大安全拉取 120 根
            max_cap = 120
        elif p_name == "WEEK":
            target_cnt = 350  # 安全拉取 350 根周线（覆盖约 7 年历史波段）
            max_cap = 350
        elif p_name == "DAY":
            target_cnt = 500 if screener_mode else min(max(needed_cnt, 800), 3200)
            max_cap = 3200
        elif p_name in ("5F", "5M", "1F", "1M"):
            # 5F / 1F 分钟线动态适配：由前端请求深度或缩放自适应驱动，默认 800 根极速秒出，缩放时按需放大，最大支持 12000 根
            target_cnt = min(max(needed_cnt, 800), 12000)
            max_cap = 12000
        elif p_name in ("30F", "30M", "15F", "15M", "60F", "60M", "120F", "120M"):
            target_cnt = min(max(needed_cnt, 800), 12000)
            max_cap = 12000
        else:
            target_cnt = max(needed_cnt, 800)
            max_cap = max(target_cnt, 3200)

        # 回溯模式下需按 cutoff_dt 距今天数自动增补向前拉取的根数，避免截断日期落在新近 800 根之外
        fetch_cnt = (
            _calc_backtrack_fetch_count(p_name, target_cnt, cutoff_dt, max_cap)
            if is_backtracking
            else target_cnt
        )

        # 1. 检查内存缓存（严格校验条数是否满足 fetch_cnt；回溯模式下保留完整缓存供 cutoff_dt 精确截断）
        if not effective_force_refresh:
            with _RESONANCE_CACHE_LOCK:
                if (clean_code, p_name) in _RESONANCE_RAW_KLINE_CACHE:
                    c_time, c_df = _RESONANCE_RAW_KLINE_CACHE[(clean_code, p_name)]
                    if c_df is not None and not c_df.empty:
                        is_full = bool(getattr(c_df, "attrs", {}).get("full_history", False))
                        if (len(c_df) >= fetch_cnt or is_full) and (is_backtracking or (now_ts - c_time < REALTIME_CACHE_TTL)):
                            if is_backtracking:
                                return p_name, c_df.copy()
                            ret_df = c_df.iloc[-target_cnt:].copy().reset_index(drop=True) if len(c_df) > target_cnt else c_df
                            return p_name, ret_df

        # 2. 检查本地磁盘持久化缓存（借鉴 chanlun-pro FileCacheDB，支持新股 full_history 容错）
        disk_cache = get_global_kline_disk_cache()
        cached_df = disk_cache.read_cached(clean_code, p_name)
        is_full_history = bool(getattr(cached_df, "attrs", {}).get("full_history", False))
        is_satisfied = (len(cached_df) >= fetch_cnt) or is_full_history if cached_df is not None else False

        if cached_df is not None and not cached_df.empty and is_satisfied and not effective_force_refresh:
            # 严格检查磁盘缓存是否已到达最新理论收盘状态（回溯模式若已有足够历史亦可直接复用）
            if disk_cache.is_up_to_date(cached_df, p_name):
                _put_raw_kline_cache((clean_code, p_name), now_ts, cached_df)
                if is_backtracking:
                    return p_name, cached_df.copy()
                ret_df = cached_df.iloc[-target_cnt:].copy().reset_index(drop=True) if len(cached_df) > target_cnt else cached_df
                return p_name, ret_df

            try:
                # 缓存存在但非最新（如盘中需要实时更新，或盘后首次访问时缓存仍停留在旧交易日）
                # 估算落后自然日天数，动态分配足够安全的增量条数，彻底防止分钟线断层
                dt_col = "date" if "date" in cached_df.columns else "datetime"
                last_dt_str = str(cached_df[dt_col].iloc[-1]).strip() if dt_col in cached_df.columns else ""
                lag_days = 1
                try:
                    last_d = datetime.date.fromisoformat(last_dt_str.split()[0].split("T")[0])
                    cur_d = datetime.datetime.now(_SH_TZ).date()
                    lag_days = max(1, (cur_d - last_d).days)
                except Exception:
                    pass

                p_upper = p_name.upper()
                if "1F" in p_upper:
                    delta_cnt = lag_days * 240 + 60
                elif "5F" in p_upper:
                    delta_cnt = lag_days * 48 + 48
                elif "15F" in p_upper:
                    delta_cnt = lag_days * 16 + 20
                elif "30F" in p_upper:
                    delta_cnt = lag_days * 8 + 16
                elif "60F" in p_upper:
                    delta_cnt = lag_days * 4 + 8
                else:
                    # 日线、周线、月线
                    delta_cnt = lag_days + 10

                delta_cnt = max(delta_cnt, 80)
                delta_cnt = min(delta_cnt, fetch_cnt)

                delta_df = fetch_security_kline(
                    clean_code,
                    category=spec_item["market_cat"],
                    count=delta_cnt,
                    force_refresh=True,
                )
                if delta_df is not None and not delta_df.empty:
                    merged = disk_cache.merge_and_update(clean_code, p_name, cached_df, delta_df)
                    _put_raw_kline_cache((clean_code, p_name), now_ts, merged)
                    if is_backtracking:
                        return p_name, merged.copy()
                    ret_df = merged.iloc[-target_cnt:].copy().reset_index(drop=True) if len(merged) > target_cnt else merged
                    return p_name, ret_df
                if is_backtracking:
                    return p_name, cached_df.copy()
                ret_df = cached_df.iloc[-target_cnt:].copy().reset_index(drop=True) if len(cached_df) > target_cnt else cached_df
                return p_name, ret_df
            except Exception as e:
                logger.debug("增量同步更新异常 %s %s: %s", clean_code, p_name, e)
                if is_backtracking:
                    return p_name, cached_df.copy()
                ret_df = cached_df.iloc[-target_cnt:].copy().reset_index(drop=True) if len(cached_df) > target_cnt else cached_df
                return p_name, ret_df

        # 3. 磁盘无缓存或数量不足，或 force_refresh：向 TDX 全量拉取
        df_fetched = fetch_security_kline(
            clean_code,
            category=spec_item["market_cat"],
            count=fetch_cnt,
            force_refresh=effective_force_refresh,
        )
        if df_fetched is None or df_fetched.empty:
            df_fetched = pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume", "amount"])
        else:
            # 新股容错：若返回条数未达到请求目标（如新股只有数百根），标记为已拉满全量历史，后续免除重复全量网络请求
            if len(df_fetched) < fetch_cnt and fetch_cnt >= 1000:
                df_fetched.attrs["full_history"] = True
            disk_cache.write_cached(clean_code, p_name, df_fetched)
            _put_raw_kline_cache((clean_code, p_name), now_ts, df_fetched, force=effective_force_refresh)

        return p_name, df_fetched

    # 4.3 真正获取数据（优先复用预先拉取的 raw_dfs，消除重复 I/O）
    raw_dfs: dict[str, pd.DataFrame] = {}
    if precomputed_dfs and all(p in precomputed_dfs for p in p_list):
        raw_dfs = {p: precomputed_dfs[p] for p in p_list}
    elif screener_mode or len(needed_fetch_periods) == 1:
        for p_name in needed_fetch_periods:
            _, df_res = _fetch_one_period(p_name)
            raw_dfs[p_name] = df_res
    else:
        with ThreadPoolExecutor(max_workers=min(len(needed_fetch_periods), 4)) as pool:
            futs = [pool.submit(_fetch_one_period, p_name) for p_name in needed_fetch_periods]
            for f in futs:
                p_name, df_res = f.result()
                raw_dfs[p_name] = df_res

    # 4.4 针对匹配周期执行毫秒级重采样合成（免去重复远程请求）
    if not (precomputed_dfs and all(p in precomputed_dfs for p in p_list)):
        for p_target, p_src in resample_plan.items():
            src_df = raw_dfs.get(p_src)
            spec_target = PERIOD_SPECS[p_target]
            if src_df is not None and not src_df.empty:
                raw_dfs[p_target] = convert_kline_frequency(src_df, spec_target["market_cat"])
            else:
                raw_dfs[p_target] = pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume", "amount"])

    # 获取完整可用时间跨度（由母数据全量序列提供，供前端滑块稳定自由导航）
    if full_timeline_dfs and low_p in full_timeline_dfs and not full_timeline_dfs[low_p].empty:
        base_full_df = full_timeline_dfs[low_p]
    else:
        base_full_df = raw_dfs[low_p]
    available_dates = (
        base_full_df["datetime"].astype(str).tolist()
        if not base_full_df.empty
        else []
    )
    min_date = available_dates[0] if available_dates else ""
    max_date = available_dates[-1] if available_dates else ""

    # 实时态瞬时分析结果缓存命中检查：校验标的代码、周期序列、请求深度及最新K线时点收盘价
    if not is_backtracking and not base_full_df.empty and not effective_force_refresh and cache_result:
        latest_dt_check = str(base_full_df["datetime"].iloc[-1])
        latest_close_check = round(float(base_full_df["close"].iloc[-1]), 2)
        base_cnt = len(base_full_df)
        rt_cache_key = (clean_code, tuple(p_list), base_cnt, latest_dt_check, latest_close_check, include_merged, include_levels)
        with _RESONANCE_CACHE_LOCK:
            if rt_cache_key in _RESONANCE_REALTIME_ANALYSIS_CACHE:
                cached_at, _w, cached_res = _RESONANCE_REALTIME_ANALYSIS_CACHE[rt_cache_key]
                if now_ts - cached_at < REALTIME_CACHE_TTL:
                    _RESONANCE_REALTIME_ANALYSIS_CACHE.move_to_end(rt_cache_key)
                    logger.debug("实时行情未变，直接命中分析结果缓存: %s", rt_cache_key)
                    return cached_res

    # 如果指定了 cutoff_date，进行历史无未来切除回溯
    has_precomputed = bool(precomputed_results and all(p in precomputed_results for p in p_list))
    dfs: dict[str, pd.DataFrame] = {}
    if is_backtracking and cutoff_dt is not None and not base_full_df.empty:
        for p in p_list:
            df_cur = raw_dfs[p]
            if not df_cur.empty and "datetime" in df_cur.columns:
                # 严格切除 > cutoff_dt 的未来数据，保证无未来函数
                dts = pd.to_datetime(df_cur["datetime"].astype(str))
                mask = dts <= cutoff_dt
                sub_df = df_cur[mask].copy().reset_index(drop=True)
                # 至少保留 15 根 K 线供缠论计算，避免历史过早导致全空
                if len(sub_df) < 15:
                    sub_df = df_cur.iloc[:min(len(df_cur), 30)].copy().reset_index(drop=True)
                # 非预计算单窗请求：按用户选定的 K 线根数裁剪基准周期，使切换 400/800/1600/3200/4800/9600/12000 精确生效
                if not has_precomputed and p == low_p and len(sub_df) > requested_low_cnt:
                    sub_df = sub_df.iloc[-requested_low_cnt:].copy().reset_index(drop=True)
                dfs[p] = sub_df
            else:
                dfs[p] = df_cur.copy()
    else:
        dfs = {k: v.copy() for k, v in raw_dfs.items()}

    # 并行缠论分析管道（优先复用外层已预计算好的结果，零重复 CPU 开销）
    results: dict[str, ChanlunResult] = {}
    if precomputed_results and all(p in precomputed_results for p in p_list):
        results = {p: precomputed_results[p] for p in p_list}
    elif is_single_period:
        ana_res = ChanlunAnalyser(code=clean_code, frequency=PERIOD_SPECS[low_p]["chan_freq"]).process_klines(dfs[low_p])
        for p in p_list:
            results[p] = ana_res
    elif screener_mode:
        for p in p_list:
            results[p] = ChanlunAnalyser(code=clean_code, frequency=PERIOD_SPECS[p]["chan_freq"]).process_klines(dfs[p])
    else:
        with ThreadPoolExecutor(max_workers=3) as pool:
            ana_futs = {
                p: pool.submit(
                    ChanlunAnalyser(code=clean_code, frequency=PERIOD_SPECS[p]["chan_freq"]).process_klines,
                    dfs[p]
                )
                for p in p_list
            }
            for p, f in ana_futs.items():
                results[p] = f.result()

    # 4.4B 依据缠论第三类买卖点定理执行次级别同一级别走势类型递归校验与重新标识：
    # 铁律：
    # 1. 周线：去周线以下次级别 (DAY, 30F, 5F, 1F) 中寻找，离开与回踩走势类型必须是同一级别；
    # 2. 日线：去日线以下次级别 (30F, 5F, 1F) 中寻找，必须是同一级别；
    # 3. 30F线：去 30F 以下次级别 (5F, 1F) 中寻找，必须是同一级别；
    # 4. 5F线：去 5F 以下次级别 (1F) 中寻找，必须是同一级别。
    from easy_tdx.chanlun.mmd import verify_third_mmd_by_sub_levels
    shared_sub_results = dict(results)
    shared_sub_dfs = dict(dfs)
    for p_key in p_list:
        p_res = results.get(p_key)
        if not p_res:
            continue
        verified_mmds = []
        for m in p_res.mmds:
            if m.mmd_type in (MMDType.BUY_3, MMDType.SELL_3):
                is_valid, conf_sub, detail_msg = verify_third_mmd_by_sub_levels(
                    clean_code,
                    p_key,
                    m,
                    p_res.bis,
                    sub_results=shared_sub_results,
                    sub_dfs=shared_sub_dfs,
                )
                if is_valid:
                    m.confirmed_sub_level = conf_sub
                    m.sub_confirm_detail = detail_msg
                    verified_mmds.append(m)
                else:
                    logger.debug(
                        "3买卖点未通过次级别检验被过滤: code=%s period=%s date=%s reason=%s",
                        clean_code, p_key, m.bi.end.k.date if m.bi else "", detail_msg
                    )
            else:
                verified_mmds.append(m)
        p_res.mmds = verified_mmds

    # 运行共振引擎（单周期无需共振识别）
    engine = ThreePeriodResonanceEngine(high_p, mid_p, low_p, results)
    resonances = [] if is_single_period else engine.scan_resonances()

    # 获取当前最新时点的多空态势
    base_df = dfs[low_p]
    latest_dt = base_df["datetime"].iloc[-1] if not base_df.empty else ""
    current_high_state = engine.get_period_state_at(high_p, latest_dt)
    current_mid_state = engine.get_period_state_at(mid_p, latest_dt)
    current_low_state = engine.get_period_state_at(low_p, latest_dt)

    # 选股极速模式：跳过前端图表渲染与副图计算，毫秒级快速提取多空态势与核心买卖点直接返回
    if screener_mode:
        mmd_marks = []
        for p_lvl, p_key in [("high", high_p), ("mid", mid_p), ("low", low_p)]:
            p_res = results.get(p_key)
            if p_res:
                for mmd in p_res.mmds:
                    if mmd.bi:
                        dt_str = str(mmd.bi.end.k.date)
                        m_type = mmd.mmd_type.value.upper()
                        is_buy = "BUY" in m_type
                        mmd_marks.append({
                            "coord": [dt_str, float(mmd.bi.end.val)],
                            "date": dt_str,
                            "price": round(float(mmd.bi.end.val), 2),
                            "type": m_type,
                            "level": p_lvl,
                            "label": m_type,
                            "is_buy": is_buy,
                            "msg": f"{p_key}: {mmd.msg}",
                        })
        return {
            "status": "success",
            "summary": {
                "high_state": current_high_state.to_dict() if hasattr(current_high_state, "to_dict") else current_high_state,
                "mid_state": current_mid_state.to_dict() if hasattr(current_mid_state, "to_dict") else current_mid_state,
                "low_state": current_low_state.to_dict() if hasattr(current_low_state, "to_dict") else current_low_state,
                "latest_date": str(latest_dt),
                "latest_price": float(base_df["close"].iloc[-1]) if not base_df.empty else 0.0,
            },
            "unified_chart": {
                "mmd_marks": mmd_marks,
            },
            "resonances": [r.to_dict() if hasattr(r, "to_dict") else r for r in resonances],
        }

    # 组装基准 K 线坐标轴与图表序列
    n_base = len(base_df)
    if n_base == 0:
        # 新股极端容错：若标的暂无任何基准 K 线，直接返回标准空结构
        return {
            "status": "success",
            "code": clean_code,
            "name": stock_name,
            "summary": {
                "high_state": current_high_state.to_dict() if hasattr(current_high_state, "to_dict") else current_high_state,
                "mid_state": current_mid_state.to_dict() if hasattr(current_mid_state, "to_dict") else current_mid_state,
                "low_state": current_low_state.to_dict() if hasattr(current_low_state, "to_dict") else current_low_state,
                "latest_date": str(latest_dt),
                "latest_price": 0.0,
            },
            "unified_chart": {
                "dates": [],
                "candles": [],
                "volumes": [],
                "amounts": [],
                "high_bis": [],
                "high_zss": [],
                "mid_bis": [],
                "mid_zss": [],
                "low_bis": [],
                "low_zss": [],
                "xds": [],
                "fractal_marks": [],
                "mmd_marks": [],
                "res_marks": [],
                "macd": {"hist": [], "dif": [], "dea": [], "marks": []},
            },
            "resonances": [],
            "levels_data": {},
            "backtrack_timeline": {
                "min_date": "",
                "max_date": "",
                "available_dates": [],
                "current_date": "",
                "total_bars": 0,
            },
        }

    dates = base_df["datetime"].astype(str).tolist()
    candles = base_df[["open", "close", "low", "high"]].values.tolist()
    vols = base_df["volume"].values
    closes_arr = base_df["close"].values
    opens_arr = base_df["open"].values
    volumes = [
        [i, float(vols[i]), 1 if closes_arr[i] >= opens_arr[i] else -1]
        for i in range(n_base)
    ]
    amts = base_df["amount"].values if "amount" in base_df.columns else None
    amounts = [
        [
            i,
            float(amts[i]) if (amts is not None and pd.notna(amts[i]) and float(amts[i]) > 0) else float(vols[i] * closes_arr[i]),
            1 if closes_arr[i] >= opens_arr[i] else -1,
        ]
        for i in range(n_base)
    ]
    base_dts = pd.to_datetime(base_df["datetime"].astype(str))
    base_dts_list = [t.to_pydatetime() for t in base_dts]

    # 1. 映射大级别笔与中枢 (单周期模式下跳过，稍后由单周期线段填充)
    high_bis = []
    high_zss = []
    if not is_single_period:
        high_res = results[high_p]
        prev_high_end_coord = None
        prev_high_end_idx = None
        for bi in high_res.bis:
            s_is_high = bi.start.fx_type == FXType.DING
            e_is_high = bi.end.fx_type == FXType.DING
            s_i = map_pivot_to_base(bi.start.k.date, bi.start.val, s_is_high, high_p, base_df, base_dts, base_dts_list, fx_obj=bi.start)
            e_i = map_pivot_to_base(bi.end.k.date, bi.end.val, e_is_high, high_p, base_df, base_dts, base_dts_list, fx_obj=bi.end)
            if s_i < 0 and e_i < 0:
                continue
            s_clamp = max(0, min(n_base - 1, s_i))
            e_clamp = max(0, min(n_base - 1, e_i))
            start_coord = prev_high_end_coord if prev_high_end_coord is not None else [dates[s_clamp], bi.start.val]
            start_idx = prev_high_end_idx if prev_high_end_idx is not None else s_clamp
            if e_clamp <= start_idx and start_idx < n_base - 1:
                e_clamp = start_idx + 1
            end_coord = [dates[e_clamp], bi.end.val]
            high_bis.append({
                "start": start_coord,
                "end": end_coord,
                "start_idx": start_idx,
                "end_idx": e_clamp,
                "direction": bi.direction.value,
            })
            prev_high_end_coord = end_coord
            prev_high_end_idx = e_clamp

        for zs in results[high_p].zss:
            if not zs.start or not zs.end:
                continue
            s_i = map_pivot_to_base(zs.start.k.date, zs.zd, False, high_p, base_df, base_dts, base_dts_list)
            e_i = map_pivot_to_base(zs.end.k.date, zs.zg, True, high_p, base_df, base_dts, base_dts_list)
            if e_i < 0 or s_i >= n_base:
                continue
            s_clamp = max(0, min(n_base - 1, s_i))
            e_clamp = max(0, min(n_base - 1, e_i))
            high_zss.append({
                "start_date": dates[s_clamp],
                "end_date": dates[e_clamp],
                "start_idx": s_clamp,
                "end_idx": e_clamp,
                "zg": round(zs.zg, 2),
                "zd": round(zs.zd, 2),
                "gg": round(zs.gg, 2),
                "dd": round(zs.dd, 2),
            })

    # 2. 映射中级别笔与中枢
    mid_bis = []
    mid_zss = []
    if not is_single_period:
        mid_res = results[mid_p]
        prev_mid_end_coord = None
        prev_mid_end_idx = None
        for bi in mid_res.bis:
            s_is_high = bi.start.fx_type == FXType.DING
            e_is_high = bi.end.fx_type == FXType.DING
            s_i = map_pivot_to_base(bi.start.k.date, bi.start.val, s_is_high, mid_p, base_df, base_dts, base_dts_list, fx_obj=bi.start)
            e_i = map_pivot_to_base(bi.end.k.date, bi.end.val, e_is_high, mid_p, base_df, base_dts, base_dts_list, fx_obj=bi.end)
            if s_i < 0 and e_i < 0:
                continue
            s_clamp = max(0, min(n_base - 1, s_i))
            e_clamp = max(0, min(n_base - 1, e_i))
            start_coord = prev_mid_end_coord if prev_mid_end_coord is not None else [dates[s_clamp], bi.start.val]
            start_idx = prev_mid_end_idx if prev_mid_end_idx is not None else s_clamp
            if e_clamp <= start_idx and start_idx < n_base - 1:
                e_clamp = start_idx + 1
            end_coord = [dates[e_clamp], bi.end.val]
            mid_bis.append({
                "start": start_coord,
                "end": end_coord,
                "start_idx": start_idx,
                "end_idx": e_clamp,
                "direction": bi.direction.value,
            })
            prev_mid_end_coord = end_coord
            prev_mid_end_idx = e_clamp

        for zs in results[mid_p].zss:
            if not zs.start or not zs.end:
                continue
            s_i = map_pivot_to_base(zs.start.k.date, zs.zd, False, mid_p, base_df, base_dts, base_dts_list)
            e_i = map_pivot_to_base(zs.end.k.date, zs.zg, True, mid_p, base_df, base_dts, base_dts_list)
            if e_i < 0 or s_i >= n_base:
                continue
            s_clamp = max(0, min(n_base - 1, s_i))
            e_clamp = max(0, min(n_base - 1, e_i))
            mid_zss.append({
                "start_date": dates[s_clamp],
                "end_date": dates[e_clamp],
                "start_idx": s_clamp,
                "end_idx": e_clamp,
                "zg": round(zs.zg, 2),
                "zd": round(zs.zd, 2),
                "gg": round(zs.gg, 2),
                "dd": round(zs.dd, 2),
            })

    # 3. 小级别（基准）笔与中枢
    low_res = results[low_p]
    low_bis = []
    prev_low_end_coord = None
    prev_low_end_idx = None
    for bi in low_res.bis:
        s_i = bi.start.k.k_index
        if hasattr(bi.start.k, "klines") and bi.start.k.klines:
            is_start_high = (bi.start.fx_type == FXType.DING)
            for raw_k in bi.start.k.klines:
                raw_target = raw_k.high if is_start_high else raw_k.low
                if abs(raw_target - bi.start.val) < 1e-4:
                    s_i = raw_k.index
                    break

        e_i = bi.end.k.k_index
        if hasattr(bi.end.k, "klines") and bi.end.k.klines:
            is_end_high = (bi.end.fx_type == FXType.DING)
            for raw_k in bi.end.k.klines:
                raw_target = raw_k.high if is_end_high else raw_k.low
                if abs(raw_target - bi.end.val) < 1e-4:
                    e_i = raw_k.index
                    break

        s_i = max(0, min(n_base - 1, s_i))
        e_i = max(0, min(n_base - 1, e_i))
        start_coord = prev_low_end_coord if prev_low_end_coord is not None else [dates[s_i], bi.start.val]
        start_idx = prev_low_end_idx if prev_low_end_idx is not None else s_i
        end_coord = [dates[e_i], bi.end.val]
        low_bis.append({
            "start": start_coord,
            "end": end_coord,
            "start_idx": start_idx,
            "end_idx": e_i,
            "direction": bi.direction.value,
        })
        prev_low_end_coord = end_coord
        prev_low_end_idx = e_i


    low_zss = []
    for zs in low_res.zss:
        if not zs.start or not zs.end:
            continue
        s_i = max(0, min(n_base - 1, zs.start.k.k_index))
        e_i = max(0, min(n_base - 1, zs.end.k.k_index))
        if e_i < s_i:
            continue
        low_zss.append({
            "start_date": dates[s_i],
            "end_date": dates[e_i],
            "start_idx": s_i,
            "end_idx": e_i,
            "zg": round(zs.zg, 2),
            "zd": round(zs.zd, 2),
            "gg": round(zs.gg, 2),
            "dd": round(zs.dd, 2),
        })

    # 4. 买卖点标记点 (多级别同图融合与区间套专业标识，攻克大周期买卖点滞后)
    mmd_marks = []
    low_short_name = PERIOD_SPECS.get(low_p, {}).get("short_name", low_p)
    mid_short_name = PERIOD_SPECS.get(mid_p, {}).get("short_name", mid_p)
    high_short_name = PERIOD_SPECS.get(high_p, {}).get("short_name", high_p)

    # 4.1 小级别/当前底图级别买卖点 (抓极值影线拐点与稳健二买确认，解决滞后核心)
    for mmd in low_res.mmds:
        if mmd.bi:
            k_idx = mmd.bi.end.k.k_index
            if hasattr(mmd.bi.end.k, "klines") and mmd.bi.end.k.klines:
                is_end_high = (mmd.bi.end.fx_type == FXType.DING)
                for raw_k in mmd.bi.end.k.klines:
                    raw_target = raw_k.high if is_end_high else raw_k.low
                    if abs(raw_target - mmd.bi.end.val) < 1e-4:
                        k_idx = raw_k.index
                        break
            k_idx = max(0, min(n_base - 1, k_idx))
            is_buy = "buy" in mmd.mmd_type.value
            m_type = mmd.mmd_type.value.lower()

            if "1buy" in m_type:
                label_txt = f"[{low_short_name}]1买(极低)"
                short_label = f"[{low_short_name}]1买"
                category = "nested_1buy"
                trade_msg = f"【{low_short_name}区间套极值买点】底背驰极值拐点，抓相对最低价。严格以跌破分型底设止损（极小止损博高盈亏比）。"
            elif "2buy" in m_type:
                label_txt = f"[{low_short_name}]2买(稳健)"
                short_label = f"[{low_short_name}]2买"
                category = "steady_2buy"
                trade_msg = f"【{low_short_name}稳健买点】回踩不破前低起涨确认，避开大级别确认滞后，高胜率相对低吸点。"
            elif "3buy" in m_type:
                sub_tag = f"({mmd.confirmed_sub_level}确认)" if mmd.confirmed_sub_level else ""
                label_txt = f"[{low_short_name}]3买{sub_tag}"
                short_label = f"[{low_short_name}]3买{sub_tag}"
                category = "breakout_3buy"
                sub_detail = f" 【次级别验证】{mmd.sub_confirm_detail}" if mmd.sub_confirm_detail else ""
                trade_msg = f"【{low_short_name}中枢突破3买】次级别离开走势与回抽走势完成，低点不破中枢上沿ZG({mmd.zs.zg if mmd.zs else ''})，主升浪起跑点。{sub_detail}"
            elif "1sell" in m_type:
                label_txt = f"[{low_short_name}]1卖(极高)"
                short_label = f"[{low_short_name}]1卖"
                category = "nested_1sell"
                trade_msg = f"【{low_short_name}区间套极值卖点】顶背驰极高点逃顶，大级别涨势衰竭，抓最高影线分批锁定利润。"
            elif "2sell" in m_type:
                label_txt = f"[{low_short_name}]2卖(清仓)"
                short_label = f"[{low_short_name}]2卖"
                category = "defense_2sell"
                trade_msg = f"【{low_short_name}清仓卖点】冲高回落反弹不创新高，多头动能枯竭，清仓或破位防守。"
            elif "3sell" in m_type:
                sub_tag = f"({mmd.confirmed_sub_level}确认)" if mmd.confirmed_sub_level else ""
                label_txt = f"[{low_short_name}]3卖{sub_tag}"
                short_label = f"[{low_short_name}]3卖{sub_tag}"
                category = "breakdown_3sell"
                sub_detail = f" 【次级别验证】{mmd.sub_confirm_detail}" if mmd.sub_confirm_detail else ""
                trade_msg = f"【{low_short_name}中枢破位3卖】次级别离开走势与反抽走势完成，高点不破中枢下沿ZD({mmd.zs.zd if mmd.zs else ''})，加速下杀风险。{sub_detail}"
            else:
                label_txt = f"[{low_short_name}]{mmd.mmd_type.value.upper()}"
                short_label = label_txt
                category = "other"
                trade_msg = mmd.msg

            mmd_marks.append({
                "coord": [dates[k_idx], mmd.bi.end.val],
                "date": dates[k_idx],
                "price": round(mmd.bi.end.val, 2),
                "type": mmd.mmd_type.value.upper(),
                "level": "low",
                "label": label_txt,
                "short_label": short_label,
                "category": category,
                "is_buy": is_buy,
                "msg": trade_msg,
            })

    # 4.2 中级别买卖点向底图映射 (次级别波段拐点与稳健确认)
    if not is_single_period:
        for mmd in mid_res.mmds:
            if mmd.bi:
                end_val = mmd.bi.end.val
                is_high = mmd.bi.end.fx_type == FXType.DING
                b_idx = map_pivot_to_base(mmd.bi.end.k.date, end_val, is_high, mid_p, base_df, base_dts, base_dts_list, fx_obj=mmd.bi.end)
                if 0 <= b_idx < n_base:
                    is_buy = "buy" in mmd.mmd_type.value
                    m_type = mmd.mmd_type.value.lower()
                    if "1buy" in m_type:
                        label_txt = f"[{mid_short_name}]区间套1买"
                        short_label = f"[{mid_short_name}]极低1买"
                        category = "mid_1buy"
                        trade_msg = f"【{mid_short_name}区间套1买】次级别底背驰极值拐点，博取中周期波段底部。"
                    elif "2buy" in m_type:
                        label_txt = f"[{mid_short_name}]稳健2买"
                        short_label = f"[{mid_short_name}]稳健2买"
                        category = "mid_2buy"
                        trade_msg = f"【{mid_short_name}稳健2买】次级别回踩不破前低，中周期起涨确认点。"
                    elif "3buy" in m_type:
                        sub_tag = f"({mmd.confirmed_sub_level}确认)" if mmd.confirmed_sub_level else ""
                        label_txt = f"[{mid_short_name}]主升3买{sub_tag}"
                        short_label = f"[{mid_short_name}]3买{sub_tag}"
                        category = "mid_3buy"
                        sub_detail = f" 【次级别验证】{mmd.sub_confirm_detail}" if mmd.sub_confirm_detail else ""
                        trade_msg = f"【{mid_short_name}主升3买】次级别突破中枢回抽确认不破中枢上沿，主升起跑。{sub_detail}"
                    elif "1sell" in m_type:
                        label_txt = f"[{mid_short_name}]极高1卖"
                        short_label = f"[{mid_short_name}]极高1卖"
                        category = "mid_1sell"
                        trade_msg = f"【{mid_short_name}极高1卖】次级别顶背驰，波段极高点分批锁定利润。"
                    elif "2sell" in m_type:
                        label_txt = f"[{mid_short_name}]清仓2卖"
                        short_label = f"[{mid_short_name}]清仓2卖"
                        category = "mid_2sell"
                        trade_msg = f"【{mid_short_name}清仓2卖】次级别反弹不破前高，波段清仓防守。"
                    elif "3sell" in m_type:
                        sub_tag = f"({mmd.confirmed_sub_level}确认)" if mmd.confirmed_sub_level else ""
                        label_txt = f"[{mid_short_name}]破位3卖{sub_tag}"
                        short_label = f"[{mid_short_name}]3卖{sub_tag}"
                        category = "mid_3sell"
                        sub_detail = f" 【次级别验证】{mmd.sub_confirm_detail}" if mmd.sub_confirm_detail else ""
                        trade_msg = f"【{mid_short_name}破位3卖】跌破次级别中枢反抽不入，离场避险。{sub_detail}"
                    else:
                        label_txt = f"[{mid_short_name}]{mmd.mmd_type.value.upper()}"
                        short_label = label_txt
                        category = "mid_other"
                        trade_msg = f"{PERIOD_SPECS[mid_p]['label']}: {mmd.msg}"

                    mmd_marks.append({
                        "coord": [dates[b_idx], end_val],
                        "date": dates[b_idx],
                        "price": round(end_val, 2),
                        "type": mmd.mmd_type.value.upper(),
                        "level": "mid",
                        "label": label_txt,
                        "short_label": short_label,
                        "category": category,
                        "is_buy": is_buy,
                        "msg": trade_msg,
                    })

    # 4.3 大级别买卖点向底图映射 (明确大级别趋势反转确认，阐明滞后原因与大趋势跟踪)
    if not is_single_period:
        for mmd in high_res.mmds:
            if mmd.bi:
                end_val = mmd.bi.end.val
                is_high = mmd.bi.end.fx_type == FXType.DING
                b_idx = map_pivot_to_base(mmd.bi.end.k.date, end_val, is_high, high_p, base_df, base_dts, base_dts_list, fx_obj=mmd.bi.end)
                if 0 <= b_idx < n_base:
                    is_buy = "buy" in mmd.mmd_type.value
                    m_type = mmd.mmd_type.value.lower()
                    if "1buy" in m_type:
                        label_txt = f"[{high_short_name}]大级别1买(趋势确认)"
                        short_label = f"[{high_short_name}]大1买"
                        category = "high_1buy"
                        trade_msg = f"【{high_short_name}大级别1买】趋势转折确认区（大级别笔确认存在滞后，适于长线趋势跟踪；更优相对低点请参考次级别区间套1买/2买）。"
                    elif "2buy" in m_type:
                        label_txt = f"[{high_short_name}]大级别2买"
                        short_label = f"[{high_short_name}]大2买"
                        category = "high_2buy"
                        trade_msg = f"【{high_short_name}大级别2买】大级别右侧回踩不破底，中长线安全边际最高。"
                    elif "3buy" in m_type:
                        sub_tag = f"({mmd.confirmed_sub_level}确认)" if mmd.confirmed_sub_level else ""
                        label_txt = f"[{high_short_name}]大级别3买{sub_tag}"
                        short_label = f"[{high_short_name}]大3买{sub_tag}"
                        category = "high_3buy"
                        sub_detail = f" 【次级别验证】{mmd.sub_confirm_detail}" if mmd.sub_confirm_detail else ""
                        trade_msg = f"【{high_short_name}大级别3买】突破大级别中枢次级别回抽确认不破中枢上沿，超大级别主升浪起爆点。{sub_detail}"
                    elif "1sell" in m_type:
                        label_txt = f"[{high_short_name}]大级别1卖(趋势确认)"
                        short_label = f"[{high_short_name}]大1卖"
                        category = "high_1sell"
                        trade_msg = f"【{high_short_name}大级别1卖】大级别顶背驰确认区（确认存在滞后，极高逃顶请参考次级别区间套1卖/2卖）。"
                    elif "2sell" in m_type:
                        label_txt = f"[{high_short_name}]大级别2卖"
                        short_label = f"[{high_short_name}]大2卖"
                        category = "high_2sell"
                        trade_msg = f"【{high_short_name}大级别2卖】反弹不过大级别前高，大周期趋势转熊防御。"
                    elif "3sell" in m_type:
                        sub_tag = f"({mmd.confirmed_sub_level}确认)" if mmd.confirmed_sub_level else ""
                        label_txt = f"[{high_short_name}]大级别3卖{sub_tag}"
                        short_label = f"[{high_short_name}]大3卖{sub_tag}"
                        category = "high_3sell"
                        sub_detail = f" 【次级别验证】{mmd.sub_confirm_detail}" if mmd.sub_confirm_detail else ""
                        trade_msg = f"【{high_short_name}大级别3卖】跌破大级别中枢反抽不入，进入大周期下行熊途。{sub_detail}"
                    else:
                        label_txt = f"[{high_short_name}]大级别{mmd.mmd_type.value.upper()}"
                        short_label = label_txt
                        category = "high_other"
                        trade_msg = f"{PERIOD_SPECS[high_p]['label']}: {mmd.msg}"

                    mmd_marks.append({
                        "coord": [dates[b_idx], end_val],
                        "date": dates[b_idx],
                        "price": round(end_val, 2),
                        "type": mmd.mmd_type.value.upper(),
                        "level": "high",
                        "label": label_txt,
                        "short_label": short_label,
                        "category": category,
                        "is_buy": is_buy,
                        "msg": trade_msg,
                    })

    # 5. 共振买卖点标记 (三周期立体共振)
    res_marks = []
    for r in resonances:
        if 0 <= r.low_bar_idx < n_base:
            is_buy = r.direction == "BUY"
            res_marks.append({
                "coord": [dates[r.low_bar_idx], r.price],
                "date": dates[r.low_bar_idx],
                "price": round(r.price, 2),
                "direction": r.direction,
                "grade": r.grade,
                "pattern_name": r.pattern_name,
                "label": f"★{r.grade}买" if is_buy else f"▼{r.grade}卖",
                "short_label": f"★{r.grade}买" if is_buy else f"▼{r.grade}卖",
                "desc": r.description,
            })

    # 5.1 顶底分型标记 (单周期及缠论走势结构关键要素)
    fractal_marks = []
    for fx in getattr(low_res, "fractals", []):
        k_idx = fx.k.k_index
        if hasattr(fx.k, "klines") and fx.k.klines:
            is_ding = (fx.fx_type == FXType.DING)
            for raw_k in fx.k.klines:
                raw_target = raw_k.high if is_ding else raw_k.low
                if abs(raw_target - fx.val) < 1e-4:
                    k_idx = raw_k.index
                    break
        k_idx = max(0, min(n_base - 1, k_idx))
        is_ding = (fx.fx_type == FXType.DING)
        fractal_marks.append({
            "coord": [dates[k_idx], round(fx.val, 2)],
            "date": dates[k_idx],
            "price": round(fx.val, 2),
            "type": "ding" if is_ding else "di",
            "label": "顶分型" if is_ding else "底分型",
            "short_label": "▲顶" if is_ding else "▼底",
        })

    # 5.2 线段映射 (低级别笔向上构建的高一级走势段)
    xds = []
    prev_xd_end_coord = None
    prev_xd_end_idx = None
    for xd in getattr(low_res, "xds", []):
        s_i = xd.start.k.k_index
        if hasattr(xd.start.k, "klines") and xd.start.k.klines:
            is_start_high = (xd.start.fx_type == FXType.DING)
            for raw_k in xd.start.k.klines:
                raw_target = raw_k.high if is_start_high else raw_k.low
                if abs(raw_target - xd.start.val) < 1e-4:
                    s_i = raw_k.index
                    break
        e_i = xd.end.k.k_index
        if hasattr(xd.end.k, "klines") and xd.end.k.klines:
            is_end_high = (xd.end.fx_type == FXType.DING)
            for raw_k in xd.end.k.klines:
                raw_target = raw_k.high if is_end_high else raw_k.low
                if abs(raw_target - xd.end.val) < 1e-4:
                    e_i = raw_k.index
                    break
        s_i = max(0, min(n_base - 1, s_i))
        e_i = max(0, min(n_base - 1, e_i))
        start_coord = prev_xd_end_coord if prev_xd_end_coord is not None else [dates[s_i], xd.start.val]
        start_idx = prev_xd_end_idx if prev_xd_end_idx is not None else s_i
        end_coord = [dates[e_i], xd.end.val]
        xds.append({
            "start": start_coord,
            "end": end_coord,
            "start_idx": start_idx,
            "end_idx": e_i,
            "direction": xd.direction.value,
        })
        prev_xd_end_coord = end_coord
        prev_xd_end_idx = e_i

    # 单周期模式下：线段直接作为 high_bis（紫色粗折线）在图表中高光呈现！
    if is_single_period:
        high_bis = xds

    # 6. MACD 数据及背离（底背离 / 顶背离）识别
    macd_data = low_res.macd or {}
    macd_hist = [round(h * 2, 3) for h in (macd_data.get("hist") or [])]
    macd_dif = [round(d, 3) for d in (macd_data.get("dif") or [])]
    macd_dea = [round(d, 3) for d in (macd_data.get("dea") or [])]

    macd_marks = []
    macd_div_lines = []
    seen_macd_bars = set()

    # 6.1 结合缠论背驰点 (笔背驰 / 盘整背驰 / 趋势背驰)
    for bc in getattr(low_res, "bcs", []):
        if not bc.curr or not getattr(bc, "bc", False):
            continue
        bar_idx = getattr(bc.curr.end.k, "k_index", -1)
        if 0 <= bar_idx < n_base and bar_idx not in seen_macd_bars:
            seen_macd_bars.add(bar_idx)
            is_bottom = getattr(bc.curr.direction, "value", "") == "down"
            m_dif = macd_dif[bar_idx] if bar_idx < len(macd_dif) else 0.0
            m_hist = macd_hist[bar_idx] if bar_idx < len(macd_hist) else 0.0
            macd_marks.append({
                "date": dates[bar_idx],
                "bar_idx": bar_idx,
                "type": "bottom" if is_bottom else "top",
                "label": "▲底背离" if is_bottom else "▼顶背离",
                "dif": m_dif,
                "hist": m_hist,
                "price": round(float(base_df["close"].iloc[bar_idx]), 2),
                "msg": bc.msg or ("缠论底背驰(MACD绿柱动能衰竭)" if is_bottom else "缠论顶背驰(MACD红柱动能衰竭)"),
            })
            if hasattr(bc, "prev") and bc.prev and hasattr(bc.prev.end, "k"):
                p_idx = getattr(bc.prev.end.k, "k_index", -1)
                if 0 <= p_idx < bar_idx:
                    macd_div_lines.append({
                        "start": [dates[p_idx], macd_dif[p_idx]],
                        "end": [dates[bar_idx], m_dif],
                        "type": "bottom" if is_bottom else "top",
                        "color": "#ef4444" if is_bottom else "#10b981",
                        "label": "缠论底背驰连线" if is_bottom else "缠论顶背驰连线",
                    })

    # 6.2 结合缠论一类买卖点 (天然对应标准走势终结底背离/顶背离)
    for mmd in low_res.mmds:
        if not mmd.bi:
            continue
        bar_idx = getattr(mmd.bi.end.k, "k_index", -1)
        if 0 <= bar_idx < n_base and bar_idx not in seen_macd_bars:
            m_type = mmd.mmd_type.value.lower()
            if "1buy" in m_type:
                seen_macd_bars.add(bar_idx)
                m_dif = macd_dif[bar_idx] if bar_idx < len(macd_dif) else 0.0
                m_hist = macd_hist[bar_idx] if bar_idx < len(macd_hist) else 0.0
                macd_marks.append({
                    "date": dates[bar_idx],
                    "bar_idx": bar_idx,
                    "type": "bottom",
                    "label": "▲底背离",
                    "dif": m_dif,
                    "hist": m_hist,
                    "price": round(float(base_df["close"].iloc[bar_idx]), 2),
                    "msg": "一买底背驰: 价格见底且MACD动能底背离",
                })
            elif "1sell" in m_type:
                seen_macd_bars.add(bar_idx)
                m_dif = macd_dif[bar_idx] if bar_idx < len(macd_dif) else 0.0
                m_hist = macd_hist[bar_idx] if bar_idx < len(macd_hist) else 0.0
                macd_marks.append({
                    "date": dates[bar_idx],
                    "bar_idx": bar_idx,
                    "type": "top",
                    "label": "▼顶背离",
                    "dif": m_dif,
                    "hist": m_hist,
                    "price": round(float(base_df["close"].iloc[bar_idx]), 2),
                    "msg": "一卖顶背驰: 价格冲顶且MACD动能顶背离",
                })

    # 6.3 经典技术指标 MACD 峰谷背离检测 (价格创极值但 DIF 未创新极值)
    if len(macd_dif) >= 20 and not base_df.empty:
        closes = base_df["close"].values
        for i in range(10, len(macd_dif) - 5):
            if i in seen_macd_bars:
                continue
            # 谷底底背离候选 (DIF < 0 且局部低谷)
            if macd_dif[i] < macd_dif[i - 1] and macd_dif[i] < macd_dif[i + 1] and macd_dif[i] < 0:
                prev_valley = None
                for j in range(i - 8, max(0, i - 80), -1):
                    if macd_dif[j] < macd_dif[j - 1] and macd_dif[j] < macd_dif[j + 1] and macd_dif[j] < 0:
                        prev_valley = j
                        break
                if prev_valley is not None:
                    if closes[i] <= closes[prev_valley] * 0.998 and macd_dif[i] > macd_dif[prev_valley]:
                        seen_macd_bars.add(i)
                        macd_marks.append({
                            "date": dates[i],
                            "bar_idx": i,
                            "type": "bottom",
                            "label": "▲底背离",
                            "dif": macd_dif[i],
                            "hist": macd_hist[i],
                            "price": round(float(closes[i]), 2),
                            "msg": f"MACD底背离: 现价 ¥{closes[i]:.2f} 低于前低 ¥{closes[prev_valley]:.2f}，但DIF明显抬高",
                        })
                        macd_div_lines.append({
                            "start": [dates[prev_valley], macd_dif[prev_valley]],
                            "end": [dates[i], macd_dif[i]],
                            "type": "bottom",
                            "color": "#ef4444",
                            "label": "MACD底背离连线",
                        })
            # 峰顶顶背离候选 (DIF > 0 且局部高峰)
            elif macd_dif[i] > macd_dif[i - 1] and macd_dif[i] > macd_dif[i + 1] and macd_dif[i] > 0:
                prev_peak = None
                for j in range(i - 8, max(0, i - 80), -1):
                    if macd_dif[j] > macd_dif[j - 1] and macd_dif[j] > macd_dif[j + 1] and macd_dif[j] > 0:
                        prev_peak = j
                        break
                if prev_peak is not None:
                    if closes[i] >= closes[prev_peak] * 1.002 and macd_dif[i] < macd_dif[prev_peak]:
                        seen_macd_bars.add(i)
                        macd_marks.append({
                            "date": dates[i],
                            "bar_idx": i,
                            "type": "top",
                            "label": "▼顶背离",
                            "dif": macd_dif[i],
                            "hist": macd_hist[i],
                            "price": round(float(closes[i]), 2),
                            "msg": f"MACD顶背离: 现价 ¥{closes[i]:.2f} 高于前高 ¥{closes[prev_peak]:.2f}，但DIF明显衰退",
                        })
                        macd_div_lines.append({
                            "start": [dates[prev_peak], macd_dif[prev_peak]],
                            "end": [dates[i], macd_dif[i]],
                            "type": "top",
                            "color": "#10b981",
                            "label": "MACD顶背离连线",
                        })

    macd_marks.sort(key=lambda x: x["bar_idx"])

    # 6.3 辅助副图技术指标计算 (RSI, KDJ, EXPMA)
    c_arr = base_df["close"].values if not base_df.empty else np.array([])
    h_arr = base_df["high"].values if not base_df.empty else np.array([])
    l_arr = base_df["low"].values if not base_df.empty else np.array([])

    rsi_data: dict[str, list[float | None]] = {"rsi6": [], "rsi12": [], "rsi24": []}
    kdj_data: dict[str, list[float | None]] = {"k": [], "d": [], "j": []}
    expma_data: dict[str, list[float | None]] = {"exp12": [], "exp50": []}
    ma250_data: list[float | None] = []

    if len(c_arr) > 0:
        r6 = RSI(c_arr, 6)
        r12 = RSI(c_arr, 12)
        r24 = RSI(c_arr, 24)
        rsi_data = {
            "rsi6": safe_float_list(r6),
            "rsi12": safe_float_list(r12),
            "rsi24": safe_float_list(r24),
        }

        kv, dv, jv = KDJ(c_arr, h_arr, l_arr, 9, 3, 3)
        kdj_data = {
            "k": safe_float_list(kv),
            "d": safe_float_list(dv),
            "j": safe_float_list(jv),
        }

        e12, e50 = EXPMA(c_arr, 12, 50)
        expma_data = {
            "exp12": safe_float_list(e12),
            "exp50": safe_float_list(e50),
        }

        ma250_calc = MA(c_arr, 250) if len(c_arr) >= 250 else np.full(len(c_arr), np.nan)
        ma250_data = safe_float_list(ma250_calc)

    # 7. 各周期独立分屏数据（仅在 include_levels=True 时构建；四窗口看盘不消费此字段，跳过可大幅降低内存与 CPU）
    levels_data = {}
    unique_p_list = list(dict.fromkeys(p_list)) if include_levels else []
    for p in unique_p_list:
        p_res = results[p]
        p_df = dfs[p]
        # 当请求深度极大(count > 800)时，分屏数据仅裁剪保留最近 800 根，彻底减去多兆冗余 JSON 传输与前端解析负荷
        slice_cnt = 800 if (count > 800 and len(p_df) > 800) else len(p_df)
        p_df_slice = p_df.iloc[-slice_cnt:] if slice_cnt < len(p_df) else p_df
        p_dates = p_df_slice["datetime"].astype(str).tolist() if not p_df_slice.empty else []
        p_candles = p_df_slice[["open", "close", "low", "high"]].values.tolist() if not p_df_slice.empty else []
        p_bis = [
            [[p_dates[bi.start.k.k_index], bi.start.val], [p_dates[bi.end.k.k_index], bi.end.val]]
            for bi in p_res.bis
            if 0 <= bi.start.k.k_index < len(p_dates) and 0 <= bi.end.k.k_index < len(p_dates)
        ]
        p_zss = [
            {
                "start_date": p_dates[zs.start.k.k_index],
                "end_date": p_dates[zs.end.k.k_index],
                "zg": round(zs.zg, 2),
                "zd": round(zs.zd, 2),
            }
            for zs in p_res.zss
            if zs.start and zs.end
            and 0 <= zs.start.k.k_index < len(p_dates)
            and 0 <= zs.end.k.k_index < len(p_dates)
        ]
        p_macd = p_res.macd or {}

        p_c = p_df_slice["close"].values if not p_df_slice.empty else np.array([])
        p_h = p_df_slice["high"].values if not p_df_slice.empty else np.array([])
        p_l = p_df_slice["low"].values if not p_df_slice.empty else np.array([])
        p_rsi: dict[str, list[float | None]] = {"rsi6": [], "rsi12": [], "rsi24": []}
        p_kdj: dict[str, list[float | None]] = {"k": [], "d": [], "j": []}
        p_expma: dict[str, list[float | None]] = {"exp12": [], "exp50": []}
        if len(p_c) > 0:
            p_rsi = {
                "rsi6": safe_float_list(RSI(p_c, 6)),
                "rsi12": safe_float_list(RSI(p_c, 12)),
                "rsi24": safe_float_list(RSI(p_c, 24)),
            }
            p_kv, p_dv, p_jv = KDJ(p_c, p_h, p_l, 9, 3, 3)
            p_kdj = {
                "k": safe_float_list(p_kv),
                "d": safe_float_list(p_dv),
                "j": safe_float_list(p_jv),
            }
            p_e12, p_e50 = EXPMA(p_c, 12, 50)
            p_expma = {
                "exp12": safe_float_list(p_e12),
                "exp50": safe_float_list(p_e50),
            }
            p_ma250_calc = MA(p_c, 250) if len(p_c) >= 250 else np.full(len(p_c), np.nan)
            p_ma250 = safe_float_list(p_ma250_calc)
        else:
            p_ma250 = []

        # 针对当前独立分屏周期，提取其专属的买卖点标记（包含次级别走势类型确认信息）
        p_mmd_marks = []
        p_short = PERIOD_SPECS[p]["short_name"]
        for mmd in p_res.mmds:
            if mmd.bi and 0 <= mmd.bi.end.k.k_index < len(p_dates):
                k_idx = mmd.bi.end.k.k_index
                m_type = mmd.mmd_type.value.lower()
                is_buy = "buy" in m_type
                if "3buy" in m_type:
                    sub_tag = f"({mmd.confirmed_sub_level}确认)" if mmd.confirmed_sub_level else ""
                    lbl = f"[{p_short}]3买{sub_tag}"
                    sub_det = f" 【次级别验证】{mmd.sub_confirm_detail}" if mmd.sub_confirm_detail else ""
                    msg = f"【{PERIOD_SPECS[p]['label']}3买】次级别离开走势与回抽走势完成，低点不跌破中枢上沿ZG({mmd.zs.zg if mmd.zs else ''})。{sub_det}"
                elif "3sell" in m_type:
                    sub_tag = f"({mmd.confirmed_sub_level}确认)" if mmd.confirmed_sub_level else ""
                    lbl = f"[{p_short}]3卖{sub_tag}"
                    sub_det = f" 【次级别验证】{mmd.sub_confirm_detail}" if mmd.sub_confirm_detail else ""
                    msg = f"【{PERIOD_SPECS[p]['label']}3卖】次级别离开走势与反抽走势完成，高点不升破中枢下沿ZD({mmd.zs.zd if mmd.zs else ''})。{sub_det}"
                elif "1buy" in m_type:
                    lbl = f"[{p_short}]1买"
                    msg = f"【{p_short}1买】底背驰极值拐点。"
                elif "2buy" in m_type:
                    lbl = f"[{p_short}]2买"
                    msg = f"【{p_short}2买】回踩不破前低确认。"
                elif "1sell" in m_type:
                    lbl = f"[{p_short}]1卖"
                    msg = f"【{p_short}1卖】顶背驰极高点逃顶。"
                elif "2sell" in m_type:
                    lbl = f"[{p_short}]2卖"
                    msg = f"【{p_short}2卖】反弹不过前高防守。"
                else:
                    lbl = f"[{p_short}]{mmd.mmd_type.value.upper()}"
                    msg = mmd.msg

                p_mmd_marks.append({
                    "coord": [p_dates[k_idx], mmd.bi.end.val],
                    "date": p_dates[k_idx],
                    "price": round(mmd.bi.end.val, 2),
                    "type": mmd.mmd_type.value.upper(),
                    "level": "low",
                    "label": lbl,
                    "short_label": f"[{p_short}]{mmd.mmd_type.value.upper()}",
                    "category": m_type,
                    "is_buy": is_buy,
                    "msg": msg,
                })

        levels_data[p] = {
            "period": p,
            "label": PERIOD_SPECS[p]["label"],
            "short_name": PERIOD_SPECS[p]["short_name"],
            "dates": p_dates,
            "candles": p_candles,
            "bis": p_bis,
            "zss": p_zss,
            "mmds": p_mmd_marks,
            "macd": {
                "hist": [round(h * 2, 3) for h in (p_macd.get("hist") or [])],
                "dif": [round(d, 3) for d in (p_macd.get("dif") or [])],
                "dea": [round(d, 3) for d in (p_macd.get("dea") or [])],
            },
            "rsi": p_rsi,
            "kdj": p_kdj,
            "expma": p_expma,
            "ma250": p_ma250,
            "inflow": {"net_inflow": [], "ma3": [], "ma5": [], "ma10": []},
            "merged_chart": None,
        }

    # 6.4 资金含金量确认、K线/资金背离检测与四维确定性门禁
    inflow_data = calculate_inflow_data(
        base_df,
        clean_code=clean_code,
        is_backtracking=is_backtracking,
        is_daily=(low_p == "DAY"),
    )

    def _safe_num(val: Any) -> float:
        try:
            if val is None or (isinstance(val, float) and np.isnan(val)):
                return 0.0
            return float(val)
        except Exception:
            return 0.0

    def _extract_amt(val: Any) -> float:
        if isinstance(val, (list, tuple)) and len(val) >= 2:
            return _safe_num(val[1])
        return _safe_num(val)

    def _fmt_flow_cn(v: float) -> str:
        av = abs(v)
        sign = "+" if v > 0 else ("-" if v < 0 else "")
        if av >= 1e8:
            return f"{sign}{av / 1e8:.2f}亿"
        if av >= 1e4:
            return f"{sign}{av / 1e4:.0f}万"
        return f"{sign}{av:.0f}元"

    n_bars = len(dates)
    amt_arr = np.array([_extract_amt(x) for x in amounts], dtype=float) if amounts else np.zeros(n_bars, dtype=float)
    amt_ma250 = np.zeros(n_bars, dtype=float)
    if n_bars > 0:
        csum = np.cumsum(amt_arr)
        for i in range(n_bars):
            win = min(250, i + 1)
            if win >= 20:
                amt_ma250[i] = (csum[i] - (csum[i - win] if i >= win else 0.0)) / win
            elif i > 0:
                amt_ma250[i] = csum[i] / (i + 1)
            else:
                amt_ma250[i] = amt_arr[0]

    raw_net_inflow = [_safe_num(x) for x in (inflow_data.get("net_inflow") or [])]
    if len(raw_net_inflow) < n_bars:
        raw_net_inflow = raw_net_inflow + [0.0] * (n_bars - len(raw_net_inflow))

    date_to_idx = {d: idx for idx, d in enumerate(dates)}

    def _grade_mark_capital(mark: dict[str, Any], is_buy_flag: bool) -> None:
        idx = date_to_idx.get(mark.get("date", ""))
        if idx is None or idx < 0 or idx >= n_bars:
            mark.setdefault("capital_grade", "neutral")
            mark.setdefault("capital_tag", "")
            mark.setdefault("amt_ratio", 1.0)
            mark.setdefault("flow_1d", 0.0)
            mark.setdefault("flow_3d", 0.0)
            return
        base_ma = amt_ma250[idx] if amt_ma250[idx] > 0 else 0.0
        amt_r = round(float(amt_arr[idx] / base_ma), 2) if base_ma > 0 else 1.0
        f1 = round(raw_net_inflow[idx], 1)
        f3 = round(sum(raw_net_inflow[max(0, idx - 2):idx + 1]), 1)
        if is_buy_flag:
            if ((f1 > 0 or f3 > 0) and amt_r >= 0.95) or (f1 > 0 and f3 > 0):
                grade, tag = "confirmed", "★资金确认"
            elif f1 < 0 and f3 <= 0 and amt_r < 0.85:
                grade, tag = "weak", "弱·缺资金"
            else:
                grade, tag = "neutral", ""
        else:
            if f1 < 0 and (f3 < 0 or amt_r >= 1.2):
                grade, tag = "outflow", "⚠资金出逃"
            else:
                grade, tag = "neutral", ""
        mark["capital_grade"] = grade
        mark["capital_tag"] = tag
        mark["amt_ratio"] = amt_r
        mark["flow_1d"] = f1
        mark["flow_3d"] = f3

    for m in mmd_marks:
        _grade_mark_capital(m, bool(m.get("is_buy")))
    for rm in res_marks:
        _grade_mark_capital(rm, rm.get("direction") == "BUY")

    latest_amt_ratio = round(float(amt_arr[-1] / amt_ma250[-1]), 2) if (n_bars > 0 and amt_ma250[-1] > 0) else 1.0
    latest_flow_1d = round(raw_net_inflow[-1], 1) if n_bars > 0 else 0.0
    latest_flow_3d = round(sum(raw_net_inflow[-3:]), 1) if n_bars > 0 else 0.0
    latest_flow_5d = round(sum(raw_net_inflow[-5:]), 1) if n_bars > 0 else 0.0

    capital_divergences: list[dict[str, Any]] = []
    if n_bars >= 10 and len(c_arr) >= 10:
        win_c = c_arr[-min(20, len(c_arr)):]
        high20 = float(np.max(win_c))
        lc = float(c_arr[-1])
        if high20 > 0:
            if lc >= high20 * 0.97 and latest_flow_3d < 0 and latest_flow_5d < 0:
                capital_divergences.append({
                    "type": "top_distribution",
                    "date": dates[-1],
                    "price": round(lc, 2),
                    "label": "⚠顶背离·资金派发",
                    "msg": f"价格临近20周期高点，但近3/5周期主力净流出({_fmt_flow_cn(latest_flow_3d)}/{_fmt_flow_cn(latest_flow_5d)})，谨防拉高派发",
                })
            elif lc <= high20 * 0.96 and latest_flow_3d > 0 and latest_flow_5d > 0 and latest_amt_ratio >= 0.85:
                capital_divergences.append({
                    "type": "bottom_accumulation",
                    "date": dates[-1],
                    "price": round(lc, 2),
                    "label": "💎暗中吸筹·强承接",
                    "msg": f"价格回踩蓄势，近3/5周期主力持续净流入({_fmt_flow_cn(latest_flow_3d)}/{_fmt_flow_cn(latest_flow_5d)})，成交额为MA250的{latest_amt_ratio:.2f}倍",
                })
            elif lc >= high20 * 0.98 and latest_flow_3d > 0 and latest_amt_ratio >= 1.25:
                capital_divergences.append({
                    "type": "volume_capital_surge",
                    "date": dates[-1],
                    "price": round(lc, 2),
                    "label": "🔥放量共振·资金主升",
                    "msg": f"价格突破且成交额达MA250的{latest_amt_ratio:.2f}倍，近3周期主力净流入({_fmt_flow_cn(latest_flow_3d)})",
                })

    # 所属板块实时环境 & 四维确定性门禁（仅读取内存 SWR 缓存，0 额外网络阻塞）
    board_context: dict[str, Any] = {
        "name": board_name or "",
        "code": board_code or "",
        "found": False,
    }
    market_risk_ctrl: dict[str, Any] = {
        "light": "yellow",
        "light_emoji": "🟡",
        "level_label": "黄灯控仓",
        "max_position_pct": 50,
        "discipline": "控制仓位，精选主线核心",
    }
    market_sentiment_score = 50.0
    if not is_backtracking:
        try:
            from easy_tdx.market_overview import fetch_realtime_market_summary
            mkt_summary = fetch_realtime_market_summary()
            if isinstance(mkt_summary, dict):
                sent_obj = mkt_summary.get("sentiment") or {}
                market_sentiment_score = float(sent_obj.get("score") or 50.0)
                if isinstance(sent_obj.get("risk_control"), dict):
                    market_risk_ctrl = sent_obj["risk_control"]
                all_boards = (mkt_summary.get("industries") or []) + (mkt_summary.get("concepts") or [])
                matched_board = None
                matched_rank = 0
                matched_total = 0
                b_code_s = str(board_code or "").strip()
                b_name_s = str(board_name or "").strip()
                for pool_boards in (mkt_summary.get("industries") or [], mkt_summary.get("concepts") or []):
                    if not pool_boards:
                        continue
                    sorted_pool = sorted(pool_boards, key=lambda x: float(x.get("mainline_score") or 0.0), reverse=True)
                    for r_idx, b_item in enumerate(sorted_pool, 1):
                        cand_code = str(b_item.get("code", ""))
                        cand_name = str(b_item.get("name", ""))
                        if (b_code_s and cand_code == b_code_s) or (
                            b_name_s and (
                                cand_name == b_name_s
                                or (len(b_name_s) >= 2 and b_name_s in cand_name)
                                or (len(cand_name) >= 2 and cand_name in b_name_s)
                            )
                        ):
                            matched_board = b_item
                            matched_rank = r_idx
                            matched_total = len(sorted_pool)
                            break
                    if matched_board:
                        break
                if matched_board:
                    board_context = {
                        "found": True,
                        "name": matched_board.get("name") or board_name or "",
                        "code": matched_board.get("code") or board_code or "",
                        "rank": matched_rank,
                        "total_boards": matched_total,
                        "change_pct": matched_board.get("change_pct", 0.0),
                        "net_inflow_yi": matched_board.get("net_inflow_yi", 0.0),
                        "net_inflow_3d_yi": matched_board.get("net_inflow_3d_yi", 0.0),
                        "turnover_share_pct": matched_board.get("turnover_share_pct", 0.0),
                        "mainline_score": matched_board.get("mainline_score", 0.0),
                        "lifecycle": matched_board.get("lifecycle") or {"stage": "neutral", "label": "震荡轮动", "short_label": "轮动"},
                        "etf_signal": matched_board.get("etf_signal"),
                    }
        except Exception as _e_gate:
            logger.debug("Chanlun certainty gate market context lookup skipped: %s", _e_gate)

    is_etf_code = clean_code.startswith(("50", "51", "52", "56", "58", "159"))
    market_ok = market_risk_ctrl.get("light") != "red"
    if board_context.get("found"):
        b_stage = (board_context.get("lifecycle") or {}).get("stage", "neutral")
        b_score = float(board_context.get("mainline_score") or 0.0)
        mainline_ok = (b_stage in ("surge", "launch")) or (b_score >= 58.0 and b_stage != "ebb")
        mainline_desc = f"{board_context['name']}({(board_context.get('lifecycle') or {}).get('short_label', '轮动')} · 主线分{b_score:.0f})"
    elif is_etf_code:
        mainline_ok = (latest_amt_ratio >= 1.0 and latest_flow_3d >= 0)
        mainline_desc = f"ETF标的 · 成交额/MA250={latest_amt_ratio:.2f}x"
    else:
        mainline_ok = False
        mainline_desc = f"{board_name or '未匹配板块'} · 暂无主线加分"

    has_top_dist = any(d["type"] == "top_distribution" for d in capital_divergences)
    capital_ok = (not has_top_dist) and (
        ((latest_flow_1d > 0 or latest_flow_3d > 0) and latest_amt_ratio >= 0.9)
        or (latest_flow_3d > 0 and latest_flow_5d > 0)
    )
    capital_desc = (
        f"量比MA250 {latest_amt_ratio:.2f}x · 3期资金{_fmt_flow_cn(latest_flow_3d)}"
        + (f" · {capital_divergences[0]['label']}" if capital_divergences else "")
    )

    high_up = current_high_state.current_bi_direction == "up"
    mid_up = current_mid_state.current_bi_direction == "up"
    recent_mmd = str(current_low_state.recent_mmd_type or "").lower()
    has_recent_buy = "buy" in recent_mmd
    has_recent_sell = "sell" in recent_mmd
    trend_ok = (high_up or mid_up or has_recent_buy) and (not has_recent_sell)
    trend_desc = (
        f"高({PERIOD_SPECS[high_p]['short_name']}){'↑' if high_up else '↓'}/"
        f"中({PERIOD_SPECS[mid_p]['short_name']}){'↑' if mid_up else '↓'}"
        + (f" · 近期{current_low_state.recent_mmd_type}" if current_low_state.recent_mmd_type else "")
    )

    gate_score = int(market_ok) + int(mainline_ok) + int(capital_ok) + int(trend_ok)
    if gate_score >= 3 and market_ok:
        gate_light, gate_emoji = "green", "🟢"
        gate_verdict = "高确定性 · 主线资金与结构共振"
        gate_hint = f"允许按计划介入（大盘仓位上限{market_risk_ctrl.get('max_position_pct', 60)}%），优先等待回踩买点确认"
    elif gate_score == 2 or (gate_score >= 3 and not market_ok):
        gate_light, gate_emoji = "yellow", "🟡"
        gate_verdict = "中等确定性 · 尚缺共振条件"
        gate_hint = "暂不重仓追高，需等待资金放量确认或板块主线走强再行试错"
    else:
        gate_light, gate_emoji = "red", "🔴"
        gate_verdict = "低确定性 · 管住手回避"
        gate_hint = "主线/资金/趋势多数未达标，敬畏市场，拒绝模糊交易"

    certainty_gate = {
        "score": gate_score,
        "max_score": 4,
        "light": gate_light,
        "light_emoji": gate_emoji,
        "verdict": gate_verdict,
        "action_hint": gate_hint,
        "market_risk": market_risk_ctrl,
        "market_sentiment_score": market_sentiment_score,
        "amt_ratio_ma250": latest_amt_ratio,
        "flow_1d": latest_flow_1d,
        "flow_3d": latest_flow_3d,
        "flow_5d": latest_flow_5d,
        "checks": {
            "market": {"ok": market_ok, "label": "大势风控", "detail": f"{market_risk_ctrl.get('light_emoji', '')}{market_risk_ctrl.get('level_label', '')} (≤{market_risk_ctrl.get('max_position_pct', 50)}%)"},
            "mainline": {"ok": mainline_ok, "label": "板块主线", "detail": mainline_desc},
            "capital": {"ok": capital_ok, "label": "资金确认", "detail": capital_desc},
            "trend": {"ok": trend_ok, "label": "缠论趋势", "detail": trend_desc},
        },
    }

    # 最新价格与涨跌
    latest_close = base_df["close"].iloc[-1] if not base_df.empty else 0.0
    prev_close = base_df["close"].iloc[-2] if len(base_df) >= 2 else latest_close
    chg_pct = round((latest_close - prev_close) / prev_close * 100, 2) if prev_close else 0.0

    result_data = {
        "status": "success",
        "code": clean_code,
        "name": stock_name,
        "board_name": board_name,
        "board_code": board_code,
        "periods": {
            "high": {"key": high_p, "label": PERIOD_SPECS[high_p]["label"], "name": PERIOD_SPECS[high_p]["short_name"]},
            "mid": {"key": mid_p, "label": PERIOD_SPECS[mid_p]["label"], "name": PERIOD_SPECS[mid_p]["short_name"]},
            "low": {"key": low_p, "label": PERIOD_SPECS[low_p]["label"], "name": PERIOD_SPECS[low_p]["short_name"]},
        },
        "base_period": low_p,
        "summary": {
            "board_name": board_name,
            "board_code": board_code,
            "latest_price": round(latest_close, 2),
            "change_pct": chg_pct,
            "latest_date": latest_dt,
            "high_state": current_high_state.to_dict(),
            "mid_state": current_mid_state.to_dict(),
            "low_state": current_low_state.to_dict(),
            "resonance_count": len(resonances),
            "is_backtracking": is_backtracking,
            "cutoff_date": cutoff_date if is_backtracking else None,
            "is_single_period": is_single_period,
            "period": low_p,
            "period_name": PERIOD_SPECS[low_p]["short_name"],
            "latest_bi_dir": current_low_state.current_bi_direction,
            "latest_fx": fractal_marks[-1] if fractal_marks else None,
            "latest_xd_dir": xds[-1]["direction"] if xds else "",
            "latest_zs_range": [low_zss[-1]["zd"], low_zss[-1]["zg"]] if low_zss else None,
            "latest_mmd": current_low_state.recent_mmd_type,
            "board_context": board_context,
            "certainty_gate": certainty_gate,
            "capital_divergences": capital_divergences,
        },
        "resonances": [r.to_dict() for r in resonances],
        "unified_chart": {
            "dates": dates,
            "candles": candles,
            "volumes": volumes,
            "amounts": amounts,
            "high_bis": high_bis,
            "high_zss": high_zss,
            "mid_bis": mid_bis,
            "mid_zss": mid_zss,
            "low_bis": low_bis,
            "low_zss": low_zss,
            "xds": xds,
            "fractal_marks": fractal_marks,
            "mmd_marks": mmd_marks,
            "res_marks": res_marks,
            "macd": {
                "hist": macd_hist,
                "dif": macd_dif,
                "dea": macd_dea,
                "marks": macd_marks,
            },
            "macd_marks": macd_marks,
            "macd_div_lines": macd_div_lines,
            "rsi": rsi_data,
            "kdj": kdj_data,
            "expma": expma_data,
            "ma250": ma250_data,
            "capital_divergences": capital_divergences,
            "inflow": inflow_data,
        },
        "merged_chart": (
            build_merged_chart_data(
                low_res=low_res,
                base_df=base_df,
                dates=dates,
                high_bis=high_bis,
                high_zss=high_zss,
                mid_bis=mid_bis,
                mid_zss=mid_zss,
                mmd_marks=mmd_marks,
                res_marks=res_marks,
                clean_code=clean_code,
                is_backtracking=is_backtracking,
                is_daily=(low_p == "DAY"),
                fractal_marks=fractal_marks,
            )
            if include_merged
            else None
        ),
        "levels_data": levels_data,
        "backtrack_timeline": {
            "min_date": min_date,
            "max_date": max_date,
            "available_dates": available_dates,
            "current_date": latest_dt,
            "total_bars": len(available_dates),
            "current_bar_index": (
                available_dates.index(str(latest_dt))
                if (latest_dt and str(latest_dt) in available_dates)
                else (len(base_df) - 1 if not base_df.empty else 0)
            ),
        },
    }

    bar_weight = max(1, len(dates))
    evicted_bars = 0
    if cache_result:
        if is_backtracking:
            with _RESONANCE_CACHE_LOCK:
                _RESONANCE_BACKTRACK_ANALYSIS_CACHE[backtrack_cache_key] = (bar_weight, result_data)
                _RESONANCE_BACKTRACK_ANALYSIS_CACHE.move_to_end(backtrack_cache_key)
                total_bt_bars = sum(v[0] for v in _RESONANCE_BACKTRACK_ANALYSIS_CACHE.values())
                while len(_RESONANCE_BACKTRACK_ANALYSIS_CACHE) > 1 and (
                    len(_RESONANCE_BACKTRACK_ANALYSIS_CACHE) > MAX_BT_CACHE_ENTRIES
                    or total_bt_bars > MAX_BT_CACHE_BARS
                ):
                    _, (ew, _) = _RESONANCE_BACKTRACK_ANALYSIS_CACHE.popitem(last=False)
                    total_bt_bars -= ew
                    evicted_bars += ew
        else:
            with _RESONANCE_CACHE_LOCK:
                base_cnt = len(base_full_df) if not base_full_df.empty else 0
                rt_cache_key = (
                    clean_code,
                    tuple(p_list),
                    base_cnt,
                    str(latest_dt),
                    round(float(latest_close), 2),
                    include_merged,
                    include_levels,
                )
                _RESONANCE_REALTIME_ANALYSIS_CACHE[rt_cache_key] = (now_ts, bar_weight, result_data)
                _RESONANCE_REALTIME_ANALYSIS_CACHE.move_to_end(rt_cache_key)
                total_rt_bars = sum(v[1] for v in _RESONANCE_REALTIME_ANALYSIS_CACHE.values())
                while len(_RESONANCE_REALTIME_ANALYSIS_CACHE) > 1 and (
                    len(_RESONANCE_REALTIME_ANALYSIS_CACHE) > MAX_RT_CACHE_ENTRIES
                    or total_rt_bars > MAX_RT_CACHE_BARS
                ):
                    _, (_, ew, _) = _RESONANCE_REALTIME_ANALYSIS_CACHE.popitem(last=False)
                    total_rt_bars -= ew
                    evicted_bars += ew
        if evicted_bars:
            _maybe_gc_after_evict(evicted_bars)

    return result_data


_QUAD_RESONANCE_CACHE: OrderedDict[tuple[Any, ...], tuple[float, int, dict[str, Any]]] = OrderedDict()
_QUAD_RESONANCE_CACHE_LOCK = threading.Lock()


def analyze_quad_resonance(
    code: str = "000001",
    periods_w1: str = "QUARTER,MONTH,WEEK",
    periods_w2: str = "MONTH,WEEK,DAY",
    periods_w3: str = "WEEK,DAY,30F",
    periods_w4: str = "DAY,30F,5F",
    count: int = 800,
    count_w1: int | None = None,
    count_w2: int | None = None,
    count_w3: int | None = None,
    count_w4: int | None = None,
    cutoff_date: str | None = None,
    force_refresh: bool = False,
    include_merged: bool = False,
    include_levels: bool = False,
) -> dict[str, Any]:
    """极速四窗口立体共振分析：统一调度底层所有独立周期K线与次级别缓存，并发秒出4窗图表。

    将原先4个独立HTTP请求、重复拉取与排队争用优化为单次全并行流水线，大幅提升四分屏看盘出图速度。
    """
    clean_code = _normalize_chanlun_symbol(code)
    clean_cutoff = str(cutoff_date).strip() if cutoff_date and str(cutoff_date).strip() else None

    win_counts = {
        "left": int(count_w1) if count_w1 else int(count),
        "w2": int(count_w2) if count_w2 else int(count),
        "right": int(count_w3) if count_w3 else int(count),
        "w4": int(count_w4) if count_w4 else int(count),
    }

    # 高速内存缓存检查：历史回溯或同参数重复请求 0ms 瞬间直出
    cache_key = (
        clean_code,
        periods_w1,
        periods_w2,
        periods_w3,
        periods_w4,
        win_counts["left"],
        win_counts["w2"],
        win_counts["right"],
        win_counts["w4"],
        clean_cutoff,
        bool(include_merged),
        bool(include_levels),
    )
    if not force_refresh:
        with _QUAD_RESONANCE_CACHE_LOCK:
            if cache_key in _QUAD_RESONANCE_CACHE:
                cached_time, _w, cached_res = _QUAD_RESONANCE_CACHE[cache_key]
                if time.time() - cached_time < 300.0:
                    _QUAD_RESONANCE_CACHE.move_to_end(cache_key)
                    return cached_res

    windows_config = {
        "left": periods_w1,
        "w2": periods_w2,
        "right": periods_w3,
        "w4": periods_w4,
    }

    # 1. 搜集4个窗口全部唯一周期集合，并按各窗口独立 K 线根数计算每个周期所需深度（避免单窗 12000 拖慢全部4窗）
    unique_periods: list[str] = []
    period_req_count: dict[str, int] = {}
    for w_key, p_str in windows_config.items():
        p_triple = parse_three_periods(p_str)
        w_cnt = win_counts[w_key]
        low_p_w = p_triple[2]
        for p in p_triple:
            if p not in unique_periods:
                unique_periods.append(p)
        # 基准小周期严格遵循该窗口选择的根数，中/高级别保证覆盖跨度即可
        period_req_count[low_p_w] = max(period_req_count.get(low_p_w, 800), w_cnt)
        if low_p_w in ("1F", "1M"):
            cover_days = w_cnt / 240.0
        elif low_p_w in ("5F", "5M"):
            cover_days = w_cnt / 48.0
        elif low_p_w in ("15F", "15M"):
            cover_days = w_cnt / 16.0
        elif low_p_w in ("30F", "30M"):
            cover_days = w_cnt / 8.0
        elif low_p_w in ("60F", "60M"):
            cover_days = w_cnt / 4.0
        else:
            cover_days = float(w_cnt)
        for p in (p_triple[1], p_triple[0]):
            if p in ("5F", "5M"):
                need_p = max(800, min(int(cover_days * 48 + 350), 6000))
            elif p in ("15F", "15M"):
                need_p = max(800, min(int(cover_days * 16 + 250), 4000))
            elif p in ("30F", "30M"):
                need_p = max(800, min(int(cover_days * 8 + 200), 3000))
            elif p in ("60F", "60M", "120F", "120M"):
                need_p = max(500, min(int(cover_days * 4 + 150), 1500))
            elif p in ("DAY", "D"):
                need_p = max(350, min(int(cover_days + 150), 800))
            elif p in ("WEEK", "W"):
                need_p = 350
            elif p in ("MONTH", "M"):
                need_p = 120
            else:
                need_p = 60
            period_req_count[p] = max(period_req_count.get(p, 0), need_p)

    # 提前解析 cutoff_dt，便于在并行拉取周期K线时自动补足历史深度，防止回溯至较早日期时分钟线落空
    quad_cutoff_dt: Any = None
    if clean_cutoff:
        try:
            parsed_dt = pd.to_datetime(clean_cutoff)
            if len(clean_cutoff) <= 10 or (" " not in clean_cutoff and "T" not in clean_cutoff):
                quad_cutoff_dt = parsed_dt.replace(hour=23, minute=59, second=59)
            else:
                quad_cutoff_dt = parsed_dt
        except Exception:
            quad_cutoff_dt = None

    # 2. 并行预获取全部唯一周期的 K 线（单次网络 IO，写入统一缓存）
    _QUAD_MIN_PERIODS = ("5F", "5M", "1F", "1M", "15F", "15M", "30F", "30M", "60F", "60M", "120F", "120M")

    def _period_keep_count(p_name: str) -> tuple[int, int]:
        req_c = period_req_count.get(p_name, max(count, 800))
        if p_name in ("SEASON", "QUARTER"):
            return 60, 60
        if p_name == "MONTH":
            return 120, 120
        if p_name == "WEEK":
            return 350, 350
        if p_name in _QUAD_MIN_PERIODS:
            return min(max(req_c, 800), 12000), 12000
        return min(max(req_c, 800), 3200), 3200

    def _fetch_p(p_name: str) -> tuple[str, pd.DataFrame]:
        spec = PERIOD_SPECS[p_name]
        base_cnt, max_cap = _period_keep_count(p_name)

        fetch_cnt = (
            _calc_backtrack_fetch_count(p_name, base_cnt, quad_cutoff_dt, max_cap)
            if quad_cutoff_dt is not None
            else base_cnt
        )

        if not force_refresh:
            with _RESONANCE_CACHE_LOCK:
                if (clean_code, p_name) in _RESONANCE_RAW_KLINE_CACHE:
                    c_time, c_df = _RESONANCE_RAW_KLINE_CACHE[(clean_code, p_name)]
                    if c_df is not None and not c_df.empty:
                        is_full = bool(getattr(c_df, "attrs", {}).get("full_history", False))
                        if (quad_cutoff_dt is not None or (time.time() - c_time < 300.0)) and (len(c_df) >= fetch_cnt or is_full):
                            if quad_cutoff_dt is not None:
                                return p_name, c_df.copy()
                            return p_name, (c_df.iloc[-base_cnt:].copy().reset_index(drop=True) if len(c_df) > base_cnt else c_df.copy())

            disk_cache = get_global_kline_disk_cache()
            cached_df = disk_cache.read_cached(clean_code, p_name)
            if cached_df is not None and not cached_df.empty:
                is_full_disk = bool(getattr(cached_df, "attrs", {}).get("full_history", False))
                if (len(cached_df) >= fetch_cnt or is_full_disk) and disk_cache.is_up_to_date(cached_df, p_name):
                    _put_raw_kline_cache((clean_code, p_name), time.time(), cached_df)
                    if quad_cutoff_dt is not None:
                        return p_name, cached_df.copy()
                    return p_name, (cached_df.iloc[-base_cnt:].copy().reset_index(drop=True) if len(cached_df) > base_cnt else cached_df.copy())

        df = fetch_security_kline(clean_code, category=spec["market_cat"], count=fetch_cnt, force_refresh=force_refresh)
        if df is not None and not df.empty:
            if len(df) < fetch_cnt and fetch_cnt >= 1000:
                df.attrs["full_history"] = True
            try:
                get_global_kline_disk_cache().write_cached(clean_code, p_name, df)
            except Exception:
                pass
            _put_raw_kline_cache((clean_code, p_name), time.time(), df, force=force_refresh)
        else:
            df = pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume", "amount"])
        return p_name, df

    raw_dfs: dict[str, pd.DataFrame] = {}
    with ThreadPoolExecutor(max_workers=min(len(unique_periods), 6)) as pool:
        for p_name, df in pool.map(_fetch_p, unique_periods):
            raw_dfs[p_name] = df

    # 保持全量母序列完整无损，供前端时间轴与逐周期回溯使用
    cutoff_dfs: dict[str, pd.DataFrame] = {}
    if quad_cutoff_dt is not None:
        try:
            for p_name, df_cur in raw_dfs.items():
                if not df_cur.empty and "datetime" in df_cur.columns:
                    dts = pd.to_datetime(df_cur["datetime"].astype(str))
                    sub_df = df_cur[dts <= quad_cutoff_dt].copy().reset_index(drop=True)
                    if len(sub_df) < 15:
                        sub_df = df_cur.iloc[:min(len(df_cur), 30)].copy().reset_index(drop=True)
                    p_keep, _ = _period_keep_count(p_name)
                    if len(sub_df) > p_keep:
                        sub_df = sub_df.iloc[-p_keep:].copy().reset_index(drop=True)
                    cutoff_dfs[p_name] = sub_df
                else:
                    cutoff_dfs[p_name] = df_cur.copy()
        except Exception as e:
            logger.debug("四窗口截断处理异常 %s: %s", clean_code, e)
            cutoff_dfs = {k: v.copy() for k, v in raw_dfs.items()}
    else:
        cutoff_dfs = {k: v.copy() for k, v in raw_dfs.items()}

    # 3. 单次并行解析唯一周期的 ChanlunAnalyser（结合单周期签名缓存：5F 逐根回放时季/月/周/日/30F 0ms 复用！）
    cutoff_sigs: dict[str, tuple[Any, ...]] = {p: _df_signature(cutoff_dfs.get(p)) for p in unique_periods}
    raw_sigs: dict[str, tuple[Any, ...]] = {p: _df_signature(raw_dfs.get(p)) for p in unique_periods}

    def _ana_p(p_name: str) -> tuple[str, ChanlunResult]:
        df = cutoff_dfs.get(p_name)
        if df is None:
            df = pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume", "amount"])
        slot_key = (clean_code, p_name)
        cur_sig = cutoff_sigs[p_name]
        with _PERIOD_CHANLUN_RESULT_LOCK:
            cached_slot = _PERIOD_CHANLUN_RESULT_CACHE.get(slot_key)
            if cached_slot is not None and cached_slot[0] == cur_sig:
                _PERIOD_CHANLUN_RESULT_CACHE.move_to_end(slot_key)
                return p_name, cached_slot[1]
        res = ChanlunAnalyser(code=clean_code, frequency=PERIOD_SPECS[p_name]["chan_freq"]).process_klines(df)
        with _PERIOD_CHANLUN_RESULT_LOCK:
            _PERIOD_CHANLUN_RESULT_CACHE[slot_key] = (cur_sig, res)
            _PERIOD_CHANLUN_RESULT_CACHE.move_to_end(slot_key)
            while len(_PERIOD_CHANLUN_RESULT_CACHE) > MAX_PERIOD_RESULT_ENTRIES:
                _PERIOD_CHANLUN_RESULT_CACHE.popitem(last=False)
        return p_name, res

    shared_results: dict[str, ChanlunResult] = {}
    with ThreadPoolExecutor(max_workers=min(len(unique_periods), 6)) as pool:
        for p_name, res in pool.map(_ana_p, unique_periods):
            shared_results[p_name] = res

    # 4. 4 窗口并发拼装（未变动的窗口按槽位直接复用，且 5F 变动窗口单槽覆写零内存堆积）
    def _assemble_window(item: tuple[str, str]) -> tuple[str, dict[str, Any]]:
        win_key, win_periods = item
        p_triple = parse_three_periods(win_periods)
        low_p_w = p_triple[2]
        win_slot_key = (clean_code, tuple(p_triple), win_counts[win_key])
        win_sig = (
            bool(quad_cutoff_dt is not None),
            bool(include_merged),
            bool(include_levels),
            tuple(cutoff_sigs.get(p, (0, "", "", 0.0)) for p in p_triple),
            raw_sigs.get(low_p_w, (0, "", "", 0.0)),
        )
        if not force_refresh:
            with _WINDOW_ASSEMBLE_LOCK:
                cached_slot = _WINDOW_ASSEMBLE_CACHE.get(win_slot_key)
                if cached_slot is not None and cached_slot[0] == win_sig:
                    _WINDOW_ASSEMBLE_CACHE.move_to_end(win_slot_key)
                    return win_key, cached_slot[1]

        data = analyze_multi_period_resonance(
            code=clean_code,
            periods=win_periods,
            count=win_counts[win_key],
            cutoff_date=cutoff_date,
            force_refresh=False,
            precomputed_results=shared_results,
            precomputed_dfs=cutoff_dfs,
            full_timeline_dfs=raw_dfs,
            include_merged=include_merged,
            include_levels=include_levels,
            cache_result=False,
        )
        with _WINDOW_ASSEMBLE_LOCK:
            _WINDOW_ASSEMBLE_CACHE[win_slot_key] = (win_sig, data)
            _WINDOW_ASSEMBLE_CACHE.move_to_end(win_slot_key)
            while len(_WINDOW_ASSEMBLE_CACHE) > MAX_WINDOW_ASSEMBLE_ENTRIES:
                _WINDOW_ASSEMBLE_CACHE.popitem(last=False)
        return win_key, data

    windows_data: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for win_key, data in pool.map(_assemble_window, windows_config.items()):
            windows_data[win_key] = data

    stock_name = get_stock_name(clean_code) or "标的资产"
    board_name = "--"
    board_code = ""
    try:
        from easy_tdx.web.routers.quotes import _resolve_stock_board_info
        b_info = _resolve_stock_board_info(clean_code, clean_code)
        board_name = b_info.get("board_name") or "--"
        board_code = b_info.get("board_code") or ""
    except Exception:
        pass

    # 确保各个窗口返回中也携带 board_name 与 board_code
    for w_data in windows_data.values():
        if isinstance(w_data, dict):
            w_data.setdefault("board_name", board_name)
            w_data.setdefault("board_code", board_code)
            if "summary" in w_data and isinstance(w_data["summary"], dict):
                w_data["summary"].setdefault("board_name", board_name)
                w_data["summary"].setdefault("board_code", board_code)

    result_data = {
        "status": "success",
        "code": clean_code,
        "name": stock_name,
        "board_name": board_name,
        "board_code": board_code,
        "windows": windows_data,
    }
    quad_bars = sum(
        max(1, len((w.get("unified_chart") or {}).get("dates") or []))
        for w in windows_data.values()
        if isinstance(w, dict)
    )
    evicted_quad_bars = 0
    with _QUAD_RESONANCE_CACHE_LOCK:
        _QUAD_RESONANCE_CACHE[cache_key] = (time.time(), quad_bars, result_data)
        _QUAD_RESONANCE_CACHE.move_to_end(cache_key)
        total_q_bars = sum(v[1] for v in _QUAD_RESONANCE_CACHE.values())
        while len(_QUAD_RESONANCE_CACHE) > 1 and (
            len(_QUAD_RESONANCE_CACHE) > MAX_QUAD_CACHE_ENTRIES
            or total_q_bars > MAX_QUAD_CACHE_BARS
        ):
            _, (_, ew, _) = _QUAD_RESONANCE_CACHE.popitem(last=False)
            total_q_bars -= ew
            evicted_quad_bars += ew
    if evicted_quad_bars:
        _maybe_gc_after_evict(evicted_quad_bars)

    return result_data

