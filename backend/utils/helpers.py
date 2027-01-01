import math
import re

import pandas as pd


# ==========================================================
# HELPER CƠ BẢN
# ==========================================================

def safe_float(value, default=None):
    """Ép dữ liệu về float an toàn, tránh crash khi gặp NaN/None/string lỗi."""
    try:
        if value is None:
            return default
        if pd.isna(value):
            return default
        return float(value)
    except Exception:
        return default

def round_number(value, digits=2):
    value = safe_float(value)
    if value is None:
        return None
    return round(value, digits)

def round_vnd(value):
    """Giá quan sát được (khớp lệnh, nến, MA): giữ nguyên, chỉ làm tròn tới đồng."""
    value = safe_float(value)
    if value is None:
        return None
    return int(round(value))

def tick_size(price, exchange=None, symbol=None):
    """
    Bước giá. HOSE: 10/50/100đ theo mức giá; ETF, chứng chỉ quỹ đóng và chứng quyền 10đ.
    UPCoM, HNX hoặc chưa biết sàn: 100đ (là giá đặt lệnh hợp lệ trên mọi sàn).
    """
    if exchange != "HOSE":
        return 100
    if symbol and (
        symbol.startswith(("FUE", "E1VF", "FUC"))
        or re.fullmatch(r"C[A-Z0-9]{3}\d{4}", symbol)
    ):
        return 10
    if price < 10_000:
        return 10
    if price < 50_000:
        return 50
    return 100

def round_price_vn(value, exchange=None, symbol=None, mode="nearest"):
    """Làm tròn MỨC GIÁ GỢI Ý (hỗ trợ, vùng mua, stop loss...) theo bước giá."""
    value = safe_float(value)
    if value is None:
        return None
    tick = tick_size(value, exchange, symbol)
    steps = value / tick
    if mode == "down":
        steps = math.floor(steps + 1e-6)
    elif mode == "up":
        steps = math.ceil(steps - 1e-6)
    else:
        steps = math.floor(steps + 0.5)
    return int(steps * tick)

def normalize_price_value(value, multiply_by_1000=True):
    """
    vnstock trả giá nến và khớp lệnh theo NGHÌN ĐỒNG: luôn đổi sang VNĐ.
    Không đoán đơn vị theo độ lớn, vì có mã giá trên 1.000.000đ (VNZ từng ~1,36 triệu).
    """
    value = safe_float(value)
    if value is None:
        return None
    if multiply_by_1000:
        return round(value * 1000, 2)
    return value
