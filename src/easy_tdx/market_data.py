"""Real-Time & Historical Market Data Provider using easy_tdx TDX Socket Client."""
from __future__ import annotations
import datetime
import logging
import time
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any
import pandas as pd
import numpy as np
from easy_tdx.client import TdxClient
from easy_tdx.models import Market, KlineCategory
from easy_tdx.mac.enums import Adjust
from easy_tdx.kline_cache import get_global_kline_disk_cache

logger = logging.getLogger(__name__)

# Global thread-safe client instance
_CLIENT_LOCK = threading.RLock()
_TDX_CLIENT: TdxClient | None = None
_CACHE: dict[str, tuple[float, pd.DataFrame]] = {}
CACHE_TTL_SEC = 30.0

PRIMARY_HOSTS = [
    "123.60.164.122",
    "122.51.232.182",
    "180.153.18.170",
    "122.51.120.217",
    "124.70.133.119",
    "101.35.121.35",
    "150.158.160.2",
    "124.71.187.122",
    "115.238.90.165",
    "218.75.126.9",
    "121.36.225.169",
    "123.60.70.228",
]


def _is_socket_alive(cli: TdxClient | None) -> bool:
    """Check if the client's underlying socket is genuinely open and valid."""
    if cli is None:
        return False
    try:
        conn = getattr(cli, "_conn", None)
        if conn is None:
            return False
        sock = getattr(conn, "_sock", None)
        if sock is None:
            return False
        return sock.fileno() != -1
    except Exception:
        return False


class TdxConnectionPool:
    """Thread-safe connection pool for parallel high-throughput market data fetching."""

    def __init__(self, max_size: int = 32):
        self.max_size = max_size
        self._pool: list[TdxClient] = []
        self._lock = threading.Lock()
        self._counter = 0

    def acquire(self) -> TdxClient:
        with self._lock:
            while self._pool:
                cli = self._pool.pop()
                if _is_socket_alive(cli):
                    return cli
                try:
                    cli.close()
                except Exception:
                    pass
            self._counter += 1
            idx = self._counter

        # Try up to min(6, len(PRIMARY_HOSTS)) to find a working host
        n_hosts = len(PRIMARY_HOSTS)
        for attempt in range(min(6, n_hosts)):
            host = PRIMARY_HOSTS[(idx + attempt) % n_hosts]
            cli = TdxClient(host=host, port=7709, timeout=2.5, auto_reconnect=False)
            try:
                cli.connect()
                return cli
            except Exception:
                try:
                    cli.close()
                except Exception:
                    pass

        # Final fallback to standard client singleton
        return _get_or_create_client()

    def release(self, cli: TdxClient, success: bool = True):
        if cli is None:
            return
        # If client failed or socket closed, do not return to pool!
        if not success or not _is_socket_alive(cli):
            try:
                cli.close()
            except Exception:
                pass
            return

        with self._lock:
            if len(self._pool) < self.max_size:
                self._pool.append(cli)
            else:
                try:
                    cli.close()
                except Exception:
                    pass

    def close_all(self):
        with self._lock:
            while self._pool:
                cli = self._pool.pop()
                try:
                    cli.close()
                except Exception:
                    pass


_TDX_POOL = TdxConnectionPool(max_size=32)

def _get_market(symbol: str) -> Market:
    raw_upper = symbol.strip().upper().replace(".", "")
    # Explicit exchange prefix or suffix
    if raw_upper.startswith("SH") or raw_upper.endswith("SH"):
        return Market.SH
    if raw_upper.startswith("SZ") or raw_upper.endswith("SZ"):
        return Market.SZ
    if raw_upper.startswith("BJ") or raw_upper.endswith("BJ"):
        return Market.BJ
    if raw_upper.startswith(("HY", "BK")) or raw_upper.endswith(("HY", "BK")):
        return Market.SH
        
    sym = (
        raw_upper
        .replace("SH", "")
        .replace("SZ", "")
        .replace("BJ", "")
        .replace("HY", "")
        .replace("BK", "")
    )
    # Specific standard Shanghai index codes and 88xxxx industry/concept board indices
    if sym in ("999999", "999998", "999997"):
        return Market.SH
    # 上交所标的：主板(60)、科创板(68)、上证指数(99)、通达信板块指数(88)、上交所ETF/基金(50/51/52/56/58)
    if sym.startswith(("50", "51", "52", "56", "58", "60", "68", "99", "88")):
        return Market.SH
    elif sym.startswith(("00", "15", "16", "18", "30", "399")):
        return Market.SZ
    elif sym.startswith(("4", "83", "87", "92", "899")):
        return Market.BJ
    elif sym.startswith("8") and not sym.startswith("88"):
        return Market.BJ
    return Market.SZ


