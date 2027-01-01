from __future__ import annotations

from typing import Any, Dict

import numpy as np
import pandas as pd

from utils.indicators import calculate_rsi

from .formatters import _chart_date_text, _date_text, _safe_float, _safe_value

RSI_PERIOD = 14


def _prepare_analysis_dataframe(df: pd.DataFrame, start_ts=None, end_exclusive=None) -> pd.DataFrame:
    """
    Tính chỉ số trên TOÀN BỘ chuỗi (gồm dữ liệu khởi động trước kỳ) rồi mới cắt theo
    khoảng ngày, để các dòng đầu kỳ có đủ MA/RSI và % thay đổi đúng. Lũy kế, đỉnh và
    drawdown được tính trong phạm vi kỳ.
    """
    data = df.copy()
    data["time"] = pd.to_datetime(data["time"])
    data = data.sort_values("time").reset_index(drop=True)

    required_cols = ["time", "open", "high", "low", "close", "volume"]
    for col in required_cols:
        if col not in data.columns:
            raise ValueError(f"Thiếu cột dữ liệu bắt buộc: {col}")

    numeric_cols = ["open", "high", "low", "close", "volume"]
    for col in numeric_cols:
        data[col] = pd.to_numeric(data[col], errors="coerce")

    data = data.dropna(subset=["time", "open", "high", "low", "close", "volume"]).reset_index(drop=True)

    data["PrevClose"] = data["close"].shift(1)
    data["PrevMonth"] = data["time"].shift(1).dt.strftime("%Y-%m")
    data["Change"] = (data["close"] - data["PrevClose"]).fillna(0)
    returns = data["close"].pct_change().replace([np.inf, -np.inf], np.nan)
    data["PercentChangeRaw"] = returns.fillna(0)
    data["DailyReturn"] = data["PercentChangeRaw"]

    data["MA5"] = data["close"].rolling(window=5).mean()
    data["MA10"] = data["close"].rolling(window=10).mean()
    data["MA20"] = data["close"].rolling(window=20).mean()
    data["Volatility5"] = returns.rolling(window=5).std()
    data["Volatility20"] = returns.rolling(window=20).std()

    # Cùng công thức Wilder chuẩn với web; 14 phiên đầu tự động để NaN.
    data["RSI14"] = calculate_rsi(data["close"], RSI_PERIOD)

    data["VolumeMA5"] = data["volume"].rolling(window=5).mean()
    data["VolumeRatio5"] = (
        data["volume"] / data["VolumeMA5"].replace(0, np.nan)
    ).replace([np.inf, -np.inf], np.nan)

    def signal(row):
        ma5 = row.get("MA5")
        if ma5 is None or pd.isna(ma5):
            return "Chưa đủ dữ liệu"
        return "Trên MA5" if row["close"] >= ma5 else "Dưới MA5"

    data["Signal"] = data.apply(signal, axis=1)
    data["ChartDate"] = data["time"].apply(_chart_date_text)

    if start_ts is not None:
        data = data[data["time"] >= start_ts]
    if end_exclusive is not None:
        data = data[data["time"] < end_exclusive]
    data = data.reset_index(drop=True)

    # Dùng giá đóng cửa liền trước kỳ (nếu có) làm mốc tính lũy kế để khớp với hiệu suất tháng.
    if not data.empty:
        prev_before_start = _safe_float(data["PrevClose"].iloc[0])
        base_close = prev_before_start if prev_before_start > 0 else _safe_float(data["close"].iloc[0])
    else:
        base_close = 0
    data["CumulativeReturn"] = data["close"] / base_close - 1 if base_close else 0
    data["Peak"] = data["close"].cummax()
    data["Drawdown"] = (data["close"] / data["Peak"] - 1).replace([np.inf, -np.inf], 0).fillna(0)

    return data


