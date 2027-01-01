import numpy as np
import pandas as pd

from utils.helpers import normalize_price_value


OHLCV_COLUMNS = ["open", "high", "low", "close", "volume"]
VN_TIMEZONE = "Asia/Ho_Chi_Minh"


def _find_time_column(df):
    for col in ("time", "date", "tradingDate"):
        if col in df.columns:
            return col
    return None


def _to_vn_datetime(series):
    """Chuyển chuỗi thời gian sang datetime; nếu có múi giờ (vd UTC) thì đổi về giờ VN."""
    parsed = pd.to_datetime(series, errors="coerce")
    if isinstance(parsed.dtype, pd.DatetimeTZDtype):
        return parsed.dt.tz_convert(VN_TIMEZONE)
    return parsed


def prepare_ohlcv_dataframe(df, multiply_price_by_1000=True):
    """
    Chuẩn hóa OHLCV từ vnstock về DataFrame an toàn:
    - time theo múi giờ VN (nếu có tz), tăng dần, loại trùng theo ngày giao dịch (giữ bản mới nhất)
    - open/high/low/close/volume là số; lọc bỏ phiên close <= 0
    - thiếu hoặc <= 0 ở open/high/low thì fallback bằng close để frontend không crash
    - thiếu volume thì fallback 0
    """
    if df is None or getattr(df, "empty", True):
        return pd.DataFrame()

    df = df.copy()

    time_col = _find_time_column(df)
    if time_col is None:
        return pd.DataFrame()
    if time_col != "time":
        df = df.rename(columns={time_col: "time"})

    df["time"] = _to_vn_datetime(df["time"])
    df = df.dropna(subset=["time"]).sort_values("time")
    df["_trade_date"] = df["time"].dt.date
    df = df.drop_duplicates(subset=["_trade_date"], keep="last").drop(columns=["_trade_date"]).reset_index(drop=True)

    for col in OHLCV_COLUMNS:
        if col not in df.columns:
            df[col] = np.nan
        df[col] = pd.to_numeric(df[col], errors="coerce")
        if col != "volume" and multiply_price_by_1000:
            df[col] = df[col].apply(lambda x: normalize_price_value(x, True))

    df = df.dropna(subset=["close"])
    df = df[df["close"] > 0].reset_index(drop=True)

    if df.empty:
        return pd.DataFrame()

    for col in ["open", "high", "low"]:
        df[col] = df[col].where(df[col].notna() & (df[col] > 0), df["close"])

    df["volume"] = df["volume"].fillna(0).clip(lower=0)

    return df[["time", "open", "high", "low", "close", "volume"]]


def summarize_ohlcv_quality(df, start_date, end_date):
    """Đếm vấn đề trong dữ liệu THÔ của khoảng ngày, trước khi bị lọc/lấp ở trên."""
    result = {"duplicatedDates": 0, "missingClose": 0, "filledPrices": 0, "filledVolume": 0}
    if df is None or getattr(df, "empty", True):
        return result

    time_col = _find_time_column(df)
    if time_col is None:
        return result

    parsed_time = _to_vn_datetime(df[time_col])
    days = parsed_time.map(lambda t: None if pd.isna(t) else t.date())
    df = df[days.map(lambda d: d is not None and start_date <= d <= end_date)]
    if df.empty:
        return result

    values = {
        col: pd.to_numeric(df[col], errors="coerce") if col in df.columns else pd.Series(np.nan, index=df.index)
        for col in OHLCV_COLUMNS
    }
    has_close = values["close"].notna() & (values["close"] > 0)
    result["duplicatedDates"] = int(days.loc[df.index].duplicated().sum())
    result["missingClose"] = int((~has_close).sum())
    result["filledPrices"] = int(
        sum((values[c][has_close].isna() | (values[c][has_close] <= 0)).sum() for c in ["open", "high", "low"])
    )
    result["filledVolume"] = int(values["volume"][has_close].isna().sum())
    return result