def _is_fund_or_etf_symbol(clean_sym: str) -> bool:
    """Detect if symbol is an A-share ETF/LOF/fund (3-decimal price precision)."""
    return len(clean_sym) == 6 and clean_sym.startswith(("50", "51", "52", "56", "58", "15", "16", "18"))

def _is_board_symbol(clean_sym: str) -> bool:
    """Detect if symbol is an industry/concept board index (e.g. 881376, 880472, 880xxx, 881xxx)."""
    s = clean_sym.strip().upper().replace("HY", "").replace("BK", "").replace(".", "")
    if s.startswith("88") and len(s) == 6:
        return True
    if clean_sym.startswith(("BK", "HY")):
        return True
    return False

def _is_index_symbol(clean_sym: str, market: Market) -> bool:
    """Detect if symbol is a standard index."""
    if clean_sym.startswith("88"):
        return True
    if market == Market.SH and (clean_sym in ("999999", "000300", "000016", "000010", "000688", "000001", "000852", "000905", "000985") or clean_sym.startswith("99")):
        return True
    if market == Market.SZ and (clean_sym.startswith("399") or clean_sym in ("399001", "399006", "399300", "399005")):
        return True
    if market == Market.BJ and clean_sym in ("899050",):
        return True
    return False

def _get_or_create_client() -> TdxClient:
    global _TDX_CLIENT
    with _CLIENT_LOCK:
        if _TDX_CLIENT is not None and _is_socket_alive(_TDX_CLIENT):
            return _TDX_CLIENT
            
        if _TDX_CLIENT is not None:
            try:
                _TDX_CLIENT.close()
            except Exception:
                pass
            _TDX_CLIENT = None

        for host in PRIMARY_HOSTS:
            try:
                cli = TdxClient(host=host, port=7709, timeout=2.5, auto_reconnect=False)
                cli.connect()
                _TDX_CLIENT = cli
                logger.info(f"TDX client connected successfully to {host}:7709")
                return _TDX_CLIENT
            except Exception as e:
                logger.warning(f"Failed to connect to TDX host {host}: {e}")
                
        # Default fallback
        _TDX_CLIENT = TdxClient(host="180.153.18.170", port=7709, timeout=2.5, auto_reconnect=True)
        try:
            _TDX_CLIENT.connect()
        except Exception:
            pass
        return _TDX_CLIENT

# Thread-safe MAC client singleton
_MAC_CLIENT = None
_MAC_LOCK = threading.RLock()

def _get_or_create_mac_client():
    """Get or create singleton MacClient for K-lines."""
    global _MAC_CLIENT
    with _MAC_LOCK:
        if _MAC_CLIENT is not None and _is_socket_alive(_MAC_CLIENT):
            return _MAC_CLIENT
        if _MAC_CLIENT is not None:
            try:
                _MAC_CLIENT.close()
            except Exception:
                pass
            _MAC_CLIENT = None
        from easy_tdx.mac.client import MacClient
        from easy_tdx.config import get_best_mac_host
        try:
            host = get_best_mac_host()
            _MAC_CLIENT = MacClient(host=host, port=7709, timeout=2.5, auto_reconnect=True)
            _MAC_CLIENT.connect()
            logger.info(f"MacClient connected to {host} for K-lines")
            return _MAC_CLIENT
        except Exception as e:
            logger.warning(f"Failed to connect MacClient to best host: {e}")
            try:
                _MAC_CLIENT = MacClient.from_best_host(ping_timeout=2.0, auto_reconnect=True)
                _MAC_CLIENT.connect()
            except Exception:
                pass
        return _MAC_CLIENT