def _trend_assessment(period_pct: float) -> str:
    if period_pct >= 0.10:
        return "Tăng mạnh"
    if period_pct >= 0.03:
        return "Tăng"
    if period_pct > -0.03:
        return "Ổn định"
    if period_pct > -0.10:
        return "Giảm"
    return "Giảm mạnh"


def _risk_assessment(max_drawdown: float, avg_abs_change: float) -> str:
    if abs(max_drawdown) >= 0.15 or avg_abs_change >= 0.035:
        return "Cao"
    if abs(max_drawdown) >= 0.07 or avg_abs_change >= 0.02:
        return "Trung bình"
    return "Thấp"


def _rsi_comment(rsi: Any) -> str:
    if rsi is None or pd.isna(rsi):
        return "Chưa đủ dữ liệu"
    value = float(rsi)
    if value >= 70:
        return "Quá mua (từ 70)"
    if value <= 30:
        return "Quá bán (từ 30 trở xuống)"
    return "Trung tính"


def _rsi_state(rsi: Any) -> str:
    if rsi is None or pd.isna(rsi):
        return "chưa đủ dữ liệu để đánh giá"
    if float(rsi) >= 70:
        return "đang ở vùng quá mua"
    if float(rsi) <= 30:
        return "đang ở vùng quá bán"
    return "trạng thái trung tính"


def _technical_state(end_close: float, ma5: Any, ma20: Any) -> str:
    if ma5 is None or ma20 is None:
        return "Chưa đủ dữ liệu"
    if end_close >= float(ma5) and end_close >= float(ma20):
        return "Tích cực"
    if end_close < float(ma5) and end_close < float(ma20):
        return "Yếu"
    return "Cần theo dõi"


def _liquidity_state(ratio: float) -> str:
    if ratio >= 1.2:
        return "Cải thiện"
    if ratio <= 0.8:
        return "Suy giảm"
    return "Ổn định"


