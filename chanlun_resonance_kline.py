#!/usr/bin/env python3
"""
缠论理论多周期共振买卖点 K线图分析系统 (Python 脚本)
========================================================================

支持周期：
    月线 (MONTH) | 周线 (WEEK) | 日线 (DAY) | 120F (120分钟) |
    60F (60分钟) | 30F (30分钟) | 15F (15分钟) | 5F (5分钟)

默认周期组合：
    日线 (DAY) + 30F (30分钟) + 5F (5分钟)
    （用户可通过 --periods 参数自由指定任意 3 个周期的立体共振分析）

核心设计（全新升级）：
1. 【以最小周期K线为基准，将 3 个周期画在同一图片中 (同图立体呈现)】：
   - 底图：以选定的最小周期（默认 5F 分钟线，保证3000周期）的每一根真实 K 线作为主水平坐标轴基准；
   - 大级别 (如日线)：鲜亮洋红粗折线 (实线厚笔) + 紫色半透明宏观中枢箱体 + [日]买卖点；
   - 中级别 (如30F)：亮青色中粗折线 (波段笔) + 青蓝半透明中枢箱体 + [30F]买卖点；
   - 小级别 (如5F)：金黄色细折线 (微观笔) + 琥珀橙半透明微观中枢 + 1B/2B/3B买卖点；
   - 三周期共振：贯穿主副图的荧光垂直穿透光柱 + 极具辨识度的黄金/霓虹星形大徽章：
     「★ [日·30F·5F] 三周期共振买点 (AAA级) ¥XX.XX」
   - 副图：基准小周期的 MACD 动能图 (DIF/DEA/红绿柱)，与各周期笔背驰直接印证。

2. 三周期立体共振买卖点引擎 (Three-Period Resonance Engine)：
   - 大级别 (宏观趋势定方向)：周线/月线确定大方向，处于向上笔、底背驰或大级别买点区间；
   - 中级别 (波段形态定走势)：日线/60F 确定波段结构，形成中枢震荡、突破或回踩确立；
   - 小级别 (微观入场定买点 - 区间套)：30F/15F/5F 精准捕捉底背驰、二买启动或三买爆发点。
   - 评级分类：AAA级 (全同构顶级共振，如全一买/全二买/全三买)、AA级 (复合强共振)、A级 (立体趋势共振)。

3. 双模图表可视化：
   - 默认模式：以最小周期为基准，将 3 个级别画在同一张高清暗黑专业金融 K 线图中 (PNG)；
   - 分屏模式 (--split)：亦可选择分 3 个独立子面板并列排布；
   - 交互式 HTML 报告 (--html)：内置 ECharts 联动缩放与十字光标，图例可一键切换开启/隐藏周线笔、日线笔、30F笔与中枢。

使用示例：
    # 1. 默认参数 (以 30F 为基准，同图画周线/日线/30F 三级笔与中枢)
    python chanlun_resonance_kline.py --code 000001

    # 2. 自选三个周期：日线 + 60分钟 + 15分钟 (以 15F 为基准画同图)
    python chanlun_resonance_kline.py --code 600519 --periods DAY,60F,15F

    # 3. 宏观长线周期：月线 + 周线 + 日线 (以 日线 为基准画同图)
    python chanlun_resonance_kline.py --code 300750 --periods MONTH,WEEK,DAY

    # 4. 生成交互式 HTML 网页并在浏览器中查看
    python chanlun_resonance_kline.py --code 000001 --html --show
"""

from __future__ import annotations

import argparse
import bisect
import io
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

# Windows UTF-8 控制台兼容
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# 将工程 src 目录加入模块搜索路径
PROJECT_ROOT = Path(__file__).resolve().parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from easy_tdx.chanlun.analyser import ChanlunAnalyser, ChanlunResult
from easy_tdx.chanlun.types import BI, FX, MMD, ZS, Direction, FXType, MMDType
from easy_tdx.market_data import fetch_security_kline
from easy_tdx.stock_lookup import get_stock_name
from easy_tdx.MyTT import RSI, KDJ, EXPMA

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("chanlun_resonance")

# ==============================================================================
# 1. 周期规范与定义
# ==============================================================================

PERIOD_SPECS: dict[str, dict[str, Any]] = {
    "SEASON": {
        "aliases": ["SEASON", "QUARTER", "QUARTERLY", "季线", "季", "Q"],
        "weight": 90,
        "market_cat": "SEASON",
        "chan_freq": "quarterly",
        "label": "季线 (SEASON)",
        "short_name": "季线",
        "date_fmt": "%Y-%m",
    },
    "MONTH": {
        "aliases": ["MONTH", "MONTHLY", "月线", "月", "M"],
        "weight": 80,
        "market_cat": "MONTH",
        "chan_freq": "monthly",
        "label": "月线 (MONTH)",
        "short_name": "月线",
        "date_fmt": "%Y-%m",
    },
    "WEEK": {
        "aliases": ["WEEK", "WEEKLY", "周线", "周", "W"],
        "weight": 70,
        "market_cat": "WEEK",
        "chan_freq": "weekly",
        "label": "周线 (WEEK)",
        "short_name": "周线",
        "date_fmt": "%Y-%m-%d",
    },
    "DAY": {
        "aliases": ["DAY", "DAILY", "日线", "日", "D"],
        "weight": 60,
        "market_cat": "DAY",
        "chan_freq": "daily",
        "label": "日线 (DAY)",
        "short_name": "日线",
        "date_fmt": "%Y-%m-%d",
    },
    "120F": {
        "aliases": ["120F", "120M", "120MIN", "120", "120分钟", "2H"],
        "weight": 50,
        "market_cat": "120M",
        "chan_freq": "120min",
        "label": "120分钟 (120F)",
        "short_name": "120F",
        "date_fmt": "%m-%d %H:%M",
    },
    "60F": {
        "aliases": ["60F", "60M", "60MIN", "60", "60分钟", "1H"],
        "weight": 40,
        "market_cat": "60M",
        "chan_freq": "60min",
        "label": "60分钟 (60F)",
        "short_name": "60F",
        "date_fmt": "%m-%d %H:%M",
    },
    "30F": {
        "aliases": ["30F", "30M", "30MIN", "30", "30分钟"],
        "weight": 30,
        "market_cat": "30M",
        "chan_freq": "30min",
        "label": "30分钟 (30F)",
        "short_name": "30F",
        "date_fmt": "%m-%d %H:%M",
    },
    "15F": {
        "aliases": ["15F", "15M", "15MIN", "15", "15分钟"],
        "weight": 20,
        "market_cat": "15M",
        "chan_freq": "15min",
        "label": "15分钟 (15F)",
        "short_name": "15F",
        "date_fmt": "%m-%d %H:%M",
    },
    "5F": {
        "aliases": ["5F", "5M", "5MIN", "5", "5分钟"],
        "weight": 10,
        "market_cat": "5M",
        "chan_freq": "5min",
        "label": "5分钟 (5F)",
        "short_name": "5F",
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
        f"{', '.join(PERIOD_SPECS.keys())} (或中文如 月线/周线/日线/120F/60F/30F/15F/5F)"
    )


def parse_three_periods(periods_str: str | None = None) -> list[str]:
    """解析并校验 3 个周期，按大级别到小级别自动排序返回。"""
    if not periods_str:
        return ["DAY", "30F", "5F"]

    parts = [p.strip() for p in str(periods_str).replace("，", ",").split(",") if p.strip()]
    if len(parts) != 3:
        raise ValueError(f"必须恰好指定 3 个周期，当前输入了 {len(parts)} 个: {periods_str}")

    normalized = [normalize_period(p) for p in parts]
    if len(set(normalized)) != 3:
        raise ValueError(f"选择的 3 个周期不能重复: {normalized}")

    # 按照权重从大到小排序（大级别在上，小级别为底图基准）
    sorted_periods = sorted(normalized, key=lambda k: PERIOD_SPECS[k]["weight"], reverse=True)
    return sorted_periods


def _to_dt(val: Any) -> datetime:
    """安全将任意时间格式 (str, pd.Timestamp, datetime) 转为 Python datetime。"""
    if isinstance(val, datetime):
        return val
    if isinstance(val, pd.Timestamp):
        return val.to_pydatetime()
    try:
        return pd.to_datetime(str(val)).to_pydatetime()
    except Exception:
        return datetime.now()


def _fmt_dt(val: Any, is_intraday: bool = False) -> str:
    """安全格式化日期。"""
    dt = _to_dt(val)
    return dt.strftime("%Y-%m-%d %H:%M") if is_intraday else dt.strftime("%Y-%m-%d")


# ==============================================================================
# 2. 三周期立体共振买卖点引擎
# ==============================================================================


# 复用 easy_tdx.chanlun.resonance 中的优化版共振计算引擎与数据模型
# 包括：各周期动态买卖点回溯窗口、共振信号去重、更精确的多空买卖点研判与评级
from easy_tdx.chanlun.resonance import (
    PeriodState,
    ResonanceSignal,
    ThreePeriodResonanceEngine,
)



_FONT_SETUP_DONE = False


def setup_chinese_font() -> None:
    """跨平台自适应检测中文字体并抑制 matplotlib 字体检索告警。"""
    global _FONT_SETUP_DONE
    if _FONT_SETUP_DONE:
        return

    import logging
    # 彻底抑制 matplotlib.font_manager 刷屏告警
    logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)
    logging.getLogger("matplotlib").setLevel(logging.WARNING)

    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    # 跨平台中文字体候选池 (macOS / Windows / Linux)
    candidates = [
        # macOS 常见字体
        "Hiragino Sans GB",
        "PingFang SC",
        "Heiti SC",
        "STHeiti",
        "Songti SC",
        "Arial Unicode MS",
        "Apple LiGothic Medium",
        # Windows 常见字体
        "Microsoft YaHei",
        "SimHei",
        "SimSun",
        "KaiTi",
        # Linux 常见字体
        "Noto Sans CJK SC",
        "WenQuanYi Micro Hei",
        "WenQuanYi Zen Hei",
        "DejaVu Sans",
    ]

    try:
        installed = {f.name for f in font_manager.fontManager.ttflist}
        available = [f for f in candidates if f in installed]
        if available:
            plt.rcParams["font.sans-serif"] = available + ["sans-serif"]
        else:
            plt.rcParams["font.sans-serif"] = candidates + ["sans-serif"]
    except Exception:
        plt.rcParams["font.sans-serif"] = candidates + ["sans-serif"]

    plt.rcParams["axes.unicode_minus"] = False
    _FONT_SETUP_DONE = True