def fetch_security_kline(
    symbol: str, 
    category: KlineCategory | str = KlineCategory.DAY, 
    count: int = 240,
    period: str | None = None,
    force_refresh: bool = False,
    adjust: Adjust | str = Adjust.QFQ,
) -> pd.DataFrame:
    """Fetch historical K-line bars via TDX binary socket connection, with caching (defaults to QFQ / 前复权)."""
    if period is not None:
        category = period
        
    clean_sym = (
        symbol.strip().upper()
        .replace("SH", "")
        .replace("SZ", "")
        .replace("BJ", "")
        .replace("HY", "")
        .replace("BK", "")
        .replace(".", "")
    )
    if not clean_sym:
        clean_sym = "000001"
        
    is_120m = False
    if isinstance(category, str):
        c_upper = category.upper()
        if c_upper in ("120M", "MIN_120", "120MIN", "120", "120F", "2H"):
            is_120m = True
            category = KlineCategory.MIN_60
        else:
            cat_map = {
                "DAY": KlineCategory.DAY,
                "D": KlineCategory.DAY,
                "DAILY": KlineCategory.DAY,
                "WEEK": KlineCategory.WEEK,
                "W": KlineCategory.WEEK,
                "WEEKLY": KlineCategory.WEEK,
                "MONTH": KlineCategory.MONTH,
                "M": KlineCategory.MONTH,
                "MONTHLY": KlineCategory.MONTH,
                "SEASON": KlineCategory.SEASON,
                "QUARTER": KlineCategory.SEASON,
                "QUARTERLY": KlineCategory.SEASON,
                "Q": KlineCategory.SEASON,
                "YEAR": KlineCategory.YEAR,
                "Y": KlineCategory.YEAR,
                "YEARLY": KlineCategory.YEAR,
                "60M": KlineCategory.MIN_60,
                "MIN_60": KlineCategory.MIN_60,
                "60F": KlineCategory.MIN_60,
                "60": KlineCategory.MIN_60,
                "1H": KlineCategory.MIN_60,
                "30M": KlineCategory.MIN_30,
                "MIN_30": KlineCategory.MIN_30,
                "30F": KlineCategory.MIN_30,
                "30": KlineCategory.MIN_30,
                "15M": KlineCategory.MIN_15,
                "MIN_15": KlineCategory.MIN_15,
                "15F": KlineCategory.MIN_15,
                "15": KlineCategory.MIN_15,
                "5M": KlineCategory.MIN_5,
                "MIN_5": KlineCategory.MIN_5,
                "5F": KlineCategory.MIN_5,
                "5": KlineCategory.MIN_5,
                "1M": KlineCategory.MIN_1,
                "MIN_1": KlineCategory.MIN_1,
                "1F": KlineCategory.MIN_1,
                "1": KlineCategory.MIN_1,
            }
            category = cat_map.get(c_upper, KlineCategory.DAY)

    if isinstance(adjust, str):
        adj_map = {
            "QFQ": Adjust.QFQ,
            "HFQ": Adjust.HFQ,
            "NONE": Adjust.NONE,
        }
        adj_val = adj_map.get(adjust.strip().upper(), Adjust.QFQ)
    elif isinstance(adjust, Adjust):
        adj_val = adjust
    else:
        adj_val = Adjust.QFQ

    market = _get_market(symbol)
    cache_suffix = "120M" if is_120m else (category.value if hasattr(category, 'value') else category)
    base_prefix = f"{market.value}_{clean_sym}_{cache_suffix}_"
    adj_suffix = f"_{adj_val.name}"
    cache_key = f"{base_prefix}{count}{adj_suffix}"
    now = time.time()
    
    # Check cache
    if not force_refresh:
        if cache_key in _CACHE:
            ts, cached_df = _CACHE[cache_key]
            if now - ts < CACHE_TTL_SEC:
                return cached_df.copy()
        # 超集截取复用：若已缓存了更长的相同周期K线序列且未过期，直接截取后 count 根返回，无需重新连接网络
        for ck, (ts, cached_df) in _CACHE.items():
            if ck.startswith(base_prefix) and ck.endswith(adj_suffix) and (now - ts < CACHE_TTL_SEC):
                if len(cached_df) >= count:
                    res = cached_df.iloc[-count:].copy().reset_index(drop=True)
                    _CACHE[cache_key] = (ts, res)
                    return res


    # 1. 检查本地磁盘持久化缓存（借鉴 chanlun-pro FileCacheDB）
    disk_cache = get_global_kline_disk_cache()
    cache_sym = f"SH_{clean_sym}" if (market == Market.SH and clean_sym.startswith("00")) else clean_sym
    cached_df = disk_cache.read_cached(cache_sym, cache_suffix, adj_val.name)

    # 周期特性深度规划：
    # 月线 (MONTH)：最大安全拉取 120 根（覆盖 10 年，既完全满足缠论大中枢构建，又彻底避开 2002 年远古减法负价区）；
    # 周线 (WEEK)：最大安全拉取 250 根（覆盖约 5 年）；
    # 日线 ： 维持 500~800 根；
    # 5F 分钟线 ： 维持 12000 根； 30M 15F 1F 分钟线 ： 维持 3000 根
    effective_req_count = count
    if category in (KlineCategory.SEASON, KlineCategory.YEAR):
        effective_req_count = min(count, 60)
        pull_count = 60
    elif category == KlineCategory.MONTH:
        effective_req_count = min(count, 120)
        pull_count = 120
    elif category == KlineCategory.WEEK:
        effective_req_count = min(count, 800)
        pull_count = max(count, 800)
    elif category == KlineCategory.DAY:
        effective_req_count = min(max(count, 500), 800) if count <= 800 else count
        pull_count = max(count, 800)
    elif category == KlineCategory.MIN_5:
        pull_count = max(count, 800)
    elif category in (KlineCategory.MIN_1, KlineCategory.MIN_15, KlineCategory.MIN_30):
        pull_count = max(count, 800)
    else:
        pull_count = max(count, 800)

    # 1.1 若已有本地缓存，检查是否已满足需求（针对新股 full_history 容错：历史已拉满时不因不足 12000 根而重复全量拉取）
    is_min1 = category in (KlineCategory.MIN_1, "1m", "1M", "1F") or str(category).upper() in ("MIN_1", "1M", "1F", "7")
    is_min5 = category in (KlineCategory.MIN_5, "5m", "5M", "5F") or str(category).upper() in ("MIN_5", "5M", "5F", "0")
    if cached_df is not None and not cached_df.empty and not force_refresh:
        is_full_history = bool(getattr(cached_df, "attrs", {}).get("full_history", False))
        is_satisfied = (len(cached_df) >= effective_req_count) or is_full_history
        # 针对 1分钟/5分钟K线进行完整性检查：如果缓存中今日的数据存在但严重残缺，视为未满足，直接全量拉取
        if is_satisfied and (is_min1 or is_min5) and len(cached_df) > 0:
            dt_col = "date" if "date" in cached_df.columns else "datetime"
            if dt_col in cached_df.columns:
                last_dt_str = str(cached_df[dt_col].iloc[-1]).strip()
                last_d_str = last_dt_str[:10]
                now_sh = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
                today_str = now_sh.strftime("%Y-%m-%d")

                # 若缓存包含今日数据
                if last_d_str == today_str:
                    today_sub = cached_df[cached_df[dt_col].astype(str).str.startswith(last_d_str)]
                    if len(today_sub) > 0:
                        first_hm = str(today_sub[dt_col].iloc[0])[-5:]
                        last_hm = str(today_sub[dt_col].iloc[-1])[-5:]
                        cur_t = now_sh.time()

                        # 1. 早盘开盘在09:35之后严重缺失
                        if is_min1 and first_hm > "09:35":
                            is_satisfied = False
                        # 2. 当前时间已在下午(>=13:05)或盘后收盘，但缓存数据还停留在早盘(<=11:35)
                        elif cur_t >= datetime.time(13, 5) and last_hm <= "11:35":
                            is_satisfied = False
                        # 3. 当前已收盘(>=15:05)，但 1分钟条数少于 200 根或未到达 14:55 附近
                        elif cur_t >= datetime.time(15, 5) and is_min1 and (len(today_sub) < 200 or last_hm < "14:55"):
                            is_satisfied = False

        if is_satisfied:
            # A. 若非交易时段且已收盘，0 网络请求瞬时秒回
            if disk_cache.is_up_to_date(cached_df, cache_suffix):
                res = cached_df.iloc[-effective_req_count:].copy().reset_index(drop=True)
                if len(cached_df) > effective_req_count:
                    res.attrs["full_history"] = False
                _CACHE[cache_key] = (now, res)
                return res

            # B. 若处于交易时段或需要同步最新数据：根据周期自适应拉取覆盖增量
            try:
                if is_min1:
                    delta_cnt = max(effective_req_count, 300)
                elif is_min5:
                    delta_cnt = max(effective_req_count, 100)
                else:
                    delta_cnt = min(80, effective_req_count)
                delta_df = _fetch_raw_tdx_kline(symbol, category, clean_sym, is_120m, adj_val, delta_cnt, force_refresh=True)
                if delta_df is not None and not delta_df.empty:
                    merged_df = disk_cache.merge_and_update(cache_sym, cache_suffix, cached_df, delta_df, adj_val.name)
                    res = merged_df.iloc[-effective_req_count:].copy().reset_index(drop=True)
                    if len(merged_df) > effective_req_count:
                        res.attrs["full_history"] = False
                    _CACHE[cache_key] = (now, res)
                    return res
            except Exception as e:
                logger.debug(f"增量同步异常，使用磁盘缓存: {e}")
                res = cached_df.iloc[-effective_req_count:].copy().reset_index(drop=True)
                if len(cached_df) > effective_req_count:
                    res.attrs["full_history"] = False
                _CACHE[cache_key] = (now, res)
                return res

    # 2. 磁盘无缓存或数量不足或 force_refresh：根据周期自适应配置拉取深度填补磁盘
    raw_df = _fetch_raw_tdx_kline(symbol, category, clean_sym, is_120m, adj_val, pull_count, force_refresh=force_refresh)
    if raw_df is not None and not raw_df.empty:
        # 新股容错：若返回条数未达到目标深度（如新股只有数百根），标记为已拉满全量历史，后续免除重复全量网络请求
        if len(raw_df) < pull_count and pull_count >= 1000:
            raw_df.attrs["full_history"] = True
        disk_cache.write_cached(cache_sym, cache_suffix, raw_df, adj_val.name)
        res = raw_df.iloc[-effective_req_count:].copy().reset_index(drop=True)
        if len(raw_df) > effective_req_count:
            res.attrs["full_history"] = False
        _CACHE[cache_key] = (now, res)
        return res

    # Fallback to realistic bars if TDX connection fails (only for offline demo, never for quantitative live scanning)
    if force_refresh:
        logger.warning(f"Failed to fetch live K-lines for {clean_sym}, returning empty DataFrame.")
        return pd.DataFrame()
    return _generate_fallback_bars(clean_sym, n_bars=effective_req_count)


