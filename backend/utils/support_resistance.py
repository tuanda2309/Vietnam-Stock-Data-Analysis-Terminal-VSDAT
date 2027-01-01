from utils.helpers import safe_float, round_number, round_price_vn


# ==========================================================
# HỖ TRỢ / KHÁNG CỰ
# ==========================================================

# Đỉnh/đáy swing phải là cực trị so với 5 nến mỗi bên. Pivot 2 nến quá yếu: biến động
# thường ngày cũng "thủng" nên cảnh báo cắt lỗ sẽ báo liên tục.
PIVOT_WINDOW = 5


def _nearest_levels(history, lookback):
    """
    Mức hỗ trợ/kháng cự quanh giá đóng cửa CUỐI của `history`, bằng pivot low/high.
    Nếu không có pivot phù hợp thì dùng min/max 60 phiên gần nhất.
    """
    recent = history.tail(lookback).reset_index(drop=True)
    anchor = safe_float(recent["close"].iloc[-1])
    lows = recent["low"].astype(float).values
    highs = recent["high"].astype(float).values

    pivot_lows = []
    pivot_highs = []
    for i in range(PIVOT_WINDOW, len(recent) - PIVOT_WINDOW):
        if lows[i] <= lows[i - PIVOT_WINDOW : i + PIVOT_WINDOW + 1].min():
            pivot_lows.append(lows[i])
        if highs[i] >= highs[i - PIVOT_WINDOW : i + PIVOT_WINDOW + 1].max():
            pivot_highs.append(highs[i])

    supports = [x for x in pivot_lows if x <= anchor]
    resistances = [x for x in pivot_highs if x >= anchor]

    # Nếu giá đã xuyên thủng mọi pivot low trong vùng lookback, giữ nguyên pivot low
    # thấp nhất vừa bị phá vỡ thay vì tụt hỗ trợ xuống đáy phiên sập hôm qua.
    if supports:
        support = max(supports)
    elif pivot_lows:
        support = min(pivot_lows)
    else:
        support = recent["low"].tail(60).min()

    resistance = min(resistances) if resistances else recent["high"].tail(60).max()
    return safe_float(support), safe_float(resistance)


def find_support_resistance(completed, current_price, lookback=120, exchange=None, symbol=None):
    """
    `completed` chỉ gồm các phiên TRƯỚC phiên hiện tại. Mức giá được xác lập từ đó rồi
    mới so với giá hiện tại, nhờ vậy mới phát hiện được thủng hỗ trợ và breakout.
    """
    result = {
        "supportNearest": None,
        "resistanceNearest": None,
        "distanceToSupportPercent": None,
        "distanceToResistancePercent": None,
    }

    current_price = safe_float(current_price)
    if current_price is None or current_price <= 0 or completed is None or completed.empty:
        return result

    support, resistance = _nearest_levels(completed, lookback)

    if support is not None:
        support = round_price_vn(support, exchange, symbol, mode="down")
        result["supportNearest"] = support
        result["distanceToSupportPercent"] = round_number((current_price - support) / current_price * 100, 2)

    if resistance is not None:
        resistance = round_price_vn(resistance, exchange, symbol, mode="up")
        result["resistanceNearest"] = resistance
        result["distanceToResistancePercent"] = round_number((resistance - current_price) / current_price * 100, 2)

    return result