def _calculate_metrics(symbol_upper: str, data: pd.DataFrame) -> Dict[str, Any]:
    first = data.iloc[0]
    last = data.iloc[-1]

    prev_before_start = _safe_float(first.get("PrevClose"))
    start_close = prev_before_start if prev_before_start > 0 else _safe_float(first["close"])
    end_close = _safe_float(last["close"])
    period_change = end_close - start_close
    period_pct = period_change / start_close if start_close else 0

    high_idx = data["high"].idxmax()
    low_idx = data["low"].idxmin()
    max_volume_idx = data["volume"].idxmax()
    max_up_idx = data["PercentChangeRaw"].idxmax()
    max_down_idx = data["PercentChangeRaw"].idxmin()
    max_drawdown_idx = data["Drawdown"].idxmin()

    max_drawdown = _safe_float(data.loc[max_drawdown_idx, "Drawdown"])
    # Bỏ phiên không có giá trước đó (phiên niêm yết đầu tiên) khỏi biến động bình quân.
    has_previous = data["PrevClose"].notna() if "PrevClose" in data.columns else data.index >= 0
    avg_abs_change = _safe_float(data.loc[has_previous, "PercentChangeRaw"].abs().mean())

    ma5 = _safe_value(last.get("MA5"))
    ma10 = _safe_value(last.get("MA10"))
    ma20 = _safe_value(last.get("MA20"))
    rsi14 = _safe_value(last.get("RSI14"))

    avg_volume = _safe_float(data["volume"].mean())
    recent_volume_ratio = _safe_float(data["volume"].tail(5).mean()) / avg_volume if avg_volume else 0

    def ma_position(ma_value, ma_name):
        if ma_value is None or pd.isna(ma_value):
            return f"chưa đủ dữ liệu {ma_name}"
        return f"trên {ma_name}" if end_close >= float(ma_value) else f"dưới {ma_name}"

    trend_label = _trend_assessment(period_pct)
    risk_label = _risk_assessment(max_drawdown, avg_abs_change)

    return {
        "symbol": symbol_upper,
        "start_date": _date_text(data["time"].min()),
        "end_date": _date_text(data["time"].max()),
        "trading_days": int(len(data)),
        "completed_date": pd.Timestamp.now(tz="Asia/Ho_Chi_Minh").strftime("%d/%m/%Y"),
        "start_close": start_close,
        "end_close": end_close,
        "period_change": period_change,
        "period_pct": period_pct,
        "period_high": _safe_float(data.loc[high_idx, "high"]),
        "period_high_date": _date_text(data.loc[high_idx, "time"]),
        "period_low": _safe_float(data.loc[low_idx, "low"]),
        "period_low_date": _date_text(data.loc[low_idx, "time"]),
        "recent_low": _safe_float(data["low"].tail(20).min()),
        "recent_low_sessions": min(20, len(data)),
        "avg_volume": avg_volume,
        "avg_volume_million": avg_volume / 1_000_000,
        "recent_volume_ratio": recent_volume_ratio,
        "liquidity_label": _liquidity_state(recent_volume_ratio),
        "max_volume": _safe_float(data.loc[max_volume_idx, "volume"]),
        "max_volume_date": _date_text(data.loc[max_volume_idx, "time"]),
        "max_up_date": _date_text(data.loc[max_up_idx, "time"]),
        "max_up_pct": _safe_float(data.loc[max_up_idx, "PercentChangeRaw"]),
        "max_down_date": _date_text(data.loc[max_down_idx, "time"]),
        "max_down_pct": _safe_float(data.loc[max_down_idx, "PercentChangeRaw"]),
        "max_drawdown": max_drawdown,
        "max_drawdown_date": _date_text(data.loc[max_drawdown_idx, "time"]),
        "avg_abs_change": avg_abs_change,
        "ma5": ma5,
        "ma10": ma10,
        "ma20": ma20,
        "rsi14": rsi14,
        "rsi_comment": _rsi_comment(rsi14),
        "rsi_state": _rsi_state(rsi14),
        "technical_label": _technical_state(end_close, ma5, ma20),
        "last_signal": last.get("Signal", ""),
        "ma5_position": ma_position(ma5, "MA5"),
        "ma10_position": ma_position(ma10, "MA10"),
        "ma20_position": ma_position(ma20, "MA20"),
        "trend_label": trend_label,
        "risk_label": risk_label,
        "trend_word": "tăng" if period_change > 0 else "giảm" if period_change < 0 else "đi ngang",
    }


def _build_monthly_summary(data: pd.DataFrame) -> pd.DataFrame:
    temp = data.copy()
    temp["Month"] = temp["time"].dt.strftime("%Y-%m")
    rows = []
    for month, group in temp.groupby("Month", sort=True):
        first = group.iloc[0]
        last = group.iloc[-1]
        # Giá mốc: đóng cửa cuối tháng trước. Nếu kỳ bắt đầu giữa tháng thì là phiên đầu kỳ.
        previous_close = first.get("PrevClose")
        if pd.isna(previous_close) or first.get("PrevMonth") == month:
            base_price = _safe_float(first["close"])
        else:
            base_price = _safe_float(previous_close)
        end_price = _safe_float(last["close"])
        monthly_return = end_price / base_price - 1 if base_price else 0
        if monthly_return > 0.01:
            comment = "Tăng"
        elif monthly_return < -0.01:
            comment = "Giảm"
        else:
            comment = "Ổn định"
        rows.append(
            {
                "Tháng": month,
                "Số phiên": int(len(group)),
                "Giá mốc": base_price,
                "Giá cuối": end_price,
                "Hiệu suất tháng": monthly_return,
                "KL TB (triệu cp)": _safe_float(group["volume"].mean()) / 1_000_000,
                "Cao nhất": _safe_float(group["high"].max()),
                "Thấp nhất": _safe_float(group["low"].min()),
                "Nhận xét": comment,
            }
        )
    return pd.DataFrame(rows)