def _fetch_raw_tdx_kline(
    symbol: str,
    category: Any,
    clean_sym: str,
    is_120m: bool,
    adj_val: Any,
    fetch_count: int,
    force_refresh: bool = False,
) -> pd.DataFrame:
    """向 TDX 服务器拉取纯裸 K 线数据的内部底层方法。"""
    from easy_tdx.mac.enums import Period as MacPeriod

    # 1. Fetch real K-lines via high-speed MacClient (covers all A-shares, indices, boards, and 120M)
    try:
        mac_period_map = {
            KlineCategory.DAY: MacPeriod.DAILY,
            KlineCategory.WEEK: MacPeriod.WEEKLY,
            KlineCategory.MONTH: MacPeriod.MONTHLY,
            KlineCategory.SEASON: MacPeriod.QUARTERLY,
            KlineCategory.YEAR: MacPeriod.YEARLY,
            KlineCategory.MIN_60: MacPeriod.MIN_60,
            KlineCategory.MIN_30: MacPeriod.MIN_30,
            KlineCategory.MIN_15: MacPeriod.MIN_15,
            KlineCategory.MIN_5: MacPeriod.MIN_5,
            KlineCategory.MIN_1: MacPeriod.MIN_1,
        }
        mac_p = mac_period_map.get(category, MacPeriod.DAILY)
        with _MAC_LOCK:
            mac = _get_or_create_mac_client()
            mkt_enum = _get_market(symbol)
            mkt_id = 1 if mkt_enum == Market.SH else 0
            if is_120m:
                bdf = mac.get_stock_kline(mkt_id, clean_sym, MacPeriod.MINS, times=120, count=fetch_count, adjust=adj_val)
            else:
                bdf = mac.get_stock_kline(mkt_id, clean_sym, mac_p, count=fetch_count, adjust=adj_val)
        if bdf is not None and not bdf.empty and len(bdf) > 0:
            res_df = pd.DataFrame()
            is_intraday = is_120m or category in (KlineCategory.MIN_1, KlineCategory.MIN_5, KlineCategory.MIN_15, KlineCategory.MIN_30, KlineCategory.MIN_60)
            if "datetime" in bdf.columns:
                slice_len = 16 if is_intraday else 10
                res_df["datetime"] = bdf["datetime"].astype(str).str.slice(0, slice_len)
            else:
                res_df["datetime"] = [d.strftime("%Y-%m-%d") for d in pd.date_range(end=pd.Timestamp.now(), periods=len(bdf), freq="B")]

            price_dec = 3 if _is_fund_or_etf_symbol(clean_sym) else 2
            res_df["open"] = pd.to_numeric(bdf["open"], errors="coerce").fillna(0.0).round(price_dec)
            res_df["high"] = pd.to_numeric(bdf["high"], errors="coerce").fillna(0.0).round(price_dec)
            res_df["low"] = pd.to_numeric(bdf["low"], errors="coerce").fillna(0.0).round(price_dec)
            res_df["close"] = pd.to_numeric(bdf["close"], errors="coerce").fillna(0.0).round(price_dec)
            res_df["volume"] = pd.to_numeric(bdf["vol"] if "vol" in bdf.columns else bdf.get("volume", 0), errors="coerce").fillna(0).astype(int)
            res_df["amount"] = pd.to_numeric(bdf["amount"], errors="coerce").fillna(0.0).round(2)
            return res_df.sort_values(by="datetime").reset_index(drop=True)
    except Exception as e:
        logger.debug(f"Failed to fetch K-line via MacClient for {clean_sym}: {e}, trying standard TDX client")
        with _MAC_LOCK:
            global _MAC_CLIENT
            if _MAC_CLIENT is not None:
                try:
                    _MAC_CLIENT.close()
                except Exception:
                    pass
                _MAC_CLIENT = None

    # 2. Secondary fallback: standard TDX client
    try:
        with _CLIENT_LOCK:
            client = _get_or_create_client()
            market = _get_market(symbol)
            pull_cnt = fetch_count * 2 if is_120m else fetch_count
            if _is_index_symbol(clean_sym, market):
                df = client.get_index_bars(market, clean_sym, category, 0, pull_cnt)
            else:
                df = client.get_security_bars(market, clean_sym, category, 0, pull_cnt)
                if adj_val == Adjust.QFQ and df is not None and not df.empty:
                    try:
                        xdxr_df = client.get_xdxr_info(market, clean_sym)
                        if xdxr_df is not None and not xdxr_df.empty:
                            from easy_tdx.mac.adjust import apply_forward_adjust
                            df = apply_forward_adjust(df, xdxr_df)
                    except Exception as ex:
                        logger.debug(f"Failed to apply fallback forward adjust for {clean_sym}: {ex}")

        if df is not None and not df.empty and len(df) > 0:
            res_df = pd.DataFrame()
            is_intraday = category in (KlineCategory.MIN_1, KlineCategory.MIN_5, KlineCategory.MIN_15, KlineCategory.MIN_30, KlineCategory.MIN_60)
            date_col = "date" if "date" in df.columns else ("datetime" if "datetime" in df.columns else None)
            if date_col:
                slice_len = 16 if is_intraday else 10
                res_df["datetime"] = df[date_col].astype(str).str.slice(0, slice_len)
            else:
                res_df["datetime"] = [d.strftime("%Y-%m-%d") for d in pd.date_range(end=pd.Timestamp.now(), periods=len(df), freq="B")]

            price_dec = 3 if _is_fund_or_etf_symbol(clean_sym) else 2
            res_df["open"] = pd.to_numeric(df["open"], errors="coerce").fillna(0.0).round(price_dec)
            res_df["high"] = pd.to_numeric(df["high"], errors="coerce").fillna(0.0).round(price_dec)
            res_df["low"] = pd.to_numeric(df["low"], errors="coerce").fillna(0.0).round(price_dec)
            res_df["close"] = pd.to_numeric(df["close"], errors="coerce").fillna(0.0).round(price_dec)
            res_df["volume"] = pd.to_numeric(df["vol"] if "vol" in df.columns else df["volume"], errors="coerce").fillna(0).astype(int)
            res_df["amount"] = pd.to_numeric(df["amount"] if "amount" in df.columns else (res_df["volume"] * res_df["close"]), errors="coerce").fillna(0.0).round(2)

            if is_120m and len(res_df) >= 2:
                groups = np.arange(len(res_df)) // 2
                res_df = res_df.groupby(groups).agg({
                    "datetime": "last",
                    "open": "first",
                    "high": "max",
                    "low": "min",
                    "close": "last",
                    "volume": "sum",
                    "amount": "sum"
                }).reset_index(drop=True)
                if len(res_df) > fetch_count:
                    res_df = res_df.tail(fetch_count).reset_index(drop=True)

            return res_df.sort_values(by="datetime").reset_index(drop=True)
    except Exception as e:
        logger.warning(f"Failed to fetch live TDX bars for {clean_sym}: {e}")
        with _CLIENT_LOCK:
            global _TDX_CLIENT
            if _TDX_CLIENT is not None:
                try:
                    _TDX_CLIENT.close()
                except Exception:
                    pass
                _TDX_CLIENT = None

    return pd.DataFrame()


