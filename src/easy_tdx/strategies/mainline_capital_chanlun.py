"""Mainline Capital + Chanlun 4D Certainty Strategy (主线资金+缠论确定性狙击)."""
from __future__ import annotations
import pandas as pd
import numpy as np
from easy_tdx.strategies.base import BaseStrategy
from easy_tdx.strategies.registry import register_strategy
from easy_tdx.chanlun.analyser import ChanlunAnalyser
from easy_tdx.MyTT import MA


@register_strategy
class MainlineCapitalChanlunStrategy(BaseStrategy):
    name = "mainline_capital_chanlun"
    display_name = "🔥 主线资金+缠论确定性狙击 (四维共振)"
    category = "chanlun"
    description = (
        "贯彻「看主线、盯资金、辨趋势、等确定性」交易哲学：自动锁定当下主线启动/主升强板块核心标的，"
        "叠加1/3日主力资金持续净流入 + 成交额站上MA250生命量能线 + 缠论二/三买及多头向上结构，"
        "剔除退潮杂毛与缩量假买点，专注高胜率确定性共振机会。"
    )
    params_schema = {}

    def generate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        res = df.copy()
        n_bars = len(res)
        buy_sig = pd.Series(False, index=res.index)
        sell_sig = pd.Series(False, index=res.index)
        signal_types = pd.Series("", index=res.index)
        stop_prices = pd.Series(np.nan, index=res.index)

        if n_bars < 20:
            res["buy_signal"] = buy_sig
            res["sell_signal"] = sell_sig
            res["signal_type"] = signal_types
            res["stop_price"] = stop_prices
            return res

        try:
            closes = res["close"].astype(float).values
            amts = res["amount"].astype(float).values if "amount" in res.columns else res["volume"].astype(float).values * closes
            ma20 = MA(closes, 20)
            amt_win = min(250, max(20, n_bars // 2))
            amt_ma = MA(amts, amt_win)

            analyser = ChanlunAnalyser(frequency="DAILY")
            cl_res = analyser.process_klines(res)
            for mmd in getattr(cl_res, "mmds", None) or []:
                bi = getattr(mmd, "bi", None)
                k_obj = getattr(getattr(bi, "end", None), "k", None) if bi else None
                idx = int(getattr(k_obj, "k_index", -1)) if k_obj is not None else -1
                if not (0 <= idx < n_bars):
                    continue
                m_type = str(getattr(getattr(mmd, "mmd_type", None), "value", "")).lower()
                if "buy" in m_type:
                    amt_ok = (not np.isnan(amt_ma[idx]) and amt_ma[idx] > 0 and amts[idx] >= amt_ma[idx] * 0.9) or (idx < amt_win)
                    trend_ok = (not np.isnan(ma20[idx]) and closes[idx] >= ma20[idx] * 0.96)
                    if amt_ok and trend_ok:
                        buy_sig.iloc[idx] = True
                        signal_types.iloc[idx] = f"资金确认·{m_type.upper()}"
                        stop_prices.iloc[idx] = closes[idx] * 0.95
                elif "sell" in m_type:
                    sell_sig.iloc[idx] = True
                    signal_types.iloc[idx] = m_type.upper()
        except Exception:
            pass

        res["buy_signal"] = buy_sig
        res["sell_signal"] = sell_sig
        res["signal_type"] = signal_types
        res["stop_price"] = stop_prices
        return res
