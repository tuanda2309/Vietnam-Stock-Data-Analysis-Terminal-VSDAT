from utils.helpers import safe_float, round_number, round_price_vn, tick_size


# ==========================================================
# QUẢN TRỊ RỦI RO
# ==========================================================

def _empty_plan(stop_loss=None):
    return {
        "entryZone": {"from": None, "to": None},
        "stopLoss": stop_loss,
        "takeProfitZone": {"from": None, "to": None},
        "riskRewardRatio": None,
    }


def calculate_risk_management(current_price, technical, levels, exchange=None, symbol=None):
    """Sinh vùng mua, stop loss, take profit và Risk/Reward tham khảo."""
    price = safe_float(current_price)
    ma20 = safe_float(technical.get("ma20"))
    support = safe_float(levels.get("supportNearest"))
    resistance = safe_float(levels.get("resistanceNearest"))

    if price is None or price <= 0:
        return _empty_plan()

    def tick(value, mode="nearest"):
        return round_price_vn(value, exchange, symbol, mode=mode)

    if support is None:
        support = price * 0.97
    if ma20 is None:
        ma20 = price
    if resistance is None or resistance <= price:
        resistance = price * 1.08

    stop_loss = tick(support * 0.975, "down")

    # Đang thủng hỗ trợ: không gợi ý mua mới.
    if price < support:
        return _empty_plan(stop_loss)

    if price >= ma20:
        entry_from = max(support, min(support, ma20))
        entry_to = max(support, ma20) * 1.02
    else:
        entry_from = support
        entry_to = ma20

    # Lệnh LO mua không cao hơn giá thị trường, không thấp hơn hỗ trợ và luôn nằm trên stop loss.
    entry_to = min(entry_to, price)
    entry_to = tick(entry_to, "down")

    min_valid_entry = max(
        tick(support, "down"),
        stop_loss + tick_size(stop_loss, exchange, symbol),
    )
    if entry_to <= stop_loss:
        return _empty_plan(stop_loss)

    entry_from = tick(max(entry_from, min_valid_entry), "up")
    entry_from = min(entry_from, entry_to)
    if entry_from <= stop_loss:
        entry_from = entry_to

    raw_tp_from = resistance if resistance > entry_to else entry_to * 1.08
    take_profit_from = tick(raw_tp_from, "up")
    if take_profit_from <= entry_to:
        take_profit_from = tick(entry_to * 1.08, "up")
    take_profit_to = tick(max(take_profit_from * 1.02, entry_to * 1.12), "up")

    # R:R tính tại đúng giá đặt lệnh gợi ý (mép trên vùng mua), không phải giữa vùng.
    risk = entry_to - stop_loss
    reward = take_profit_from - entry_to
    rr = reward / risk if risk > 0 and reward > 0 else None

    return {
        "entryZone": {"from": entry_from, "to": entry_to},
        "stopLoss": stop_loss,
        "takeProfitZone": {"from": take_profit_from, "to": take_profit_to},
        "riskRewardRatio": round_number(rr, 2),
    }