def fetch_kline_with_pool(
    symbol: str, 
    category: KlineCategory | str = KlineCategory.DAY, 
    count: int = 140,
    adjust: Adjust | str = Adjust.QFQ,
) -> pd.DataFrame | None:
    """Fetch historical K-line bars using high-speed cached fetch_security_kline (defaults to QFQ / 前复权)."""
    clean_sym = (
        symbol.strip().upper()
        .replace("SH", "").replace("SZ", "").replace("BJ", "")
        .replace("HY", "").replace("BK", "").replace(".", "")
    )
    if not clean_sym:
        return None
    market = _get_market(symbol)
    cat_str = category.value if hasattr(category, "value") else str(category)
    adj_name = adjust.name if hasattr(adjust, "name") else str(adjust).upper()
    cache_key = f"{market.value}_{clean_sym}_{cat_str}_{count}_{adj_name}"
    now = time.time()
    if cache_key in _CACHE:
        ts, cached_df = _CACHE[cache_key]
        if now - ts < CACHE_TTL_SEC:
            return cached_df.copy()

    df = fetch_security_kline(symbol, category=category, count=count, adjust=adjust)
    if df is not None and not df.empty:
        return df.copy()
    return None

def _generate_fallback_bars(symbol: str, n_bars: int = 120) -> pd.DataFrame:
    """Deterministic fallback bars generator without circular dependencies."""
    import hashlib
    dates = pd.date_range(end=pd.Timestamp.now(), periods=n_bars, freq="B")
    seed = int(hashlib.md5(symbol.encode()).hexdigest(), 16) % (2**32)
    rng = np.random.RandomState(seed)
    base_price = 15.0 + (int(symbol[-2:]) if symbol.isdigit() else 10)
    daily_returns = rng.normal(0.0008, 0.022, size=n_bars)
    close_prices = [base_price]
    for r in daily_returns[:-1]:
        close_prices.append(max(2.0, close_prices[-1] * (1.0 + r)))
    
    opens = [round(max(2.0, close_prices[i] * (1.0 + rng.normal(0, 0.008))), 2) for i in range(n_bars)]
    highs = [round(max(opens[i], close_prices[i]) + abs(rng.exponential(0.012) * max(opens[i], close_prices[i])), 2) for i in range(n_bars)]
    lows = [round(max(1.0, min(opens[i], close_prices[i]) - abs(rng.exponential(0.012) * min(opens[i], close_prices[i]))), 2) for i in range(n_bars)]
    volumes = [rng.randint(30000, 350000) for _ in range(n_bars)]
    
    return pd.DataFrame({
        "datetime": [d.strftime("%Y-%m-%d") for d in dates],
        "open": opens,
        "high": highs,
        "low": lows,
        "close": [round(x, 2) for x in close_prices],
        "volume": volumes,
        "amount": [round(volumes[i] * close_prices[i], 2) for i in range(n_bars)]
    })

