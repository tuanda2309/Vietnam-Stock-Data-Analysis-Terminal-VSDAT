"""Cấu hình nguồn dữ liệu vnstock và các lời gọi ra ngoài (nến, lệnh khớp, giá tham chiếu)."""
import logging
import os
import threading
import time

import pandas as pd
from vnstock import Market, sources

from constants import SOURCE
from utils.helpers import normalize_price_value, safe_float

_LOGGER = logging.getLogger(__name__)

_CREDENTIAL_KEYS = {
    "dnse": ("DNSE_API_KEY", "DNSE_API_SECRET"),
    "fhsc": ("FHSC_API_KEY",),
    "ssi": ("SSI_API_KEY", "SSI_API_SECRET"),
}
_TRADE_SOURCES = ("dnse", "tcbs")
_REFERENCE_SOURCES = ("dnse", "ssi")

_REFERENCE_TTL_SECONDS = 30 * 60
_REFERENCE_RETRY_SECONDS = 60
_REFERENCE_CACHE = {}  # ngày (YYYY-MM-DD) -> (hết hạn lúc, {mã: dòng})
_REFERENCE_LOCK = threading.Lock()


def _has_source_credentials(source):
    keys = _CREDENTIAL_KEYS.get(source)
    return bool(keys) and all(os.environ.get(key, "").strip() for key in keys)


def configure_ohlcv_source_fallbacks():
    """Chỉ dùng những nguồn đã có khóa API, kể cả nguồn chính (VNSTOCK_SOURCE)."""
    fallbacks = os.environ.get("VNSTOCK_FALLBACK_SOURCES", "fhsc,ssi")
    candidates = [SOURCE] + [item.strip().lower() for item in fallbacks.split(",")]

    configured = []
    for source in candidates:
        if not source or source in configured:
            continue
        # Nguồn không nằm trong bảng khóa (ví dụ tcbs) được tin theo cấu hình của người dùng.
        if _has_source_credentials(source) or (source == SOURCE and source not in _CREDENTIAL_KEYS):
            configured.append(source)

    # Không nguồn nào có khóa: giữ nguồn chính để thư viện báo lỗi thiếu khóa rõ ràng.
    configured = configured or [SOURCE]

    for route in ("market.equity.ohlcv", "market.index.ohlcv"):
        sources.use(*configured, route=route)
    return tuple(configured)


OHLCV_SOURCES = configure_ohlcv_source_fallbacks()


def _fetch_with_fallback(make_asset, label, query):
    """
    Thử lần lượt từng nguồn. Vnstock dừng hẳn (không tự chuyển nguồn) khi khóa sai
    hoặc hết hạn, nên việc chuyển nguồn phải làm ở đây.
    """
    last_error = None
    empty_frame = None
    for source in OHLCV_SOURCES:
        try:
            frame = make_asset().ohlcv(source=source, **query)
        except Exception as exc:  # lỗi khóa, mạng, hạn mức...
            _LOGGER.warning("OHLCV source %s failed for %s", source, label, exc_info=True)
            last_error = exc
            continue
        if frame is not None and not frame.empty:
            frame.attrs.setdefault("source", source)
            return frame
        empty_frame = frame

    if empty_frame is None and last_error is not None:
        raise last_error
    return empty_frame


def fetch_equity_ohlcv(symbol, **query):
    return _fetch_with_fallback(lambda: Market().equity(symbol), symbol, query)


def fetch_index_ohlcv(symbol, **query):
    return _fetch_with_fallback(lambda: Market().index(symbol), symbol, query)


def _matching_sources(supported):
    return [source for source in OHLCV_SOURCES if source in supported]


def _first_source(supported):
    return next((source for source in OHLCV_SOURCES if source in supported), None)


def _to_vn_timestamp(value):
    stamp = pd.to_datetime(value, errors="coerce")
    if pd.isna(stamp):
        return None
    if stamp.tzinfo is not None:
        stamp = stamp.tz_convert("Asia/Ho_Chi_Minh")
    return stamp


