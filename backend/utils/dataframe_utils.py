import numpy as np
import pandas as pd

from utils.helpers import normalize_price_value


OHLCV_COLUMNS = ["open", "high", "low", "close", "volume"]


def prepare_ohlcv_dataframe(df, multiply_price_by_1000=True):
    """
    Chuẩn hóa OHLCV từ vnstock về DataFrame an toàn:
    - time tăng dần
    - open/high/low/close/volume là số
    - thiếu open/high/low thì fallback bằng close để frontend không crash
    - thiếu volume thì fallback 0
    """
    if df is None or getattr(df, "empty", True):
        return pd.DataFrame()

    df = df.copy()

    if "time" not in df.columns:
        if "date" in df.columns:
            df = df.rename(columns={"date": "time"})
        elif "tradingDate" in df.columns:
            df = df.rename(columns={"tradingDate": "time"})
        else:
            return pd.DataFrame()

    df["time"] = pd.to_datetime(df["time"], errors="coerce")
    df = df.dropna(subset=["time"]).sort_values("time").drop_duplicates(subset=["time"]).reset_index(drop=True)

    for col in OHLCV_COLUMNS:
        if col not in df.columns:
            df[col] = np.nan
        df[col] = pd.to_numeric(df[col], errors="coerce")
        if col != "volume" and multiply_price_by_1000:
            df[col] = df[col].apply(lambda x: normalize_price_value(x, True))

    df = df.dropna(subset=["close"]).reset_index(drop=True)

    if df.empty:
        return pd.DataFrame()

    for col in ["open", "high", "low"]:
        df[col] = df[col].where(df[col].notna(), df["close"])

    df["volume"] = df["volume"].fillna(0).clip(lower=0)

    return df[["time", "open", "high", "low", "close", "volume"]]


def summarize_ohlcv_quality(df, start_date, end_date):
    """Đếm vấn đề trong dữ liệu THÔ của khoảng ngày, trước khi bị lọc/lấp ở trên."""
    result = {"duplicatedDates": 0, "missingClose": 0, "filledPrices": 0, "filledVolume": 0}
    if df is None or getattr(df, "empty", True) or "time" not in df.columns:
        return result

    days = pd.to_datetime(df["time"], errors="coerce").map(lambda t: None if pd.isna(t) else t.date())
    df = df[days.map(lambda d: d is not None and start_date <= d <= end_date)]
    if df.empty:
        return result

    values = {
        col: pd.to_numeric(df[col], errors="coerce") if col in df.columns else pd.Series(np.nan, index=df.index)
        for col in OHLCV_COLUMNS
    }
    has_close = values["close"].notna()
    result["duplicatedDates"] = int(days.loc[df.index].duplicated().sum())
    result["missingClose"] = int((~has_close).sum())
    result["filledPrices"] = int(sum(values[c][has_close].isna().sum() for c in ["open", "high", "low"]))
    result["filledVolume"] = int(values["volume"][has_close].isna().sum())
    return result