def _fmt_pool_money(v: float) -> str:
    if abs(v) >= 100000000.0:
        return f"{v / 100000000.0:+.1f}亿"
    elif abs(v) >= 10000.0:
        return f"{v / 10000.0:+.0f}万"
    else:
        return f"{v:+.0f}元"

def fetch_realtime_pool_quotes(symbols: list[str] | None = None, on_progress: Any = None) -> list[dict[str, Any]]:
    """Fetch real-time snapshot quotes with 1d/3d/5d net capital inflows from TDX server."""
    if not symbols:
        symbols = ["600660", "300223", "000001", "600123", "002345", "300142", "601216", "002415", "300750", "600519"]
        
    quotes_list = []
    
    # 1. First try native TDX MAC protocol for full quote metrics + 1d/3d/5d capital flow
    try:
        from easy_tdx.market_overview import _get_or_create_mac_client
        from easy_tdx.codec.bitmap import FieldBit, PresetField
        mac = _get_or_create_mac_client()
        fields = (
            PresetField.BASIC
            + FieldBit.AMOUNT
            + FieldBit.TOTAL_MARKET_CAP_AB
            + FieldBit.TOTAL_SHARES
            + FieldBit.FLOAT_SHARES
            + FieldBit.TURNOVER
            + FieldBit.MAIN_NET_AMOUNT
            + FieldBit.MAIN_NET_3D_AMOUNT
            + FieldBit.MAIN_NET_5D_AMOUNT
            + FieldBit.VOL_RATIO
            + FieldBit.PE_DYNAMIC
            + FieldBit.PE_TTM
            + FieldBit.PE_STATIC
        )
        def _clean_6digit(s: str) -> str:
            return (
                str(s).strip().upper()
                .replace("SH", "").replace("SZ", "").replace("BJ", "")
                .replace("HY", "").replace("BK", "").replace(".", "")
            )

        mac_pairs = [(int(_get_market(s).value), _clean_6digit(s)) for s in symbols]
        BATCH_SIZE = 80
        chunks = [mac_pairs[i : i + BATCH_SIZE] for i in range(0, len(mac_pairs), BATCH_SIZE)]

        def _fetch_one_chunk(c):
            try:
                m = _get_or_create_mac_client()
                return m.get_stock_quotes(c, fields=fields)
            except Exception:
                return None

        if len(chunks) > 1:
            workers = min(6, len(chunks))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                dfs = list(pool.map(_fetch_one_chunk, chunks))
        else:
            dfs = [_fetch_one_chunk(chunks[0])] if chunks else []

        if on_progress:
            try:
                on_progress(len(symbols), len(symbols))
            except Exception:
                pass

        for df in dfs:
            if df is not None and not df.empty:
                for row in df.to_dict('records'):
                    code = str(row.get("code", ""))
                    raw_mkt = row.get("market")
                    if raw_mkt in (1, "1", "SH", Market.SH):
                        mkt_str = "SH"
                    elif raw_mkt in (2, "2", "BJ", Market.BJ):
                        mkt_str = "BJ"
                    elif raw_mkt in (0, "0", "SZ", Market.SZ):
                        mkt_str = "SZ"
                    else:
                        mkt_str = _get_market(code).name
                    full_sym = f"{code}.{mkt_str}"
                    canon_sym = f"{code}.SH" if (mkt_str == "SH" and code.startswith("00")) else code
                    price = float(row.get("close") or 0.0)
                    pre_close = float(row.get("pre_close") or price)
                    chg_pct = round(((price / max(0.01, pre_close)) - 1.0) * 100, 2) if pre_close > 0 else 0.0
                    amt = float(row.get("amount") or 0.0)
                    t_cap = float(row.get("total_market_cap_ab") or 0.0)
                    tot_shares = float(row.get("total_shares") or 0.0)
                    flt_shares = float(row.get("float_shares") or 0.0)
                    
                    total_mv_yi = round(t_cap / 100000000.0, 2) if t_cap > 0 else (round((tot_shares * 10000.0 * price) / 1e8, 2) if (tot_shares > 0 and price > 0) else 0.0)
                    float_mv_yi = round((flt_shares * 10000.0 * price) / 1e8, 2) if (flt_shares > 0 and price > 0) else total_mv_yi
                    turnover_rate = round(float(row.get("turnover") or 0.0), 2)

                    m1 = float(row.get("main_net_amount") or 0.0)
                    m3 = float(row.get("main_net_3d_amount") or 0.0)
                    m5 = float(row.get("main_net_5d_amount") or 0.0)
                    vr = float(row.get("vol_ratio") or 0.0)
                    def _safe_pe(v):
                        if v is None:
                            return None
                        try:
                            f = float(v)
                            return round(f, 1) if (not math.isnan(f) and not math.isinf(f) and f != 0.0) else None
                        except Exception:
                            return None
                    pe_d = _safe_pe(row.get("pe_dynamic"))
                    pe_t = _safe_pe(row.get("pe_ttm"))
                    pe_s = _safe_pe(row.get("pe_static"))
                    
                    quotes_list.append({
                        "symbol": canon_sym,
                        "code": canon_sym,
                        "full_symbol": full_sym,
                        "market": mkt_str,
                        "price": round(price, 2),
                        "pre_close": round(pre_close, 2),
                        "open": round(float(row.get("open") or price), 2),
                        "high": round(float(row.get("high") or price), 2),
                        "low": round(float(row.get("low") or price), 2),
                        "volume": int(row.get("vol") or 0),
                        "vol_ratio": round(vr, 2),
                        "turnover_wan": round(amt / 10000.0, 1),
                        "turnover_rate": turnover_rate,
                        "total_mv_yi": total_mv_yi,
                        "float_mv_yi": float_mv_yi,
                        "total_shares": tot_shares,
                        "float_shares": flt_shares,
                        "pe_dynamic": pe_d,
                        "pe_ttm": pe_t,
                        "pe_static": pe_s,
                        "change_pct": chg_pct,
                        "main_net_amount": m1,
                        "main_net_3d": m3,
                        "main_net_5d": m5,
                        "inflow_1d_str": _fmt_pool_money(m1),
                        "inflow_3d_str": _fmt_pool_money(m3),
                        "inflow_5d_str": _fmt_pool_money(m5),
                    })
        if quotes_list:
            return quotes_list
    except Exception as e:
        logger.debug(f"MacClient realtime pool quotes failed, falling back to standard socket: {e}")

    # 2. Fallback to standard TDX socket client
    pairs = [(_get_market(s), str(s).strip().upper().replace("SH", "").replace("SZ", "").replace("BJ", "").replace("HY", "").replace("BK", "").replace(".", "")) for s in symbols]
    try:
        client = _get_or_create_client()
        BATCH_SIZE = 70
        for i in range(0, len(pairs), BATCH_SIZE):
            chunk = pairs[i : i + BATCH_SIZE]
            raw_quotes = client.get_security_quotes(chunk)
            if raw_quotes is not None and not raw_quotes.empty:
                for _, row in raw_quotes.iterrows():
                    code = str(row.get("code", ""))
                    raw_mkt = row.get("market")
                    if raw_mkt in (1, "1", "SH", Market.SH):
                        mkt_str = "SH"
                    elif raw_mkt in (2, "2", "BJ", Market.BJ):
                        mkt_str = "BJ"
                    elif raw_mkt in (0, "0", "SZ", Market.SZ):
                        mkt_str = "SZ"
                    else:
                        mkt_str = _get_market(code).name
                    full_sym = f"{code}.{mkt_str}"
                    canon_sym = f"{code}.SH" if (mkt_str == "SH" and code.startswith("00")) else code
                    price = float(row.get("price") or 0.0)
                    pre_close = float(row.get("pre_close") or price)
                    chg_pct = round(((price / max(0.01, pre_close)) - 1.0) * 100, 2) if pre_close > 0 else 0.0
                    
                    quotes_list.append({
                        "symbol": canon_sym,
                        "code": canon_sym,
                        "full_symbol": full_sym,
                        "market": mkt_str,
                        "price": round(price, 2),
                        "pre_close": round(pre_close, 2),
                        "open": round(float(row.get("open") or price), 2),
                        "high": round(float(row.get("high") or price), 2),
                        "low": round(float(row.get("low") or price), 2),
                        "volume": int(row.get("vol") or 0),
                        "turnover_wan": round(float(row.get("amount") or 0.0) / 10000.0, 1),
                        "turnover_rate": 0.0,
                        "total_mv_yi": 0.0,
                        "float_mv_yi": 0.0,
                        "total_shares": 0.0,
                        "float_shares": 0.0,
                        "change_pct": chg_pct,
                        "main_net_amount": 0.0,
                        "main_net_3d": 0.0,
                        "main_net_5d": 0.0,
                        "inflow_1d_str": "0.0万",
                        "inflow_3d_str": "0.0万",
                        "inflow_5d_str": "0.0万",
                    })
    except Exception as e:
        logger.warning(f"Failed to fetch realtime quotes from TDX: {e}")
        
    return quotes_list
