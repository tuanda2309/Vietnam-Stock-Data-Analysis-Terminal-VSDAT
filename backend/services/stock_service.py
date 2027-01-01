import os
from datetime import datetime, time as dt_time, timedelta, timezone

import numpy as np
import pandas as pd
from flask import current_app

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

from constants import DEFAULT_HISTORY_DAYS, SOURCE
from services.analysis_service import analyze_signal, build_suggested_order
from services.data_sources import OHLCV_SOURCES, fetch_equity_ohlcv, fetch_latest_trade, fetch_price_limit
from services.market_service import analyze_vnindex_market
from utils.dataframe_utils import prepare_ohlcv_dataframe
from utils.helpers import round_number, round_vnd, safe_float
from utils.indicators import add_technical_indicators
from utils.json_utils import sanitize_for_json
from utils.risk import calculate_risk_management
from utils.simple_cache import cache_get, cache_set
from utils.support_resistance import find_support_resistance
from utils.validators import validate_symbol


try:
    VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh") if ZoneInfo else timezone(timedelta(hours=7))
except Exception:
    VN_TZ = timezone(timedelta(hours=7))

# UPCoM giao dịch đến 15:00, HOSE kết thúc giao dịch thỏa thuận cũng lúc 15:00.
MARKET_CLOSE = dt_time(15, 0)


def merge_latest_trade(df, trade):
    """
    Ghép lệnh khớp gần nhất vào chuỗi nến. NGÀY CỦA LỆNH KHỚP quyết định phiên hiện tại,
    không suy ra từ lịch, nên đúng cả ngày lễ, cuối tuần và mã tạm ngừng giao dịch.
    Trả về (df, ngày phiên hiện tại, giá hiện tại, pricing_mode).
    """
    last_date = df.iloc[-1]["time"].date()
    if trade is None or trade["time"].date() < last_date:
        return df, last_date, safe_float(df.iloc[-1]["close"]), "latest_history_close"

    price = trade["price"]
    session_date = trade["time"].date()
    df = df.copy()

    if session_date == last_date:
        idx = df.index[-1]
        trade_high = safe_float(trade.get("sessionHigh"), price)
        trade_low = safe_float(trade.get("sessionLow"), price)
        df.loc[idx, "close"] = price
        df.loc[idx, "high"] = max(safe_float(df.loc[idx, "high"], price), trade_high, price)
        df.loc[idx, "low"] = min(safe_float(df.loc[idx, "low"], price), trade_low, price)
        acc_vol = safe_float(trade.get("accumulatedVolume"))
        if acc_vol is not None and acc_vol > safe_float(df.loc[idx, "volume"], 0):
            df.loc[idx, "volume"] = acc_vol
        return df, session_date, price, "latest_trade_over_history_bar"

    # Lịch sử chưa có nến của phiên này: thêm nến tạm để chỉ báo cùng mốc với giá.
    bar_time = pd.Timestamp(session_date) + pd.Timedelta(hours=7)
    if df["time"].dt.tz is not None:
        bar_time = bar_time.tz_localize("Asia/Ho_Chi_Minh").tz_convert(df["time"].dt.tz)
    trade_open = safe_float(trade.get("sessionOpen"), price)
    trade_high = max(safe_float(trade.get("sessionHigh"), price), price)
    trade_low = min(safe_float(trade.get("sessionLow"), price), price)
    bar = {
        "time": bar_time,
        "open": trade_open,
        "high": trade_high,
        "low": trade_low,
        "close": price,
        "volume": safe_float(trade.get("accumulatedVolume"), 0) or 0,
    }
    df = pd.concat([df, pd.DataFrame([bar])], ignore_index=True)
    return df, session_date, price, "latest_trade_new_bar"


def reference_price_vnd(raw_value, previous_close):
    """
    Đổi giá tham chiếu từ nguồn về VNĐ. Giá tham chiếu luôn gần giá đóng cửa trước, nên
    giữa hai đơn vị (đồng / nghìn đồng, chênh 1000 lần) chọn đơn vị khớp hơn.
    """
    value = safe_float(raw_value)
    if value is None or value <= 0:
        return None
    return min((value, value * 1000), key=lambda item: abs(np.log(item / previous_close)))


def is_session_partial(session_date, now_vn):
    return session_date == now_vn.date() and now_vn.time() < MARKET_CLOSE


def build_status(price_change):
    if price_change > 0:
        return "up", "green"
    if price_change < 0:
        return "down", "red"
    return "unchanged", "yellow"