def fetch_latest_trade(symbol):
    """
    Lệnh khớp gần nhất: {"price": VNĐ, "time": giờ VN, "accumulatedVolume": float|None, ...}.
    Thử lần lượt các nguồn khớp lệnh đã cấu hình; trả None nếu không có nguồn hoặc lỗi.
    """
    for source in _matching_sources(_TRADE_SOURCES):
        try:
            # limit giữ các dòng mới nhất; không truyền limit sẽ tải toàn bộ khớp lệnh cả phiên.
            trades = Market(source).equity(symbol).trades(limit=100)
            if trades is None or trades.empty or "price" not in trades.columns or "time" not in trades.columns:
                continue

            trades = trades.copy()
            trades["time"] = trades["time"].map(_to_vn_timestamp)
            trades = trades.dropna(subset=["time", "price"]).sort_values("time")
            if trades.empty:
                continue

            latest = trades.iloc[-1]
            price = normalize_price_value(latest["price"], True)
            if price is None or price <= 0:
                continue

            session_date = latest["time"].date()
            same_day = trades[trades["time"].map(lambda t: t.date() == session_date)]
            day_prices = pd.to_numeric(
                same_day["price"].map(lambda p: normalize_price_value(p, True)),
                errors="coerce",
            ).dropna()
            day_prices = day_prices[day_prices > 0]

            session_open = float(day_prices.iloc[0]) if not day_prices.empty else price
            session_high = float(day_prices.max()) if not day_prices.empty else price
            session_low = float(day_prices.min()) if not day_prices.empty else price

            return {
                "price": price,
                "time": latest["time"],
                "accumulatedVolume": safe_float(latest.get("accumulated_volume")),
                "sessionOpen": session_open,
                "sessionHigh": session_high,
                "sessionLow": session_low,
                "source": source,
            }
        except Exception:
            _LOGGER.warning("Cannot fetch latest trade for %s from %s", symbol, source, exc_info=True)
    return None


def _board_priority(board_value):
    board = str(board_value or "").strip().upper()
    if board == "G1":
        return 0
    if board == "MAIN":
        return 1
    if not board or board == "NAN" or board == "NONE":
        return 2
    return 3


def _load_price_limits(source, day_text):
    from vnstock import Reference

    frame = Reference(source).equity.price_limits(date=day_text)
    if frame is None or frame.empty or "symbol" not in frame.columns:
        return {}

    result = {}
    priorities = {}
    has_board = "board" in frame.columns
    for row in frame.to_dict(orient="records"):
        raw_sym = row.get("symbol")
        if raw_sym is None or pd.isna(raw_sym):
            continue
        sym = str(raw_sym).strip().upper()
        if not sym:
            continue
        prio = _board_priority(row.get("board")) if has_board else 0
        if sym not in priorities or prio < priorities[sym]:
            priorities[sym] = prio
            result[sym] = row
    return result


def fetch_price_limit(symbol, session_date):
    """
    Giá tham chiếu chính thức và sàn niêm yết của một phiên:
    {"referencePrice": số thô từ nguồn, "exchange": "HOSE"|"UPCOM"|...}, hoặc None.
    Thử lần lượt các nguồn tham chiếu đã cấu hình (failover nếu nguồn chính lỗi).
    """
    sources_to_try = _matching_sources(_REFERENCE_SOURCES)
    if not sources_to_try:
        return None

    day_text = session_date.isoformat()
    now = time.monotonic()

    for source in sources_to_try:
        cache_key = (source, day_text)
        with _REFERENCE_LOCK:
            cached = _REFERENCE_CACHE.get(cache_key)

        if cached is None or cached[0] <= now:
            try:
                rows = _load_price_limits(source, day_text)
            except Exception:
                _LOGGER.warning("Cannot fetch price limits for %s from %s", day_text, source, exc_info=True)
                rows = {}
            ttl = _REFERENCE_TTL_SECONDS if rows else _REFERENCE_RETRY_SECONDS
            cached = (now + ttl, rows)
            with _REFERENCE_LOCK:
                if len(_REFERENCE_CACHE) > 10:
                    _REFERENCE_CACHE.clear()
                _REFERENCE_CACHE[cache_key] = cached

        row = cached[1].get(symbol)
        if row is not None:
            exchange = str(row.get("exchange") or "").upper() or None
            return {
                "referencePrice": safe_float(row.get("reference_price")),
                "exchange": "HOSE" if exchange == "HSX" else exchange,
            }

    return None
