import pandas as pd
import numpy as np


# ==========================================================
# CHỈ BÁO KỸ THUẬT
# ==========================================================

def _rsi_from_averages(avg_gain, avg_loss):
    if avg_gain == 0 and avg_loss == 0:
        return 50.0
    if avg_loss == 0:
        return 100.0
    return 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))


def calculate_rsi(series, period=14):
    """
    RSI theo chuẩn Wilder (khớp TradingView / TA-Lib):
    - Khởi tạo avg_gain/avg_loss tại phiên thứ `period + 1` bằng SMA của `period` thay đổi giá đầu tiên.
    - Từ phiên sau làm mượt Wilder: (prev * (period - 1) + current) / period.
    - Các phiên chưa đủ `period` thay đổi giá (0..period-1) trả về NaN.
    """
    series = pd.to_numeric(series, errors="coerce")
    result = pd.Series(np.nan, index=series.index, dtype=float)
    if period <= 0 or len(series) <= period:
        return result

    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)

    valid_positions = np.flatnonzero(delta.notna().to_numpy())
    if len(valid_positions) < period:
        return result

    seed_positions = valid_positions[:period]
    seed_pos = int(seed_positions[-1])
    gain_vals = gain.to_numpy(dtype=float)
    loss_vals = loss.to_numpy(dtype=float)
    out_vals = np.full(len(series), np.nan, dtype=float)

    avg_gain = float(np.mean(gain_vals[seed_positions]))
    avg_loss = float(np.mean(loss_vals[seed_positions]))
    out_vals[seed_pos] = _rsi_from_averages(avg_gain, avg_loss)

    for i in range(seed_pos + 1, len(series)):
        g = gain_vals[i]
        l = loss_vals[i]
        if np.isnan(g) or np.isnan(l):
            continue
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
        out_vals[i] = _rsi_from_averages(avg_gain, avg_loss)

    return pd.Series(out_vals, index=series.index, dtype=float)


def calculate_macd(series, fast=12, slow=26, signal=9):
    """MACD chuẩn: chỉ xuất giá trị khi đủ số phiên tối thiểu cho EMA chậm và đường Signal."""
    series = pd.to_numeric(series, errors="coerce")
    ema_fast = series.ewm(span=fast, min_periods=fast, adjust=False).mean()
    ema_slow = series.ewm(span=slow, min_periods=slow, adjust=False).mean()
    macd_line = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, min_periods=signal, adjust=False).mean()
    hist = macd_line - signal_line
    return macd_line, signal_line, hist


def calculate_bollinger_bands(series, window=20, num_sd=2):
    series = pd.to_numeric(series, errors="coerce")
    ma = series.rolling(window=window).mean()
    # Bollinger chuẩn (TradingView, v.v.) dùng độ lệch chuẩn tổng thể, ddof=0.
    sd = series.rolling(window=window).std(ddof=0)
    upper_band = ma + (sd * num_sd)
    lower_band = ma - (sd * num_sd)
    return upper_band, lower_band


def add_technical_indicators(df):
    """Thêm MA, RSI, MACD, Bollinger, Volume trung bình. MA chỉ có khi đã đủ số phiên."""
    df = df.copy()
    close = df["close"]

    df["MA20"] = close.rolling(window=20).mean()
    df["MA50"] = close.rolling(window=50).mean()
    df["MA100"] = close.rolling(window=100).mean()
    df["MA200"] = close.rolling(window=200).mean()
    df["RSI"] = calculate_rsi(close, 14)

    macd_line, signal_line, hist = calculate_macd(close)
    df["MACD"] = macd_line
    df["Signal_Line"] = signal_line
    df["MACD_Histogram"] = hist

    upper, lower = calculate_bollinger_bands(close)
    df["Bollinger_Upper"] = upper
    df["Bollinger_Lower"] = lower

    # Đồng nhất với technical.avgVolume20: trung bình 20 phiên TRƯỚC phiên hiện tại.
    df["avgVolume20"] = df["volume"].shift(1).rolling(window=20, min_periods=1).mean()
    return df