def get_stock_analysis_data(symbol):
    symbol_upper, validation_error = validate_symbol(symbol)
    if validation_error:
        return {"error": validation_error}, 400

    cache_key = f"stock-analysis:{symbol_upper}"
    cached_response = cache_get(cache_key)
    if cached_response is not None:
        cached_response["cache"] = {"hit": True, "ttlSeconds": int(os.environ.get("STOCK_CACHE_TTL_SECONDS", "60"))}
        return cached_response, 200

    try:
        current_time = datetime.now(VN_TZ)
        start_date = (current_time - timedelta(days=DEFAULT_HISTORY_DAYS)).strftime("%Y-%m-%d")
        end_date = current_time.strftime("%Y-%m-%d")

        try:
            raw_df = fetch_equity_ohlcv(symbol_upper, start=start_date, end=end_date, interval="1D")
        except Exception:
            current_app.logger.exception("Cannot fetch history data for %s", symbol_upper)
            current_app.logger.error(
                "OHLCV sources configured for %s: %s", symbol_upper, ",".join(OHLCV_SOURCES)
            )
            return {"error": "Nguồn dữ liệu chứng khoán tạm thời không phản hồi. Vui lòng thử lại sau."}, 502

        df = prepare_ohlcv_dataframe(raw_df, multiply_price_by_1000=True)

        if df is None or df.empty:
            return {"error": f"Không tìm thấy dữ liệu giao dịch cho mã: {symbol_upper}"}, 404

        if len(df) < 20:
            return {"error": f"Dữ liệu cho mã {symbol_upper} quá ít để phân tích kỹ thuật."}, 400

        history_last_date = df.iloc[-1]["time"].date()
        latest_history_close = safe_float(df.iloc[-1]["close"])

        trade = fetch_latest_trade(symbol_upper)
        df, session_date, current_price, pricing_mode = merge_latest_trade(df, trade)

        completed = df[df["time"].dt.date < session_date]
        previous_close = safe_float(completed.iloc[-1]["close"]) if not completed.empty else None

        if previous_close is None or previous_close <= 0 or current_price is None or current_price <= 0:
            return {"error": f"Không đủ dữ liệu giá để phân tích mã {symbol_upper}."}, 400

        price_limit = fetch_price_limit(symbol_upper, session_date) or {}
        exchange = price_limit.get("exchange")
        reference_price = reference_price_vnd(price_limit.get("referencePrice"), previous_close)
        reference_source = "exchange" if reference_price else "previous_close"
        reference_price = reference_price or previous_close

        df = add_technical_indicators(df)
        latest = df.iloc[-1]

        display_current_price = round_vnd(current_price)
        display_reference = round_vnd(reference_price)
        display_previous_close = round_vnd(previous_close)

        if display_current_price is None or display_current_price <= 0 or display_reference is None or display_reference <= 0:
            return {"error": f"Không đủ dữ liệu giá để phân tích mã {symbol_upper}."}, 400

        price_change = display_current_price - display_reference
        percent_change = (price_change / display_reference) * 100
        status, color = build_status(price_change)

        completed_volume = completed["volume"]
        volume_is_partial = is_session_partial(session_date, current_time)
        technical = {
            "rsi14": round_number(latest.get("RSI"), 2),
            "ma20": round_vnd(latest.get("MA20")),
            "ma50": round_vnd(latest.get("MA50")),
            "ma100": round_vnd(latest.get("MA100")),
            "ma200": round_vnd(latest.get("MA200")),
            "macd": round_number(latest.get("MACD"), 2),
            "macdSignal": round_number(latest.get("Signal_Line"), 2),
            "macdHistogram": round_number(latest.get("MACD_Histogram"), 2),
            "volume": round_number(latest.get("volume"), 0),
            # Trung bình 20 phiên TRƯỚC phiên hiện tại, không tính chính nó.
            "avgVolume20": round_number(completed_volume.tail(20).mean(), 0),
            "previousVolume": round_number(completed_volume.iloc[-1], 0),
            "previousAvgVolume20": round_number(completed_volume.iloc[-21:-1].mean(), 0),
            "volumeIsPartial": volume_is_partial,
            "bollingerUpper": round_vnd(latest.get("Bollinger_Upper")),
            "bollingerLower": round_vnd(latest.get("Bollinger_Lower")),
        }

        levels = find_support_resistance(
            completed, display_current_price, lookback=120, exchange=exchange, symbol=symbol_upper
        )
        risk_management = calculate_risk_management(display_current_price, technical, levels, exchange, symbol_upper)
        market = analyze_vnindex_market()
        signal_result = analyze_signal(display_current_price, technical, levels, risk_management, market, df)
        suggested_order = build_suggested_order(
            signal_result["signal"].get("action"), display_current_price, risk_management, levels, market,
            exchange, symbol_upper,
        )

        warnings = list(signal_result.get("warnings", []))
        # warnings.append("Nhận xét chỉ phục vụ học tập và phân tích dữ liệu, không phải khuyến nghị đầu tư.")
        if reference_source == "previous_close":
            warnings.append(
                "Chưa lấy được giá tham chiếu chính thức; % thay đổi đang so với giá đóng cửa "
                "phiên trước (mã UPCoM có thể khác bảng điện)."
            )
        if len(df) < 200:
            warnings.append("Dữ liệu chưa đủ 200 phiên nên chưa tính được MA200.")
        if market.get("warning"):
            warnings.append(market.get("warning"))
        warnings = list(dict.fromkeys(warnings))

        chart_df = df.tail(120).copy()
        chart_df["time"] = chart_df["time"].dt.strftime("%Y-%m-%d")
        chart_cols = [
            "time", "open", "high", "low", "close", "volume",
            "MA20", "MA50", "MA100", "MA200", "RSI",
            "MACD", "Signal_Line", "MACD_Histogram",
            "Bollinger_Upper", "Bollinger_Lower", "avgVolume20",
        ]
        chart_df = chart_df[chart_cols].replace([np.inf, -np.inf], np.nan)
        for col in ("open", "high", "low", "close", "volume", "MA20", "MA50", "MA100", "MA200", "Bollinger_Upper", "Bollinger_Lower", "avgVolume20"):
            chart_df[col] = chart_df[col].round(0)
        for col in ("RSI", "MACD", "Signal_Line", "MACD_Histogram"):
            chart_df[col] = chart_df[col].round(2)
        chart_df = chart_df.astype(object).where(chart_df.notna(), None)
        chart_data = chart_df.to_dict(orient="records")

        response = {
            "symbol": symbol_upper,
            "currentPrice": display_current_price,
            "referencePrice": display_reference,
            "previousClose": display_previous_close,
            "priceChange": round_number(price_change, 2),
            "percentChange": round_number(percent_change, 2),
            "status": status,
            "color": color,
            "rsi": technical["rsi14"],
            "ma20": technical["ma20"],
            "data": chart_data,
            "change": round_number(price_change, 2),
            "changePercent": round_number(percent_change, 2),
            "current_price": display_current_price,
            "reference_price": display_reference,
            "previous_close": display_previous_close,
            "price_change": round_number(price_change, 2),
            "price_change_percent": round_number(percent_change, 2),
            "open": round_vnd(latest.get("open")),
            "high": round_vnd(latest.get("high")),
            "low": round_vnd(latest.get("low")),
            "close": round_vnd(latest.get("close")),
            "volume": round_number(latest.get("volume"), 0),
            "time": session_date.isoformat(),
            "pricingMeta": {
                "pricingMode": pricing_mode,
                "historySource": getattr(raw_df, "attrs", {}).get("source", SOURCE),
                "serverTimeVietnam": current_time.strftime("%Y-%m-%d %H:%M:%S %z"),
                "historyLastDate": str(history_last_date),
                "sessionDate": str(session_date),
                "hasIntraday": trade is not None,
                "latestHistoryClose": round_vnd(latest_history_close),
                "exchange": exchange,
                "referenceSource": reference_source,
                "volumeIsPartial": volume_is_partial,
            },
            "technical": technical,
            "levels": levels,
            "riskManagement": risk_management,
            "market": market,
            "signal": signal_result.get("signal"),
            "suggestedOrder": suggested_order,
            "reasons": signal_result.get("reasons", []),
            "warnings": warnings,
            "cache": {"hit": False, "ttlSeconds": int(os.environ.get("STOCK_CACHE_TTL_SECONDS", "60"))},
        }

        response = sanitize_for_json(response)
        cache_set(cache_key, response, int(os.environ.get("STOCK_CACHE_TTL_SECONDS", "60")))

        current_app.logger.info(
            "Stock analysis ok symbol=%s mode=%s current=%s reference=%s(%s) change=%s pct=%s",
            symbol_upper,
            pricing_mode,
            response["currentPrice"],
            response["referencePrice"],
            reference_source,
            response["priceChange"],
            response["percentChange"],
        )

        return response, 200

    except Exception:
        current_app.logger.exception("Stock analysis failed for %s", symbol_upper)
        return {"error": "Lỗi hệ thống khi phân tích mã cổ phiếu. Vui lòng thử lại sau."}, 500
