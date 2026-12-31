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
    Lệnh khớp gần nhất: {"price": VNĐ, "time": giờ VN, "accumulatedVolume": float|None}.
    Trả None nếu nguồn không hỗ trợ hoặc lỗi.
    """
    source = _first_source(_TRADE_SOURCES)
    if source is None:
        return None
    try:
        # limit giữ các dòng mới nhất; không truyền limit sẽ tải toàn bộ khớp lệnh cả phiên.
        trades = Market(source).equity(symbol).trades(limit=100)
        if trades is None or trades.empty or "price" not in trades.columns or "time" not in trades.columns:
            return None

        trades = trades.copy()
        trades["time"] = trades["time"].map(_to_vn_timestamp)
        trades = trades.dropna(subset=["time", "price"]).sort_values("time")
        if trades.empty:
            return None

        latest = trades.iloc[-1]
        price = normalize_price_value(latest["price"], True)
        if price is None or price <= 0:
            return None
        return {
            "price": price,
            "time": latest["time"],
            "accumulatedVolume": safe_float(latest.get("accumulated_volume")),
        }
    except Exception:
        _LOGGER.warning("Cannot fetch latest trade for %s", symbol, exc_info=True)
        return None


def _load_price_limits(source, day_text):
    from vnstock import Reference

    frame = Reference(source).equity.price_limits(date=day_text)
    if frame is None or frame.empty:
        return {}
    if "board" in frame.columns:
        main_board = frame[frame["board"].astype(str).str.upper() == "G1"]
        frame = main_board if not main_board.empty else frame
    return {str(row["symbol"]).upper(): row for row in frame.to_dict(orient="records")}


def fetch_price_limit(symbol, session_date):
    """
    Giá tham chiếu chính thức và sàn niêm yết của một phiên:
    {"referencePrice": số thô từ nguồn, "exchange": "HOSE"|"UPCOM"|...}, hoặc None.
    Cần thiết vì giá tham chiếu UPCoM là giá bình quân, không phải giá đóng cửa.
    """
    source = _first_source(_REFERENCE_SOURCES)
    if source is None:
        return None

    day_text = session_date.isoformat()
    now = time.monotonic()
    with _REFERENCE_LOCK:
        cached = _REFERENCE_CACHE.get(day_text)

    if cached is None or cached[0] <= now:
        try:
            rows = _load_price_limits(source, day_text)
        except Exception:
            _LOGGER.warning("Cannot fetch price limits for %s", day_text, exc_info=True)
            rows = {}
        ttl = _REFERENCE_TTL_SECONDS if rows else _REFERENCE_RETRY_SECONDS
        cached = (now + ttl, rows)
        with _REFERENCE_LOCK:
            if len(_REFERENCE_CACHE) > 5:
                _REFERENCE_CACHE.clear()
            _REFERENCE_CACHE[day_text] = cached

    row = cached[1].get(symbol)
    if row is None:
        return None
    exchange = str(row.get("exchange") or "").upper() or None
    return {
        "referencePrice": safe_float(row.get("reference_price")),
        "exchange": "HOSE" if exchange == "HSX" else exchange,
    }