class ChanlunUnifiedResonancePlotter:
    """以最小周期 K 线为基准，将 3 个周期的 K 线、笔、中枢及共振买卖点画在同一张图片中。"""

    def __init__(
        self,
        code: str,
        name: str,
        periods: list[str],  # [High, Mid, Low]
        dfs: dict[str, pd.DataFrame],
        results: dict[str, ChanlunResult],
        resonances: list[ResonanceSignal],
        include_sub: bool = True,
    ):
        self.code = code
        self.name = name
        self.periods = periods
        self.p_high = periods[0]
        self.p_mid = periods[1]
        self.p_low = periods[2]  # 基准最小周期
        self.dfs = dfs
        self.results = results
        self.resonances = resonances
        self.include_sub = include_sub

    def _map_pivot_to_base(
        self,
        dt_val: Any,
        val: float,
        is_high: bool,
        period_key: str,
        base_df: pd.DataFrame,
        base_dts: pd.Series,
        fx_obj: Any = None,
    ) -> int:
        """将较高级别的笔分型端点精确对齐映射到基准小周期的某根 K 线索引。"""
        p_dt = _to_dt(dt_val)
        n_bars = len(base_df)
        if n_bars == 0:
            return 0
        if p_dt < base_dts.iloc[0]:
            return -1
        if p_dt > base_dts.iloc[-1]:
            return n_bars - 1

        anchor_dt = p_dt
        if fx_obj is not None and hasattr(fx_obj, "k") and hasattr(fx_obj.k, "klines") and fx_obj.k.klines:
            for raw_k in fx_obj.k.klines:
                raw_target = raw_k.high if is_high else raw_k.low
                if abs(raw_target - val) < 1e-4:
                    anchor_dt = _to_dt(raw_k.date)
                    break

        p_upper = period_key.upper()
        if p_upper in ("MONTH", "M"):
            mask = (base_dts.dt.year == anchor_dt.year) & (base_dts.dt.month == anchor_dt.month)
        elif p_upper in ("WEEK", "W"):
            w_start = (anchor_dt - pd.Timedelta(days=6)).date()
            w_end = (anchor_dt + pd.Timedelta(days=1)).date()
            mask = (base_dts.dt.date >= w_start) & (base_dts.dt.date <= w_end)
        elif p_upper in ("DAY", "D"):
            mask = base_dts.dt.date == anchor_dt.date()
        else:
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

            t_min = anchor_dt - pd.Timedelta(minutes=delta_m + 5)
            t_max = anchor_dt + pd.Timedelta(minutes=5)
            mask = (base_dts >= t_min) & (base_dts <= t_max)

        if mask is not None:
            idxs = np.where(mask)[0]
            if len(idxs) > 0:
                target_col = "high" if is_high else "low"
                sub_vals = base_df[target_col].iloc[idxs].values
                diffs = np.abs(sub_vals - val)
                if np.min(diffs) < 1e-3:
                    match_positions = np.where(diffs < 1e-3)[0]
                    return int(idxs[match_positions[0]])
                elif is_high:
                    return int(idxs[np.argmax(sub_vals)])
                else:
                    return int(idxs[np.argmin(sub_vals)])

        diffs = np.abs((base_dts - anchor_dt).dt.total_seconds().values)
        return int(np.argmin(diffs))

    def plot(self, save_path: str | Path | None = None, show: bool = False) -> Path | None:
        """在单张画板中绘制同图多周期立体嵌套图。"""
        import matplotlib
        if not show:
            matplotlib.use("Agg")
        import matplotlib.patches as patches
        import matplotlib.pyplot as plt

        setup_chinese_font()

        base_df = self.dfs[self.p_low].copy()
        base_res = self.results[self.p_low]
        res_mid = self.results[self.p_mid]
        res_high = self.results[self.p_high]

        n_total_bars = len(base_df)
        if n_total_bars == 0:
            logger.warning("基准最小周期数据为空，无法绘图")
            return None

        # ----------------------------------------------------------------------
        # 智能聚焦：大周期 (日K) 保留有且仅有最新一笔日线笔
        # 以日线最后一笔的起点对齐截取，彻底杜绝历史多余笔的视觉干扰，保证走势清晰
        # ----------------------------------------------------------------------
        cut_idx = 0
        latest_high_bi = res_high.bis[-1] if (hasattr(res_high, "bis") and res_high.bis) else None

        if latest_high_bi is not None:
            target_start_dt = latest_high_bi.start.k.date
            dt_series = pd.to_datetime(base_df["datetime"], format="mixed")
            matched_idxs = np.where(dt_series >= pd.to_datetime(target_start_dt, format="mixed"))[0]
            if len(matched_idxs) > 0:
                # 左侧预留 15 根小周期安全余量，保证日线笔起点端点清晰可见且不顶格
                cut_idx = max(0, matched_idxs[0] - 15)
                if len(base_df) - cut_idx >= 30:
                    base_df = base_df.iloc[cut_idx:].copy().reset_index(drop=True)
                else:
                    cut_idx = 0

        n_bars = len(base_df)
        base_dts = pd.to_datetime(base_df["datetime"], format="mixed", errors="coerce")

        # 画布尺寸：带副图高 15.6 吋，不带副图高 11.5 吋
        if self.include_sub:
            fig = plt.figure(figsize=(18, 15.6), facecolor="#131722")
            gs = fig.add_gridspec(
                2,
                1,
                height_ratios=[3.8, 1.0],
                hspace=0.06,
                left=0.04,
                right=0.96,
                top=0.93,
                bottom=0.05,
            )
            ax_main = fig.add_subplot(gs[0, 0])
            ax_main.set_facecolor("#181b27")
            ax_macd = fig.add_subplot(gs[1, 0])
            ax_macd.set_facecolor("#181b27")
        else:
            fig = plt.figure(figsize=(18, 11.5), facecolor="#131722")
            gs = fig.add_gridspec(
                1,
                1,
                left=0.04,
                right=0.96,
                top=0.91,
                bottom=0.06,
            )
            ax_main = fig.add_subplot(gs[0, 0])
            ax_main.set_facecolor("#181b27")
            ax_macd = None

        # ----------------------------------------------------------------------
        # 1. 绘制基准最小周期 K 线 (Candlesticks)
        # ----------------------------------------------------------------------
        bar_width = 0.5
        price_span = base_df["high"].max() - base_df["low"].min()
        min_body = price_span * 0.002 or 0.01
        offset = max(price_span * 0.04, 0.15)
        y_min = float(base_df["low"].min()) - offset * 3.2
        y_max = float(base_df["high"].max()) + offset * 3.2
        ax_main.set_ylim(bottom=y_min, top=y_max)

        for i in range(n_bars):
            row = base_df.iloc[i]
            op = float(row["open"])
            cl = float(row["close"])
            hi = float(row["high"])
            lo = float(row["low"])

            is_up = cl >= op
            c_color = "#f23645" if is_up else "#089981"

            ax_main.plot([i, i], [lo, hi], color=c_color, linewidth=1.1, zorder=3)
            body_y = min(op, cl)
            body_h = max(abs(cl - op), min_body)
            rect = patches.Rectangle(
                (i - bar_width / 2, body_y),
                bar_width,
                body_h,
                facecolor=c_color,
                edgecolor=c_color,
                linewidth=0.8,
                zorder=4,
            )
            ax_main.add_patch(rect)

        # ----------------------------------------------------------------------
        # 1.1 绘制 250 天移动平均线 (MA250 鲜红色，与线段粗细度相同)
        # ----------------------------------------------------------------------
        if n_bars >= 250:
            c_vals = base_df["close"].values
            ma250_line = pd.Series(c_vals).rolling(250).mean().values
            ax_main.plot(
                range(n_bars),
                ma250_line,
                color="#ff1f1f",
                linewidth=2.8,
                label="MA250",
                alpha=0.95,
                zorder=5,
            )

        # ----------------------------------------------------------------------
        # 2. 绘制大级别 (Level 1, 如日线) 笔、线段与中枢 (紫色走势)
        # ----------------------------------------------------------------------
        high_name = PERIOD_SPECS[self.p_high]["short_name"]
        c_high = "#c084fc"  # 紫色走势笔
        bg_high = "#7e22ce"

        # 大级别中枢
        for zs in res_high.zss:
            if not zs.start or not zs.end:
                continue
            # 若中枢完全在可视价格区间之外，跳过，避免高位历史中枢破坏图表纵横比
            if zs.zd > y_max or zs.zg < y_min:
                continue
            x_s = self._map_pivot_to_base(zs.start.k.date, zs.zd, False, self.p_high, base_df, base_dts)
            x_e = self._map_pivot_to_base(zs.end.k.date, zs.zg, True, self.p_high, base_df, base_dts)
            if x_e < 0 or x_s >= n_bars:
                continue
            x_s = max(0, x_s)
            x_e = min(n_bars - 1, x_e)
            zs_w = max(1.0, x_e - x_s)
            draw_zd = max(y_min, zs.zd)
            draw_zg = min(y_max, zs.zg)
            zs_h = max(0.01, draw_zg - draw_zd)

            rect = patches.Rectangle(
                (x_s, draw_zd),
                zs_w,
                zs_h,
                facecolor=bg_high,
                edgecolor=c_high,
                alpha=0.18,
                linestyle="-.",
                linewidth=1.6,
                zorder=2,
            )
            rect.set_clip_on(True)
            ax_main.add_patch(rect)
            if draw_zg <= y_max:
                ax_main.hlines(draw_zg, xmin=x_s, xmax=x_e, colors=c_high, linestyles="-.", linewidths=1.2, alpha=0.8, zorder=2)
            if draw_zd >= y_min:
                ax_main.hlines(draw_zd, xmin=x_s, xmax=x_e, colors=c_high, linestyles="-.", linewidths=1.2, alpha=0.8, zorder=2)
            mid_x = (x_s + x_e) / 2
            y_text = min(draw_zg, y_max - offset * 0.5)
            ax_main.text(mid_x, y_text, f"[{high_name}紫色中枢 {zs.zd:.2f}~{zs.zg:.2f}]", color=c_high, fontsize=8.5, ha="center", va="bottom", alpha=0.9, zorder=5, clip_on=True)

        # 2. 绘制大级别 (日线) 笔：保留有且仅有一笔大周期日线笔 (紫色粗实线)
        if res_high.bis:
            target_bi = res_high.bis[-1]
            s_is_high = target_bi.start.fx_type == FXType.DING
            e_is_high = target_bi.end.fx_type == FXType.DING
            s_idx = self._map_pivot_to_base(
                target_bi.start.k.date,
                target_bi.start.val,
                s_is_high,
                self.p_high,
                base_df,
                base_dts,
                fx_obj=target_bi.start,
            )
            e_idx = self._map_pivot_to_base(
                target_bi.end.k.date,
                target_bi.end.val,
                e_is_high,
                self.p_high,
                base_df,
                base_dts,
                fx_obj=target_bi.end,
            )
            s_c = max(0, min(n_bars - 1, s_idx))
            e_c = max(0, min(n_bars - 1, e_idx))

            if s_c != e_c:
                dir_arrow = "↘" if target_bi.start.val > target_bi.end.val else "↗"
                l_artist, = ax_main.plot(
                    [s_c, e_c],
                    [target_bi.start.val, target_bi.end.val],
                    color=c_high,
                    linewidth=3.8,
                    linestyle="-",
                    marker="o",
                    markersize=7.5,
                    markerfacecolor="#ffffff",
                    markeredgecolor=c_high,
                    alpha=0.95,
                    label=f"大级别 ({high_name}) 紫线笔",
                    zorder=8,
                )
                l_artist.set_clip_on(True)
                mid_x = (s_c + e_c) / 2
                mid_y = (target_bi.start.val + target_bi.end.val) / 2
                y_text = max(y_min + offset * 0.5, min(y_max - offset * 0.5, mid_y))
                ax_main.text(
                    mid_x,
                    y_text,
                    f"[{high_name}笔 {target_bi.start.val:.2f}→{target_bi.end.val:.2f} {dir_arrow}]",
                    color="#ffffff",
                    fontsize=9.0,
                    fontweight="bold",
                    ha="center",
                    va="center",
                    bbox=dict(
                        boxstyle="round,pad=0.28",
                        facecolor="#581c87",
                        edgecolor="#c084fc",
                        linewidth=1.2,
                        alpha=0.92,
                    ),
                    zorder=12,
                    clip_on=True,
                )

            # 若日线最新一笔已结束但距离现价还有空间，用虚线延伸到现价
            if e_c < n_bars - 1:
                last_close = float(base_df["close"].iloc[-1])
                l_ext, = ax_main.plot(
                    [e_c, n_bars - 1],
                    [target_bi.end.val, last_close],
                    color=c_high,
                    linewidth=2.5,
                    linestyle=":",
                    alpha=0.75,
                    zorder=7,
                )
                l_ext.set_clip_on(True)

        # ----------------------------------------------------------------------
        # 3. 绘制中级别 (Level 2, 次级别如30F) 笔与中枢 (花姐标准：黄色，中粗)
        # ----------------------------------------------------------------------
        mid_name = PERIOD_SPECS[self.p_mid]["short_name"]
        c_mid = "#facc15"  # 金黄色
        bg_mid = "#ca8a04"

        # 中级别中枢
        for zs in res_mid.zss:
            if not zs.start or not zs.end:
                continue
            if zs.zd > y_max or zs.zg < y_min:
                continue
            x_s = self._map_pivot_to_base(zs.start.k.date, zs.zd, False, self.p_mid, base_df, base_dts)
            x_e = self._map_pivot_to_base(zs.end.k.date, zs.zg, True, self.p_mid, base_df, base_dts)
            if x_e < 0 or x_s >= n_bars:
                continue
            x_s = max(0, x_s)
            x_e = min(n_bars - 1, x_e)
            zs_w = max(1.0, x_e - x_s)
            draw_zd = max(y_min, zs.zd)
            draw_zg = min(y_max, zs.zg)
            zs_h = max(0.01, draw_zg - draw_zd)

            rect = patches.Rectangle(
                (x_s, draw_zd),
                zs_w,
                zs_h,
                facecolor=bg_mid,
                edgecolor=c_mid,
                alpha=0.18,
                linestyle="--",
                linewidth=1.4,
                zorder=2,
            )
            rect.set_clip_on(True)
            ax_main.add_patch(rect)
            if draw_zg <= y_max:
                ax_main.hlines(draw_zg, xmin=x_s, xmax=x_e, colors=c_mid, linestyles="--", linewidths=1.0, alpha=0.8, zorder=2)
            if draw_zd >= y_min:
                ax_main.hlines(draw_zd, xmin=x_s, xmax=x_e, colors=c_mid, linestyles="--", linewidths=1.0, alpha=0.8, zorder=2)
            mid_x = (x_s + x_e) / 2
            y_text = max(draw_zd, y_min + offset * 0.5)
            ax_main.text(mid_x, y_text, f"[{mid_name}黄色中枢 {zs.zd:.2f}~{zs.zg:.2f}]", color=c_mid, fontsize=8.0, ha="center", va="top", alpha=0.9, zorder=5, clip_on=True)

        # 中级别笔
        mid_bi_pts = []
        prev_m_end = None
        for bi in res_mid.bis:
            s_is_high = bi.start.fx_type == FXType.DING
            e_is_high = bi.end.fx_type == FXType.DING
            s_idx = self._map_pivot_to_base(bi.start.k.date, bi.start.val, s_is_high, self.p_mid, base_df, base_dts, fx_obj=bi.start)
            e_idx = self._map_pivot_to_base(bi.end.k.date, bi.end.val, e_is_high, self.p_mid, base_df, base_dts, fx_obj=bi.end)
            if s_idx < 0 and e_idx < 0:
                continue
            s_clamp = prev_m_end if prev_m_end is not None else max(0, s_idx)
            e_clamp = max(0, min(n_bars - 1, e_idx))
            mid_bi_pts.append((s_clamp, bi.start.val, e_clamp, bi.end.val))
            prev_m_end = e_clamp

        for seg_i, (sx, sy, ex, ey) in enumerate(mid_bi_pts):
            lbl = f"次级别 ({mid_name}) 黄线笔" if seg_i == 0 else ""
            l_mid, = ax_main.plot(
                [sx, ex], [sy, ey],
                color=c_mid,
                linewidth=2.4,
                linestyle="-",
                marker="o",
                markersize=5.0,
                markerfacecolor="#ffffff",
                markeredgecolor=c_mid,
                alpha=0.92,
                label=lbl,
                zorder=8,
            )
            l_mid.set_clip_on(True)

        # ----------------------------------------------------------------------
        # 4. 绘制小级别 (Level 3, 基准 5F) 笔与中枢 (花姐标准：蓝色细线)
        # ----------------------------------------------------------------------
        low_name = PERIOD_SPECS[self.p_low]["short_name"]
        c_low = "#00e5ff"  # 青蓝色
        bg_low = "#0284c7"

        # 小级别中枢
        for zs in base_res.zss:
            if not zs.start or not zs.end:
                continue
            if zs.zd > y_max or zs.zg < y_min:
                continue
            s_idx = max(0, zs.start.k.k_index - cut_idx)
            e_idx = min(n_bars - 1, zs.end.k.k_index - cut_idx)
            if e_idx < 0 or s_idx >= n_bars or e_idx < s_idx:
                continue
            zs_w = max(1.0, e_idx - s_idx)
            draw_zd = max(y_min, zs.zd)
            draw_zg = min(y_max, zs.zg)
            zs_h = max(0.01, draw_zg - draw_zd)
            rect = patches.Rectangle(
                (s_idx, draw_zd),
                zs_w,
                zs_h,
                facecolor=bg_low,
                edgecolor="#38bdf8",
                alpha=0.20,
                linestyle=":",
                linewidth=1.2,
                zorder=2,
            )
            rect.set_clip_on(True)
            ax_main.add_patch(rect)
            if draw_zg <= y_max:
                ax_main.hlines(draw_zg, xmin=s_idx, xmax=e_idx, colors="#38bdf8", linestyles=":", linewidths=0.9, alpha=0.85, zorder=2)
            if draw_zd >= y_min:
                ax_main.hlines(draw_zd, xmin=s_idx, xmax=e_idx, colors="#38bdf8", linestyles=":", linewidths=0.9, alpha=0.85, zorder=2)
            mid_x = (s_idx + e_idx) / 2
            y_text = min(draw_zg, y_max - offset * 0.5)
            ax_main.text(mid_x, y_text, f"[{low_name}微观中枢]", color="#38bdf8", fontsize=7.5, ha="center", va="bottom", alpha=0.9, zorder=5, clip_on=True)

        # 小级别笔
        if base_res.bis:
            low_bi_x = []
            low_bi_y = []
            for bi in base_res.bis:
                s_i = bi.start.k.k_index
                if hasattr(bi.start.k, "klines") and bi.start.k.klines:
                    is_start_high = (bi.start.fx_type == FXType.DING)
                    for raw_k in bi.start.k.klines:
                        raw_target = raw_k.high if is_start_high else raw_k.low
                        if abs(raw_target - bi.start.val) < 1e-4:
                            s_i = raw_k.index
                            break
                s_i = s_i - cut_idx
                if s_i >= 0:
                    low_bi_x.append(s_i)
                    low_bi_y.append(bi.start.val)
            last_bi = base_res.bis[-1]
            e_i = last_bi.end.k.k_index
            if hasattr(last_bi.end.k, "klines") and last_bi.end.k.klines:
                is_end_high = (last_bi.end.fx_type == FXType.DING)
                for raw_k in last_bi.end.k.klines:
                    raw_target = raw_k.high if is_end_high else raw_k.low
                    if abs(raw_target - last_bi.end.val) < 1e-4:
                        e_i = raw_k.index
                        break
            e_i = e_i - cut_idx
            if e_i >= 0:
                low_bi_x.append(e_i)
                low_bi_y.append(last_bi.end.val)

            if len(low_bi_x) >= 2:
                l_low, = ax_main.plot(
                    low_bi_x,
                    low_bi_y,
                    color=c_low,
                    linewidth=1.5,
                    linestyle="-",
                    marker="o",
                    markersize=3.0,
                    markerfacecolor="#ffffff",
                    markeredgecolor=c_low,
                    alpha=0.90,
                    label=f"小级别 ({low_name}) 蓝线笔",
                    zorder=9,
                )
                l_low.set_clip_on(True)

        # ----------------------------------------------------------------------
        # 5. 绘制多级别买卖点标签 (小级别、次级别、大级别立体同图标注)
        # ----------------------------------------------------------------------
        # 5.1 大级别买卖点同图标注 (紫色胶囊)
        high_name = PERIOD_SPECS[self.p_high]["short_name"].replace("线", "")
        for mmd in (res_high.mmds or []):
            if not mmd.bi:
                continue
            idx = self._map_pivot_to_base(mmd.bi.end.k.date, mmd.bi.end.val, "buy" in mmd.mmd_type.value, self.p_high, base_df, base_dts)
            if 0 <= idx < n_bars:
                val = mmd.bi.end.val
                if val < y_min or val > y_max:
                    continue
                mtype = mmd.mmd_type.value
                is_buy = "buy" in mtype
                type_map = {
                    "1buy": f"[{high_name}] 1买(底背)",
                    "2buy": f"[{high_name}] 2买",
                    "3buy": f"[{high_name}] 3买",
                    "1sell": f"[{high_name}] 1卖(顶背)",
                    "2sell": f"[{high_name}] 2卖",
                    "3sell": f"[{high_name}] 3卖",
                }
                tag_name = type_map.get(mtype, f"[{high_name}] {mtype}")
                ax_main.annotate(
                    f"▲ {tag_name}" if is_buy else f"▼ {tag_name}",
                    xy=(idx, val),
                    xytext=(idx, val - offset * 2.0 if is_buy else val + offset * 2.0),
                    ha="center",
                    va="top" if is_buy else "bottom",
                    fontsize=8.5,
                    fontweight="bold",
                    color="#ffffff",
                    bbox=dict(boxstyle="round,pad=0.28", facecolor="#9333ea", edgecolor="#c084fc", linewidth=1.2, alpha=0.92),
                    arrowprops=dict(facecolor="#c084fc", edgecolor="#ffffff", shrink=0.1, width=0.9, headwidth=4.0),
                    zorder=11,
                    clip_on=True,
                )

        # 5.2 次级别买卖点同图标注 (金黄胶囊)
        mid_name = PERIOD_SPECS[self.p_mid]["short_name"].replace("线", "")
        for mmd in (res_mid.mmds or []):
            if not mmd.bi:
                continue
            idx = self._map_pivot_to_base(mmd.bi.end.k.date, mmd.bi.end.val, "buy" in mmd.mmd_type.value, self.p_mid, base_df, base_dts)
            if 0 <= idx < n_bars:
                val = mmd.bi.end.val
                if val < y_min or val > y_max:
                    continue
                mtype = mmd.mmd_type.value
                is_buy = "buy" in mtype
                type_map = {
                    "1buy": f"[{mid_name}] 1买(底背)",
                    "2buy": f"[{mid_name}] 2买",
                    "3buy": f"[{mid_name}] 3买",
                    "1sell": f"[{mid_name}] 1卖(顶背)",
                    "2sell": f"[{mid_name}] 2卖",
                    "3sell": f"[{mid_name}] 3卖",
                }
                tag_name = type_map.get(mtype, f"[{mid_name}] {mtype}")
                ax_main.annotate(
                    f"▲ {tag_name}" if is_buy else f"▼ {tag_name}",
                    xy=(idx, val),
                    xytext=(idx, val - offset * 1.5 if is_buy else val + offset * 1.5),
                    ha="center",
                    va="top" if is_buy else "bottom",
                    fontsize=8.0,
                    fontweight="bold",
                    color="#1e1b18" if is_buy else "#ffffff",
                    bbox=dict(boxstyle="round,pad=0.25", facecolor="#facc15" if is_buy else "#d97706", edgecolor="#ffffff", linewidth=1.2, alpha=0.92),
                    arrowprops=dict(facecolor="#facc15" if is_buy else "#d97706", edgecolor="#ffffff", shrink=0.1, width=0.8, headwidth=3.5),
                    zorder=10,
                    clip_on=True,
                )

        # 5.3 基准小级别买卖点标注 (仅标注近期关键微观买卖点，避免历史微观密集堆叠)
        low_name = PERIOD_SPECS[self.p_low]["short_name"].replace("线", "")
        # 筛选距离当前最新 150 根以内的小级别买卖点，或最近 5 个
        recent_mmds = [
            m for m in base_res.mmds
            if m.bi and (m.bi.end.k.k_index - cut_idx) >= max(0, n_bars - 180)
        ]
        if not recent_mmds and base_res.mmds:
            recent_mmds = base_res.mmds[-5:]

        for mmd in recent_mmds:
            if not mmd.bi:
                continue
            k_idx = mmd.bi.end.k.k_index - cut_idx
            if 0 <= k_idx < n_bars:
                val = mmd.bi.end.val
                if val < y_min or val > y_max:
                    continue
                mtype = mmd.mmd_type.value
                is_buy = "buy" in mtype
                type_map = {
                    "1buy": f"[{low_name}] 1买(底背)",
                    "2buy": f"[{low_name}] 2买",
                    "3buy": f"[{low_name}] 3买",
                    "1sell": f"[{low_name}] 1卖(顶背)",
                    "2sell": f"[{low_name}] 2卖",
                    "3sell": f"[{low_name}] 3卖",
                }
                short_tag = type_map.get(mtype, f"[{low_name}] {mtype}")

                c_tag = "#f23645" if is_buy else "#089981"
                ax_main.annotate(
                    f"▲ {short_tag}" if is_buy else f"▼ {short_tag}",
                    xy=(k_idx, val),
                    xytext=(k_idx, val - offset * 1.0 if is_buy else val + offset * 1.0),
                    ha="center",
                    va="top" if is_buy else "bottom",
                    fontsize=8.0,
                    fontweight="bold",
                    color="#ffffff",
                    bbox=dict(boxstyle="round,pad=0.22", facecolor=c_tag, edgecolor="#ffffff", linewidth=1.2, alpha=0.95),
                    arrowprops=dict(facecolor=c_tag, edgecolor="#ffffff", shrink=0.1, width=0.8, headwidth=3.5),
                    zorder=11,
                    clip_on=True,
                )

        # ----------------------------------------------------------------------
        # 6. 高亮标注三周期共振买卖点 (默认 disable，按需可展示)
        # ----------------------------------------------------------------------
        # 默认关闭主图共振信号图层，避免强遮挡K线走势

        # ----------------------------------------------------------------------
        # 7. 绘制副图成交额 (Amount，基准小级别，仅在 include_sub 为 True 时绘制)
        # ----------------------------------------------------------------------
        if self.include_sub and ax_macd is not None:
            amts = base_df["amount"].values if "amount" in base_df.columns else (base_df["volume"].values * base_df["close"].values)
            cl_arr = base_df["close"].values
            op_arr = base_df["open"].values
            amt_yi_vals = []
            for i in range(n_bars):
                amt_val = float(amts[i]) / 1e8 if (pd.notna(amts[i]) and float(amts[i]) > 0) else (float(base_df["volume"].iloc[i] * cl_arr[i]) / 1e8)
                amt_yi_vals.append(amt_val)
                c_amt = "#f23645" if cl_arr[i] >= op_arr[i] else "#089981"
                ax_macd.bar(i, amt_val, color=c_amt, width=0.5, alpha=0.85)

            if n_bars >= 250:
                amt_ma250 = pd.Series(amt_yi_vals).rolling(250).mean().values
                ax_macd.plot(range(n_bars), amt_ma250, color="#fbbf24", linewidth=1.3, label="MA250", zorder=5)
                ax_macd.legend(loc="upper left", facecolor="#181b27", edgecolor="#363c4e", fontsize=7.5, labelcolor="#fbbf24", framealpha=0.8)

            ax_macd.set_ylabel("成交额 (亿元)", color="#94a3b8", fontsize=8.5)
            ax_macd.tick_params(axis="y", labelcolor="#94a3b8", labelsize=8)
            ax_macd.grid(True, color="#242838", linestyle="--", alpha=0.5)

        # ----------------------------------------------------------------------
        # 8. 图例与美化
        # ----------------------------------------------------------------------
        ax_main.legend(
            loc="upper left",
            facecolor="#181b27",
            edgecolor="#363c4e",
            fontsize=9.5,
            labelcolor="#ffffff",
            framealpha=0.88,
        )

        ax_main.set_ylim(bottom=y_min, top=y_max)

        step = max(1, n_bars // 8)
        xticks = list(range(0, n_bars, step))
        if (n_bars - 1) not in xticks:
            xticks.append(n_bars - 1)

        is_intra = "min" in self.p_low.lower() or "f" in self.p_low.lower()
        xlabels = [
            str(base_df["datetime"].iloc[idx])[5:16] if is_intra else str(base_df["datetime"].iloc[idx])[:10]
            for idx in xticks
        ]
        if self.include_sub and ax_macd is not None:
            ax_macd.set_xticks(xticks)
            ax_macd.set_xticklabels(xlabels, color="#9e9e9e", fontsize=8.5)
            ax_main.set_xticks([])
            ax_macd.yaxis.tick_right()
            ax_macd.tick_params(colors="#9e9e9e", labelsize=8.5)
            ax_macd.grid(True, color="#252936", linestyle=":", linewidth=0.6, alpha=0.7)
            for spine in ax_macd.spines.values():
                spine.set_color("#2d313f")
        else:
            ax_main.set_xticks(xticks)
            ax_main.set_xticklabels(xlabels, color="#9e9e9e", fontsize=8.5)

        ax_main.yaxis.tick_right()
        ax_main.tick_params(colors="#9e9e9e", labelsize=8.5)
        ax_main.grid(True, color="#252936", linestyle=":", linewidth=0.6, alpha=0.7)
        for spine in ax_main.spines.values():
            spine.set_color("#2d313f")

        # 顶部 Header 状态信息
        last_c = float(base_df["close"].iloc[-1])
        first_c = float(base_df["open"].iloc[0])
        chg = (last_c - first_c) / first_c * 100 if first_c else 0
        p_triplet = f"{high_name} · {mid_name} · {low_name}"

        res_summary = (
            f"共振信号: {len(self.resonances)} 个"
            if self.resonances
            else "当前三级多空平衡中"
        )
        if self.resonances:
            latest_r = self.resonances[-1]
            latest_str = f"最新共振: {latest_r.pattern_name} @ {latest_r.timestamp} (¥{latest_r.price:.2f})"
        else:
            latest_str = "最新状态: 走势中枢震荡推进"

        header_title = f"{self.code} {self.name} · 缠论多周期立体同图走势 [以 {PERIOD_SPECS[self.p_low]['label']} 为基准K线]"
        header_sub = f"嵌套周期: {p_triplet}   |   最新收盘: ¥{last_c:.2f} ({chg:+.2f}%)   |   {res_summary}   |   {latest_str}"

        fig.suptitle(
            header_title,
            fontsize=15,
            fontweight="bold",
            color="#ffffff",
            x=0.04,
            y=0.985,
            ha="left",
        )
        fig.text(
            0.04,
            0.952,
            header_sub,
            fontsize=10.0,
            color="#ffca28" if self.resonances else "#81c784",
            ha="left",
        )

        # 保存
        if save_path is None:
            out_dir = PROJECT_ROOT / "output"
            out_dir.mkdir(parents=True, exist_ok=True)
            p_tag = "_".join(self.periods)
            save_path = out_dir / f"chanlun_resonance_{self.code}_{p_tag}_unified.png"
        else:
            save_path = Path(save_path)
            save_path.parent.mkdir(parents=True, exist_ok=True)

        plt.savefig(
            save_path,
            dpi=150,
            facecolor=fig.get_facecolor(),
            edgecolor="none",
            bbox_inches="tight",
        )
        logger.info(f"以最小周期为基准的三周期同图 K 线图已保存至: {save_path.resolve()}")

        if show:
            plt.show()

        plt.close(fig)
        return save_path


# ==============================================================================
# 4. 独立分屏绘制器 (兼容 --split 参数)
# ==============================================================================


class ChanlunSplitResonancePlotter:
    """分屏模式绘制器（3 个独立垂直子图并列排布）。"""

    def __init__(
        self,
        code: str,
        name: str,
        periods: list[str],
        dfs: dict[str, pd.DataFrame],
        results: dict[str, ChanlunResult],
        resonances: list[ResonanceSignal],
    ):
        self.code = code
        self.name = name
        self.periods = periods
        self.dfs = dfs
        self.results = results
        self.resonances = resonances

    def plot(self, save_path: str | Path | None = None, show: bool = False) -> Path | None:
        import matplotlib
        if not show:
            matplotlib.use("Agg")
        import matplotlib.patches as patches
        import matplotlib.pyplot as plt

        setup_chinese_font()

        fig = plt.figure(figsize=(16, 23.4), facecolor="#131722")
        gs = fig.add_gridspec(
            6, 1, height_ratios=[3.2, 1.0, 3.2, 1.0, 3.2, 1.0],
            hspace=0.08, left=0.05, right=0.96, top=0.94, bottom=0.04
        )

        axes = []
        for row in range(6):
            ax = fig.add_subplot(gs[row, 0])
            ax.set_facecolor("#181b27")
            axes.append(ax)

        panels = [
            (self.periods[0], axes[0], axes[1]),
            (self.periods[1], axes[2], axes[3]),
            (self.periods[2], axes[4], axes[5]),
        ]

        for p_idx, (period_key, ax_main, ax_macd) in enumerate(panels):
            df = self.dfs[period_key]
            res = self.results[period_key]
            p_spec = PERIOD_SPECS[period_key]
            n_bars = len(df)
            if n_bars == 0:
                continue

            bar_width = 0.65
            price_span = df["high"].max() - df["low"].min()
            min_body = price_span * 0.002 or 0.01

            for i in range(n_bars):
                row = df.iloc[i]
                op, cl, hi, lo = float(row["open"]), float(row["close"]), float(row["high"]), float(row["low"])
                c_wick = "#f23645" if cl >= op else "#089981"
                ax_main.plot([i, i], [lo, hi], color=c_wick, linewidth=1.1, zorder=3)
                rect = patches.Rectangle(
                    (i - bar_width / 2, min(op, cl)),
                    bar_width, max(abs(cl - op), min_body),
                    facecolor=c_wick, edgecolor=c_wick, linewidth=0.8, zorder=4
                )
                ax_main.add_patch(rect)

            for zs in res.zss:
                if not zs.start or not zs.end:
                    continue
                s_idx, e_idx = max(0, zs.start.k.k_index), min(n_bars - 1, zs.end.k.k_index)
                if e_idx < s_idx:
                    continue
                rect = patches.Rectangle(
                    (s_idx, zs.zd), max(1.0, e_idx - s_idx), max(0.01, zs.zg - zs.zd),
                    facecolor="#2962ff", edgecolor="#2962ff", alpha=0.22, linestyle="--", linewidth=1.2, zorder=2
                )
                ax_main.add_patch(rect)

            if res.bis:
                bx = [bi.start.k.k_index for bi in res.bis] + [res.bis[-1].end.k.k_index]
                by = [bi.start.val for bi in res.bis] + [res.bis[-1].end.val]
                ax_main.plot(bx, by, color="#f0b90b", linewidth=1.8, marker="o", markersize=3.5, zorder=6)

            macd_data = res.macd
            if macd_data and "hist" in macd_data and len(macd_data["hist"]) == n_bars:
                hist = np.array(macd_data["hist"])
                for i in range(n_bars):
                    c_h = "#f23645" if hist[i] >= 0 else "#089981"
                    ax_macd.bar(i, hist[i] * 2, color=c_h, width=0.6, alpha=0.85)
                ax_macd.plot(range(n_bars), macd_data["dif"], color="#ffffff", linewidth=1.1)
                ax_macd.plot(range(n_bars), macd_data["dea"], color="#f0b90b", linewidth=1.1)

            ax_main.set_title(f"【{p_spec['label']}】", fontsize=11, color="#e0e0e0", loc="left")
            ax_main.set_xticks([])
            ax_macd.yaxis.tick_right()
            ax_main.yaxis.tick_right()

        if save_path is None:
            out_dir = PROJECT_ROOT / "output"
            out_dir.mkdir(parents=True, exist_ok=True)
            p_tag = "_".join(self.periods)
            save_path = out_dir / f"chanlun_resonance_{self.code}_{p_tag}_split.png"
        else:
            save_path = Path(save_path)
            save_path.parent.mkdir(parents=True, exist_ok=True)

        plt.savefig(save_path, dpi=150, facecolor=fig.get_facecolor(), bbox_inches="tight")
        if show:
            plt.show()
        plt.close(fig)
        return save_path


# ==============================================================================
# 5. 交互式 HTML 报告生成器 (ECharts，同图立体展示)
# ==============================================================================


def export_interactive_html(
    code: str,
    name: str,
    periods: list[str],
    dfs: dict[str, pd.DataFrame],
    results: dict[str, ChanlunResult],
    resonances: list[ResonanceSignal],
    output_path: Path | str,
) -> Path:
    """生成以最小周期为基准，三级别同图叠加的 ECharts 交互式 HTML 报告。"""
    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)

    base_p = periods[-1]
    base_df = dfs[base_p]
    base_res = results[base_p]
    base_dts = pd.to_datetime(base_df["datetime"], format="mixed", errors="coerce")
    dates = base_df["datetime"].astype(str).tolist()
    candles = base_df[["open", "close", "low", "high"]].values.tolist()

    def _map_to_base_idx(dt_val, val, is_high, period_key):
        p_dt = _to_dt(dt_val)
        if len(base_df) == 0:
            return 0
        if p_dt < base_dts.iloc[0]:
            return 0
        if p_dt > base_dts.iloc[-1]:
            return len(base_df) - 1
        if period_key == "WEEK":
            mask = (base_dts.dt.date >= (p_dt - pd.Timedelta(days=6)).date()) & (base_dts.dt.date <= (p_dt + pd.Timedelta(days=1)).date())
        elif period_key == "DAY":
            mask = base_dts.dt.date == p_dt.date()
        elif period_key == "MONTH":
            mask = (base_dts.dt.year == p_dt.year) & (base_dts.dt.month == p_dt.month)
        else:
            diffs = np.abs((base_dts - p_dt).dt.total_seconds().values)
            return int(np.argmin(diffs))

        idxs = np.where(mask)[0]
        if len(idxs) > 0:
            sub_vals = base_df["high"].iloc[idxs].values if is_high else base_df["low"].iloc[idxs].values
            return int(idxs[np.argmax(sub_vals) if is_high else np.argmin(sub_vals)])
        diffs = np.abs((base_dts - p_dt).dt.total_seconds().values)
        return int(np.argmin(diffs))

    # 大级别笔线条
    high_p = periods[0]
    high_bis = []
    for bi in results[high_p].bis:
        s_i = _map_to_base_idx(bi.start.k.date, bi.start.val, bi.direction.value == "down", high_p)
        e_i = _map_to_base_idx(bi.end.k.date, bi.end.val, bi.direction.value == "up", high_p)
        high_bis.append([[dates[s_i], bi.start.val], [dates[e_i], bi.end.val]])

    # 中级别笔线条
    mid_p = periods[1]
    mid_bis = []
    for bi in results[mid_p].bis:
        s_i = _map_to_base_idx(bi.start.k.date, bi.start.val, bi.direction.value == "down", mid_p)
        e_i = _map_to_base_idx(bi.end.k.date, bi.end.val, bi.direction.value == "up", mid_p)
        mid_bis.append([[dates[s_i], bi.start.val], [dates[e_i], bi.end.val]])

    # 小级别笔线条
    low_bis = []
    for bi in base_res.bis:
        s_i = min(len(dates) - 1, max(0, bi.start.k.k_index))
        e_i = min(len(dates) - 1, max(0, bi.end.k.k_index))
        low_bis.append([[dates[s_i], bi.start.val], [dates[e_i], bi.end.val]])

    # 买卖点 markPoints (参考 send_watchlist_chanlun_wecom.py 细长箭头与胶囊标签)
    arrow_up_path = "path://M 0,0 L 3.5,9 L 0.6,9 L 0.6,40 L -0.6,40 L -0.6,9 L -3.5,9 Z"
    arrow_down_path = "path://M 0,40 L 3.5,31 L 0.6,31 L 0.6,0 L -0.6,0 L -0.6,31 L -3.5,31 Z"
    high_name = PERIOD_SPECS[high_p]["short_name"].replace("线", "")
    mid_name = PERIOD_SPECS[mid_p]["short_name"].replace("线", "")
    low_name = PERIOD_SPECS[base_p]["short_name"].replace("线", "")

    mmd_marks = []
    # 大级别买卖点 (高贵紫)
    for mmd in (results[high_p].mmds or []):
        if mmd.bi:
            idx = _map_to_base_idx(mmd.bi.end.k.date, mmd.bi.end.val, "buy" in mmd.mmd_type.value, high_p)
            idx = min(len(dates) - 1, max(0, idx))
            mtype = mmd.mmd_type.value
            is_buy = "buy" in mtype
            type_map = {
                "1buy": "1买(底背)",
                "2buy": "2买",
                "3buy": "3买",
                "1sell": "1卖(顶背)",
                "2sell": "2卖",
                "3sell": "3卖",
            }
            type_str = type_map.get(mtype, mtype)
            lbl = f"▲ [{high_name}] {type_str}" if is_buy else f"▼ [{high_name}] {type_str}"
            mmd_marks.append({
                "coord": [dates[idx], mmd.bi.end.val],
                "value": lbl,
                "symbol": arrow_up_path if is_buy else arrow_down_path,
                "symbolSize": [7, 42],
                "symbolOffset": [0, "50%"] if is_buy else [0, "-50%"],
                "itemStyle": {"color": "#9333ea", "borderColor": "#c084fc", "borderWidth": 1.0},
                "label": {
                    "show": True,
                    "position": "bottom" if is_buy else "top",
                    "distance": 2,
                    "formatter": lbl,
                    "color": "#ffffff",
                    "backgroundColor": "#9333ea",
                    "borderColor": "#c084fc",
                    "borderWidth": 1.2,
                    "borderRadius": 4,
                    "padding": [3, 6],
                    "fontWeight": "bold",
                    "fontSize": 10,
                },
            })

    # 中级别买卖点 (次级别买点金黄/卖点橙红)
    for mmd in (results[mid_p].mmds or []):
        if mmd.bi:
            idx = _map_to_base_idx(mmd.bi.end.k.date, mmd.bi.end.val, "buy" in mmd.mmd_type.value, mid_p)
            idx = min(len(dates) - 1, max(0, idx))
            mtype = mmd.mmd_type.value
            is_buy = "buy" in mtype
            type_map = {
                "1buy": "1买(底背)",
                "2buy": "2买",
                "3buy": "3买",
                "1sell": "1卖(顶背)",
                "2sell": "2卖",
                "3sell": "3卖",
            }
            type_str = type_map.get(mtype, mtype)
            lbl = f"▲ [{mid_name}] {type_str}" if is_buy else f"▼ [{mid_name}] {type_str}"
            tag_color = "#facc15" if is_buy else "#d97706"
            tag_text_color = "#1e1b18" if is_buy else "#ffffff"
            mmd_marks.append({
                "coord": [dates[idx], mmd.bi.end.val],
                "value": lbl,
                "symbol": arrow_up_path if is_buy else arrow_down_path,
                "symbolSize": [7, 42],
                "symbolOffset": [0, "50%"] if is_buy else [0, "-50%"],
                "itemStyle": {"color": tag_color, "borderColor": "#ffffff", "borderWidth": 1.0},
                "label": {
                    "show": True,
                    "position": "bottom" if is_buy else "top",
                    "distance": 2,
                    "formatter": lbl,
                    "color": tag_text_color,
                    "backgroundColor": tag_color,
                    "borderColor": "#ffffff",
                    "borderWidth": 1.2,
                    "borderRadius": 4,
                    "padding": [3, 6],
                    "fontWeight": "bold",
                    "fontSize": 10,
                },
            })

    # 小级别买卖点 (买点赤红/卖点翡翠绿)
    for mmd in base_res.mmds:
        if mmd.bi:
            idx = min(len(dates) - 1, max(0, mmd.bi.end.k.k_index))
            mtype = mmd.mmd_type.value
            is_buy = "buy" in mtype
            type_map = {
                "1buy": "1买(底背)",
                "2buy": "2买",
                "3buy": "3买",
                "1sell": "1卖(顶背)",
                "2sell": "2卖",
                "3sell": "3卖",
            }
            type_str = type_map.get(mtype, mtype)
            lbl = f"▲ [{low_name}] {type_str}" if is_buy else f"▼ [{low_name}] {type_str}"
            tag_color = "#f23645" if is_buy else "#089981"
            mmd_marks.append({
                "coord": [dates[idx], mmd.bi.end.val],
                "value": lbl,
                "symbol": arrow_up_path if is_buy else arrow_down_path,
                "symbolSize": [7, 42],
                "symbolOffset": [0, "50%"] if is_buy else [0, "-50%"],
                "itemStyle": {"color": tag_color, "borderColor": "#ffffff", "borderWidth": 1.0},
                "label": {
                    "show": True,
                    "position": "bottom" if is_buy else "top",
                    "distance": 2,
                    "formatter": lbl,
                    "color": "#ffffff",
                    "backgroundColor": tag_color,
                    "borderColor": "#ffffff",
                    "borderWidth": 1.2,
                    "borderRadius": 4,
                    "padding": [3, 6],
                    "fontWeight": "bold",
                    "fontSize": 10,
                },
            })

    # 针对同bar/多级别买卖点重叠：上下分行显示，并锚定在蜡烛图极值外部避让K线
    date_to_candle = {d: c for d, c in zip(dates, candles)}
    groups = {}
    for m in mmd_marks:
        d_key = m["coord"][0]
        is_b = "▲" in m["value"]
        g_key = (d_key, is_b)
        groups.setdefault(g_key, []).append(m)

    adjusted_mmd_marks = []
    for (d_key, is_b), m_list in groups.items():
        c_bar = date_to_candle.get(d_key)
        for k, m in enumerate(m_list):
            if c_bar:
                c_low, c_high = c_bar[2], c_bar[3]
                if is_b:
                    m["coord"][1] = min(m["coord"][1], c_low)
                    m["symbolOffset"] = [0, 13]
                else:
                    m["coord"][1] = max(m["coord"][1], c_high)
                    m["symbolOffset"] = [0, -13]
            m["label"]["distance"] = 3 + k * 20
            if k > 0:
                m["itemStyle"]["color"] = "transparent"
                m["itemStyle"]["borderColor"] = "transparent"
            adjusted_mmd_marks.append(m)
    mmd_marks = adjusted_mmd_marks

    # 共振买卖点
    res_marks = []
    for r in resonances:
        if 0 <= r.low_bar_idx < len(dates):
            is_buy = r.direction == "BUY"
            res_marks.append({
                "coord": [dates[r.low_bar_idx], r.price],
                "value": f"★共振买({r.grade})" if is_buy else f"▼共振卖({r.grade})",
                "symbol": "diamond",
                "symbolSize": 30,
                "itemStyle": {"color": "#ffd600" if is_buy else "#00e5ff"},
                "label": {
                    "show": True,
                    "position": "bottom" if is_buy else "top",
                    "color": "#ffffff",
                    "textBorderColor": "#000000",
                    "textBorderWidth": 2.5,
                    "fontWeight": "bold",
                    "fontSize": 10.5,
                },
            })

    # MACD
    macd_hist = (base_res.macd.get("hist") or []) if base_res.macd else []
    dif = (base_res.macd.get("dif") or []) if base_res.macd else []
    dea = (base_res.macd.get("dea") or []) if base_res.macd else []

    # MACD 背离与连线
    macd_marks = []
    div_mark_lines = []
    seen_mac_idx = set()
    for bc in getattr(base_res, "bcs", []):
        if not bc.curr or not getattr(bc, "bc", False):
            continue
        k_i = getattr(bc.curr.end.k, "k_index", -1)
        if 0 <= k_i < len(dates) and k_i not in seen_mac_idx:
            seen_mac_idx.add(k_i)
            is_bottom = getattr(bc.curr.direction, "value", "") == "down"
            m_dif = dif[k_i] if k_i < len(dif) else 0.0
            macd_marks.append({
                "coord": [dates[k_i], m_dif],
                "value": "▲底背离" if is_bottom else "▼顶背离",
                "itemStyle": {"color": "#ef4444" if is_bottom else "#10b981"},
            })
            if hasattr(bc, "prev") and bc.prev and hasattr(bc.prev.end, "k"):
                p_idx = getattr(bc.prev.end.k, "k_index", -1)
                if 0 <= p_idx < k_i:
                    div_mark_lines.append([
                        {"coord": [dates[p_idx], dif[p_idx]], "lineStyle": {"color": "#ef4444" if is_bottom else "#10b981", "width": 2}},
                        {"coord": [dates[k_i], m_dif]}
                    ])

    for mmd in base_res.mmds:
        if not mmd.bi:
            continue
        k_i = getattr(mmd.bi.end.k, "k_index", -1)
        if 0 <= k_i < len(dates) and k_i not in seen_mac_idx:
            m_type = mmd.mmd_type.value.lower()
            if "1buy" in m_type:
                seen_mac_idx.add(k_i)
                m_dif = dif[k_i] if k_i < len(dif) else 0.0
                macd_marks.append({
                    "coord": [dates[k_i], m_dif],
                    "value": "▲底背离",
                    "itemStyle": {"color": "#ef4444"},
                })
            elif "1sell" in m_type:
                seen_mac_idx.add(k_i)
                m_dif = dif[k_i] if k_i < len(dif) else 0.0
                macd_marks.append({
                    "coord": [dates[k_i], m_dif],
                    "value": "▼顶背离",
                    "itemStyle": {"color": "#10b981"},
                })

    amts = base_df["amount"].values if "amount" in base_df.columns else (base_df["volume"].values * base_df["close"].values)
    amounts = [
        [
            i,
            float(amts[i]) if (pd.notna(amts[i]) and float(amts[i]) > 0) else float(base_df["volume"].iloc[i] * base_df["close"].iloc[i]),
            1 if base_df["close"].iloc[i] >= base_df["open"].iloc[i] else -1,
        ]
        for i in range(len(base_df))
    ]

    c_arr = base_df["close"].values if not base_df.empty else np.array([])
    h_arr = base_df["high"].values if not base_df.empty else np.array([])
    l_arr = base_df["low"].values if not base_df.empty else np.array([])

    def _safe_f(val: Any) -> float | None:
        if val is None or pd.isna(val) or np.isnan(val) or np.isinf(val):
            return None
        return round(float(val), 2)

    if len(c_arr) > 0:
        r6 = [_safe_f(v) for v in RSI(c_arr, 6)]
        r12 = [_safe_f(v) for v in RSI(c_arr, 12)]
        r24 = [_safe_f(v) for v in RSI(c_arr, 24)]
        kv, dv, jv = KDJ(c_arr, h_arr, l_arr, 9, 3, 3)
        k_list = [_safe_f(v) for v in kv]
        d_list = [_safe_f(v) for v in dv]
        j_list = [_safe_f(v) for v in jv]
        e12, e50 = EXPMA(c_arr, 12, 50)
        exp12_list = [_safe_f(v) for v in e12]
        exp50_list = [_safe_f(v) for v in e50]
        ma250_raw = MA(c_arr, 250) if len(c_arr) >= 250 else np.full(len(c_arr), np.nan)
        ma250_list = [_safe_f(v) for v in ma250_raw]
    else:
        r6, r12, r24 = [], [], []
        k_list, d_list, j_list = [], [], []
        exp12_list, exp50_list = [], []
        ma250_list = []

    payload_json = json.dumps({
        "code": code,
        "name": name,
        "base_period": PERIOD_SPECS[base_p]["label"],
        "periods_str": f"{PERIOD_SPECS[high_p]['short_name']} · {PERIOD_SPECS[mid_p]['short_name']} · {PERIOD_SPECS[base_p]['short_name']}",
        "dates": dates,
        "candles": candles,
        "amounts": amounts,
        "ma250": ma250_list,
        "high_bis": high_bis,
        "mid_bis": mid_bis,
        "low_bis": low_bis,
        "mmd_marks": mmd_marks,
        "res_marks": res_marks,
        "macd_hist": [h * 2 for h in macd_hist],
        "dif": dif,
        "dea": dea,
        "macd_marks": macd_marks,
        "div_mark_lines": div_mark_lines,
        "rsi6": r6,
        "rsi12": r12,
        "rsi24": r24,
        "kdj_k": k_list,
        "kdj_d": d_list,
        "kdj_j": j_list,
        "expma12": exp12_list,
        "expma50": exp50_list,
        "resonances": [
            {
                "timestamp": r.timestamp,
                "price": r.price,
                "direction": r.direction,
                "grade": r.grade,
                "pattern_name": r.pattern_name,
                "desc": r.description.replace("\n", "<br>"),
            }
            for r in resonances
        ],
    }, ensure_ascii=False)

    html_template = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{code} {name} - 缠论三周期立体同图K线</title>
    <script src="https://cdn.jsdelivr.net/npm/echarts@5.4.3/dist/echarts.min.js"></script>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{ background-color: #131722; color: #d1d4dc; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Microsoft YaHei", sans-serif; padding: 16px; }}
        .header {{ background: linear-gradient(135deg, #1e222d 0%, #2a2e39 100%); border: 1px solid #363c4e; border-radius: 8px; padding: 16px 20px; margin-bottom: 16px; display: flex; justify-content: space-between; align-items: center; }}
        .header h1 {{ font-size: 20px; font-weight: 700; color: #ffffff; margin-bottom: 6px; }}
        .res-table {{ width: 100%; border-collapse: collapse; background: #1e222d; border-radius: 8px; overflow: hidden; margin-bottom: 16px; border: 1px solid #2d313f; }}
        .res-table th, .res-table td {{ padding: 10px 14px; text-align: left; font-size: 12px; border-bottom: 1px solid #2d313f; }}
        .res-table th {{ background: #262b3d; color: #a0a6b5; }}
        .badge-buy {{ color: #f23645; font-weight: bold; }}
        .badge-sell {{ color: #089981; font-weight: bold; }}
        #chart {{ width: 100%; height: 936px; background: #181b27; border: 1px solid #2d313f; border-radius: 8px; }}
    </style>
</head>
<body>
    <div class="header">
        <div>
            <h1>{code} {name} · 缠论多周期立体同图 K 线图</h1>
            <div style="color: #ffeb3b; font-size: 13px;">以 {PERIOD_SPECS[base_p]['label']} 为基准K线，同图立体嵌套 [{PERIOD_SPECS[high_p]['short_name']} · {PERIOD_SPECS[mid_p]['short_name']} · {PERIOD_SPECS[base_p]['short_name']}]</div>
        </div>
        <div style="text-align: right;">
            <div>共振信号: <span style="color:#ffeb3b; font-weight:bold;">{len(resonances)}</span></div>
        </div>
    </div>

    <div id="chart"></div>

    <script>
        const D = {payload_json};
        const myChart = echarts.init(document.getElementById('chart'), 'dark');
        const isMobileOrTablet = (() => {{
            if (typeof window === 'undefined' || typeof navigator === 'undefined') return false;
            const ua = (navigator.userAgent || '').toLowerCase();
            const isMobileUa = /android|webos|iphone|ipad|ipod|blackberry|iemobile|opera mini|mobile|tablet/i.test(ua);
            if (isMobileUa) return true;
            const isIPadOS = (navigator.platform === 'MacIntel' || navigator.userAgent.includes('Macintosh')) &&
                Boolean(navigator.maxTouchPoints && navigator.maxTouchPoints > 1);
            if (isIPadOS) return true;
            const hasTouch = 'ontouchstart' in window || Boolean(navigator.maxTouchPoints && navigator.maxTouchPoints > 0);
            const isCoarsePointer = typeof window.matchMedia === 'function' && window.matchMedia('(pointer: coarse)').matches;
            const isNarrowScreen = window.innerWidth <= 1024 || window.innerHeight <= 1024;
            return (hasTouch || isCoarsePointer) && isNarrowScreen;
        }})();

        const option = {{
            backgroundColor: '#181b27',
            animation: false,
            legend: {{
                data: ['基准K线', 'MA250', '大级别紫线笔({PERIOD_SPECS[high_p]['short_name']})', '次级别黄线笔({PERIOD_SPECS[mid_p]['short_name']})', '小级别蓝线笔({PERIOD_SPECS[base_p]['short_name']})', '买卖点', '★共振信号', '成交额', 'MACD', 'RSI6', 'RSI12', 'RSI24', 'KDJ_K', 'KDJ_D', 'KDJ_J', 'EXP12', 'EXP50'],
                selected: {{
                    '基准K线': true,
                    'MA250': true,
                    '大级别紫线笔({PERIOD_SPECS[high_p]['short_name']})': true,
                    '次级别黄线笔({PERIOD_SPECS[mid_p]['short_name']})': true,
                    '小级别蓝线笔({PERIOD_SPECS[base_p]['short_name']})': true,
                    '买卖点': !isMobileOrTablet,
                    '★共振信号': false,
                    '成交额': true,
                    'MACD': false,
                    'RSI6': false,
                    'RSI12': false,
                    'RSI24': false,
                    'KDJ_K': false,
                    'KDJ_D': false,
                    'KDJ_J': false,
                    'EXP12': false,
                    'EXP50': false
                }},
                top: 10,
                textStyle: {{ color: '#ffffff' }}
            }},
            tooltip: {{
                trigger: 'axis',
                axisPointer: {{ type: 'cross' }},
                formatter: function(params) {{
                    if (!params || params.length === 0) return '';
                    var dt = params[0].name;
                    var idx = params[0].dataIndex;
                    var k = params.find(p => p.seriesType === 'candlestick');
                    var html = '<b>' + dt + '</b><br/>';
                    if (k && k.value) {{
                        var op = 0, cl = 0, lo = 0, hi = 0;
                        if (k.value.length >= 5) {{
                            op = k.value[1]; cl = k.value[2]; lo = k.value[3]; hi = k.value[4];
                        }} else {{
                            op = k.value[0]; cl = k.value[1]; lo = k.value[2]; hi = k.value[3];
                        }}
                        var prevC = (idx > 0 && D.candles && D.candles[idx - 1]) ? D.candles[idx - 1][1] : op;
                        var chg = cl - prevC;
                        var chgPct = prevC > 0 ? (chg / prevC * 100) : 0;
                        var chgSign = chg > 0 ? '+' : '';
                        var cColor = cl >= prevC ? '#f23645' : '#089981';
                        var ampVal = prevC > 0 ? (Math.abs(hi - lo) / prevC * 100) : 0;
                        html += '<span style="color:' + cColor + ';">开: ' + op.toFixed(2) + ' 收: ' + cl.toFixed(2) + ' 高: ' + hi.toFixed(2) + ' 低: ' + lo.toFixed(2) + '</span><br/>';
                        html += '<span style="color:' + cColor + ';">涨跌: ' + chgSign + chg.toFixed(2) + ' (' + chgSign + chgPct.toFixed(2) + '%) 振幅: ' + ampVal.toFixed(2) + '%</span><br/>';
                    }}
                    if (D.amounts && D.amounts[idx]) {{
                        var a = D.amounts[idx][1];
                        var aStr = a >= 1e8 ? (a / 1e8).toFixed(2) + '亿' : (a >= 1e4 ? (a / 1e4).toFixed(0) + '万' : a.toFixed(0) + '元');
                        html += '成交额: ' + aStr + '<br/>';
                    }}
                    return html;
                }}
            }},
            grid: [
                {{ left: '3%', right: '4%', top: '8%', height: '62%' }},
                {{ left: '3%', right: '4%', top: '75%', height: '18%' }}
            ],
            xAxis: [
                {{ type: 'category', data: D.dates, gridIndex: 0, axisLabel: {{ show: false }} }},
                {{ type: 'category', data: D.dates, gridIndex: 1, axisLabel: {{ color: '#888' }} }}
            ],
            yAxis: [
                {{ type: 'value', scale: true, gridIndex: 0, position: 'right', splitLine: {{ lineStyle: {{ color: '#242838' }} }} }},
                {{
                    type: 'value', scale: true, gridIndex: 1, position: 'right', splitLine: {{ lineStyle: {{ color: '#242838' }} }},
                    axisLabel: {{
                        formatter: function(val) {{
                            if (val >= 1e8) return (val / 1e8).toFixed(1) + '亿';
                            if (val >= 1e4) return (val / 1e4).toFixed(0) + '万';
                            return val;
                        }}
                    }}
                }}
            ],
            dataZoom: (() => {{
                var totalBars = D.dates ? D.dates.length : 0;
                var defaultZoomStart = Math.max(0, 100 - (110 / (totalBars || 1)) * 100);
                if (D.high_bis && D.high_bis.length > 0 && totalBars > 0) {{
                    var lastHb = D.high_bis[D.high_bis.length - 1];
                    var sDate = lastHb[0] ? lastHb[0][0] : null;
                    var sIdx = sDate ? D.dates.indexOf(sDate) : -1;
                    if (sIdx >= 0) {{
                        var leftMargin = 4;
                        if (D.high_bis.length >= 2) {{
                            var prevDate = D.high_bis[D.high_bis.length - 2][0] ? D.high_bis[D.high_bis.length - 2][0][0] : null;
                            var prevIdx = prevDate ? D.dates.indexOf(prevDate) : -1;
                            if (prevIdx >= 0 && sIdx > prevIdx) {{
                                leftMargin = Math.min(leftMargin, Math.floor((sIdx - prevIdx) / 4));
                            }}
                        }}
                        var vIdx = Math.max(0, sIdx - leftMargin);
                        defaultZoomStart = Math.max(0, Number(((vIdx / totalBars) * 100).toFixed(2)));
                    }}
                }}
                return [
                    {{ type: 'inside', xAxisIndex: [0, 1], minValueSpan: 10, start: defaultZoomStart, end: 100 }},
                    {{ type: 'slider', xAxisIndex: [0, 1], top: '95%', height: 16, minValueSpan: 10, start: defaultZoomStart, end: 100 }}
                ];
            }})(),
            series: [
                {{
                    name: '基准K线',
                    type: 'candlestick',
                    barWidth: '55%',
                    barMaxWidth: 14,
                    data: D.candles,
                    itemStyle: {{ color: '#f23645', color0: '#089981', borderColor: '#f23645', borderColor0: '#089981' }}
                }},
                {{
                    name: 'MA250',
                    type: 'line',
                    data: D.ma250,
                    smooth: true,
                    showSymbol: false,
                    symbol: 'none',
                    lineStyle: {{ color: '#ff1f1f', width: 2.6, type: 'solid' }},
                    itemStyle: {{ color: '#ff1f1f' }}
                }},
                {{
                    name: '买卖点',
                    type: 'line',
                    data: [],
                    markPoint: {{ data: D.mmd_marks }}
                }},
                {{
                    name: '★共振信号',
                    type: 'line',
                    data: [],
                    markPoint: {{ data: D.res_marks }}
                }},
                {{
                    name: '大级别紫线笔({PERIOD_SPECS[high_p]['short_name']})',
                    type: 'line',
                    data: [],
                    lineStyle: {{ color: '#c084fc', width: 3.5 }},
                    markLine: {{ data: D.high_bis.map(b => [{{ coord: b[0], lineStyle: {{ color: '#c084fc', width: 3.5 }} }}, {{ coord: b[1] }}]), symbol: ['circle', 'circle'] }}
                }},
                {{
                    name: '次级别黄线笔({PERIOD_SPECS[mid_p]['short_name']})',
                    type: 'line',
                    data: [],
                    lineStyle: {{ color: '#facc15', width: 2.5 }},
                    markLine: {{ data: D.mid_bis.map(b => [{{ coord: b[0], lineStyle: {{ color: '#facc15', width: 2.5 }} }}, {{ coord: b[1] }}]), symbol: ['circle', 'circle'] }}
                }},
                {{
                    name: '小级别蓝线笔({PERIOD_SPECS[base_p]['short_name']})',
                    type: 'line',
                    data: [],
                    lineStyle: {{ color: '#00e5ff', width: 1.5 }},
                    markLine: {{ data: D.low_bis.map(b => [{{ coord: b[0], lineStyle: {{ color: '#00e5ff', width: 1.5 }} }}, {{ coord: b[1] }}]), symbol: ['circle', 'circle'] }}
                }},
                {{
                    name: '成交额',
                    type: 'bar',
                    barWidth: '55%',
                    barMaxWidth: 14,
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: D.amounts.map(v => ({{ value: v[1], itemStyle: {{ color: v[2] >= 0 ? '#f23645' : '#089981' }} }}))
                }},
                {{
                    name: 'MACD',
                    type: 'bar',
                    barWidth: '55%',
                    barMaxWidth: 14,
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: D.macd_hist.map(v => ({{ value: v, itemStyle: {{ color: v >= 0 ? '#f23645' : '#089981' }} }})),
                    markLine: {{
                        silent: true,
                        animation: false,
                        symbol: ['circle', 'arrow'],
                        symbolSize: [4, 8],
                        data: D.div_mark_lines || []
                    }}
                }},
                {{
                    name: 'DIF',
                    type: 'line',
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: D.dif,
                    lineStyle: {{ color: '#ffffff', width: 1.2 }},
                    symbol: 'none'
                }},
                {{
                    name: 'DEA',
                    type: 'line',
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: D.dea,
                    lineStyle: {{ color: '#facc15', width: 1.2 }},
                    symbol: 'none'
                }},
                {{
                    name: 'RSI6',
                    type: 'line',
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: D.rsi6,
                    lineStyle: {{ color: '#ffffff', width: 1.3 }},
                    symbol: 'none'
                }},
                {{
                    name: 'RSI12',
                    type: 'line',
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: D.rsi12,
                    lineStyle: {{ color: '#ffd600', width: 1.3 }},
                    symbol: 'none'
                }},
                {{
                    name: 'RSI24',
                    type: 'line',
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: D.rsi24,
                    lineStyle: {{ color: '#c084fc', width: 1.3 }},
                    symbol: 'none'
                }},
                {{
                    name: 'KDJ_K',
                    type: 'line',
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: D.kdj_k,
                    lineStyle: {{ color: '#ffffff', width: 1.3 }},
                    symbol: 'none'
                }},
                {{
                    name: 'KDJ_D',
                    type: 'line',
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: D.kdj_d,
                    lineStyle: {{ color: '#ffd600', width: 1.3 }},
                    symbol: 'none'
                }},
                {{
                    name: 'KDJ_J',
                    type: 'line',
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: D.kdj_j,
                    lineStyle: {{ color: '#f43f5e', width: 1.3 }},
                    symbol: 'none'
                }},
                {{
                    name: 'EXP12',
                    type: 'line',
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: D.expma12,
                    lineStyle: {{ color: '#38bdf8', width: 1.4 }},
                    symbol: 'none'
                }},
                {{
                    name: 'EXP50',
                    type: 'line',
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: D.expma50,
                    lineStyle: {{ color: '#f59e0b', width: 1.4 }},
                    symbol: 'none'
                }}
            ]
        }};
        myChart.setOption(option);
        window.addEventListener('resize', () => myChart.resize());

        function zoomChart(factor) {{
            const opt = myChart.getOption();
            if (!opt || !opt.dataZoom || !opt.dataZoom[0]) return;
            let start = opt.dataZoom[0].start;
            let end = opt.dataZoom[0].end;
            if (start === undefined || start === null) start = 40;
            if (end === undefined || end === null) end = 100;
            const span = end - start;
            const newSpan = Math.max(2, Math.min(100, span * factor));
            const delta = (newSpan - span) / 2;
            let newStart = Math.max(0, start - delta);
            let newEnd = Math.min(100, end + delta);
            if (newStart === 0) newEnd = Math.min(100, newStart + newSpan);
            if (newEnd === 100) newStart = Math.max(0, newEnd - newSpan);
            myChart.dispatchAction({{
                type: 'dataZoom',
                start: newStart,
                end: newEnd
            }});
        }}
        window.addEventListener('keydown', (e) => {{
            if (e.key === 'ArrowUp') {{
                e.preventDefault();
                zoomChart(0.8);
            }} else if (e.key === 'ArrowDown') {{
                e.preventDefault();
                zoomChart(1.25);
            }}
        }});
    </script>
</body>
</html>
"""
    out_file.write_text(html_template, encoding="utf-8")
    logger.info(f"同图 ECharts 交互式 HTML 报告已生成: {out_file.resolve()}")
    return out_file


# ==============================================================================
# 6. 主流程与调度器
# ==============================================================================


def analyze_and_plot_resonance(
    code: str = "000001",
    periods: list[str] | str | None = None,
    bars_count: int | None = None,
    split_panels: bool = False,
    save_png: bool = True,
    save_html: bool = False,
    show_window: bool = False,
    output_png_path: str | Path | None = None,
    output_html_path: str | Path | None = None,
    include_sub: bool = True,
) -> dict[str, Any]:
    """多周期立体共振分析与图表生成主函数。

    默认以最小周期 K 线为基准，将 3 个周期的笔、中枢及共振买卖点画在同一张图片中。
    """
    clean_code = (
        str(code)
        .strip()
        .upper()
        .replace("SZ", "")
        .replace("SH", "")
        .replace("BJ", "")
    )

    if periods is None:
        p_list = ["DAY", "30F", "5F"]
    elif isinstance(periods, str):
        p_list = parse_three_periods(periods)
    else:
        p_list = sorted(
            [normalize_period(p) for p in periods],
            key=lambda k: PERIOD_SPECS[k]["weight"],
            reverse=True,
        )

    name = get_stock_name(clean_code) or "标的资产"
    base_period = p_list[-1]
    logger.info(
        f"🚀 开始执行【{clean_code} {name}】缠论多周期立体同图共振分析: "
        f"[大:{PERIOD_SPECS[p_list[0]]['short_name']} · 中:{PERIOD_SPECS[p_list[1]]['short_name']} · 基准小:{PERIOD_SPECS[base_period]['short_name']}]"
    )

    # 确定各周期拉取 K 线数量（基准小周期需要足够数量以充分映射大级别形态）
    if bars_count is None:
        req_counts = {
            p_list[0]: 100,  # 大级别
            p_list[1]: 150,  # 中级别
            base_period: 300,  # 基准小级别 (约30-40个交易日)
        }
    else:
        req_counts = {
            p_list[0]: max(80, bars_count // 2),
            p_list[1]: max(100, int(bars_count * 0.8)),
            base_period: bars_count,
        }

    # 分钟级别控制充足数量：5F/5M默认 6000 根 (约 125 个交易日，确保充分覆盖日线大级别走势与完整中枢)；1F默认 2500 根
    # 随后由绘图引擎智能裁剪对齐到日线线段起点
    for p in p_list:
        if p in ("5F", "5M"):
            if bars_count is None:
                req_counts[p] = 6000
            else:
                req_counts[p] = max(req_counts.get(p, 0), bars_count)
        elif p in ("1F", "1M"):
            if bars_count is None:
                req_counts[p] = 2500
            else:
                req_counts[p] = max(req_counts.get(p, 0), bars_count)
        elif p in ("15F", "15M"):
            if bars_count is None:
                req_counts[p] = 1000
            else:
                req_counts[p] = max(req_counts.get(p, 0), bars_count)
        elif p in ("30F", "30M"):
            if bars_count is None:
                req_counts[p] = 400
            else:
                req_counts[p] = max(req_counts.get(p, 0), bars_count)

    dfs: dict[str, pd.DataFrame] = {}
    for p in p_list:
        spec = PERIOD_SPECS[p]
        cat_str = spec["market_cat"]
        cnt = req_counts[p]
        logger.info(f"正在拉取 {spec['label']} 数据 (count={cnt})...")
        df = fetch_security_kline(clean_code, category=cat_str, count=cnt)
        if df is None or df.empty:
            logger.warning(f"未能获取到 {p} 级别 K 线数据！")
            df = pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume", "amount"])
        dfs[p] = df

    # 运行缠论分析计算管道
    results: dict[str, ChanlunResult] = {}
    for p in p_list:
        spec = PERIOD_SPECS[p]
        analyser = ChanlunAnalyser(code=clean_code, frequency=spec["chan_freq"])
        res = analyser.process_klines(dfs[p])
        results[p] = res
        logger.info(
            f"✅ {spec['short_name']} 计算完毕: K线={len(res.klines)}根, "
            f"笔={len(res.bis)}笔, 中枢={len(res.zss)}个, 买卖点={len(res.mmds)}个"
        )

    # 运行三周期共振引擎
    engine = ThreePeriodResonanceEngine(p_list[0], p_list[1], p_list[2], results)
    resonances = engine.scan_resonances()

    logger.info(f"🎯 三周期立体共振扫描完成，共识别出 {len(resonances)} 个买卖点共振事件！")
    for r in resonances:
        logger.info(f"   [{r.grade}] {r.timestamp} {r.pattern_name} @ ¥{r.price:.2f}")

    # 绘制图片：默认统一同图模式，--split 则使用分屏模式
    png_path = None
    if save_png or show_window:
        if split_panels:
            plotter = ChanlunSplitResonancePlotter(clean_code, name, p_list, dfs, results, resonances)
        else:
            plotter = ChanlunUnifiedResonancePlotter(
                clean_code, name, p_list, dfs, results, resonances, include_sub=include_sub
            )
        png_path = plotter.plot(save_path=output_png_path, show=show_window)

    # 生成 HTML
    html_path = None
    if save_html:
        if output_html_path is None:
            out_dir = PROJECT_ROOT / "output"
            out_dir.mkdir(parents=True, exist_ok=True)
            p_tag = "_".join(p_list)
            output_html_path = out_dir / f"chanlun_resonance_{clean_code}_{p_tag}_unified.html"
        html_path = export_interactive_html(
            clean_code, name, p_list, dfs, results, resonances, output_html_path
        )

    return {
        "code": clean_code,
        "name": name,
        "periods": p_list,
        "base_period": base_period,
        "dfs": dfs,
        "results": results,
        "resonances": resonances,
        "png_path": str(png_path) if png_path else None,
        "html_path": str(html_path) if html_path else None,
    }


def main():
    parser = argparse.ArgumentParser(
        description="缠论理论多周期共振买卖点 K线图分析系统 (以最小周期K线为基准，同图立体绘制 3 个周期)"
    )
    parser.add_argument(
        "--code", "-c",
        type=str,
        default="000001",
        help="股票代码 (如 000001, 600519, 300750，默认 000001)",
    )
    parser.add_argument(
        "--periods", "-p",
        type=str,
        default="DAY,30F,5F",
        help=(
            "自选 3 个周期，逗号分隔 (默认: DAY,30F,5F)。\n"
            "可选范围: MONTH, WEEK, DAY, 120F, 60F, 30F, 15F, 5F (亦支持中文如 周线,日线,30分钟)"
        ),
    )
    parser.add_argument(
        "--bars", "-b",
        type=int,
        default=None,
        help="基准最小周期抓取的 K 线数量 (默认自动匹配 300 根)",
    )
    parser.add_argument(
        "--split",
        action="store_true",
        help="采用旧版 3 分屏独立子图模式 (默认关闭，默认画在同一张图片中)",
    )
    parser.add_argument(
        "--output", "-o",
        type=str,
        default=None,
        help="输出 PNG 图片保存路径 (默认保存到 output/ 目录)",
    )
    parser.add_argument(
        "--html",
        action="store_true",
        help="同时生成交互式同图 ECharts HTML 报告",
    )
    parser.add_argument(
        "--show", "-s",
        action="store_true",
        help="运行后直接弹出 Matplotlib 交互窗口查看 (适用于桌面环境)",
    )

    args = parser.parse_args()

    try:
        ret = analyze_and_plot_resonance(
            code=args.code,
            periods=args.periods,
            bars_count=args.bars,
            split_panels=args.split,
            save_png=True,
            save_html=args.html,
            show_window=args.show,
            output_png_path=args.output,
        )

        p_names = [PERIOD_SPECS[p]["short_name"] for p in ret["periods"]]
        base_name = PERIOD_SPECS[ret["base_period"]]["short_name"]
        print("\n" + "=" * 75)
        print(f"📊 【{ret['code']} {ret['name']}】缠论多周期同图立体走势报告")
        print("=" * 75)
        print(f"基准底图周期: {base_name} (最小周期)")
        print(f"同图嵌套周期: {' -> '.join(p_names)}")
        if ret["png_path"]:
            print(f"🖼  同图 K线图: {ret['png_path']}")
        if ret["html_path"]:
            print(f"🌐 交互式网页: {ret['html_path']}")

        resonances = ret["resonances"]
        print(f"\n共振买卖点事件数量: {len(resonances)}")
        if resonances:
            print("-" * 75)
            print(f"{'触发时间':<18} {'方向':<6} {'评级':<6} {'价格':<9} {'形态名称'}")
            print("-" * 75)
            for r in resonances:
                dir_str = "买点 ▲" if r.direction == "BUY" else "卖点 ▼"
                print(f"{r.timestamp:<18} {dir_str:<6} {r.grade:<6} {r.price:<9.2f} {r.pattern_name}")
            print("-" * 75)
        else:
            print("注: 选定周期内未发现强共振买卖点，维持中枢走势震荡观察。")
        print("=" * 75 + "\n")

    except Exception as e:
        logger.exception(f"执行失败: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
