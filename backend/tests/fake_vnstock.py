"""
vnstock giả lập cho kiểm thử, theo tài liệu vnstock 6: nến và khớp lệnh tính bằng
NGHÌN ĐỒNG, mốc nến ngày 07:00+07:00. Không gọi mạng.
"""
import pandas as pd

STATE = {}


def reset():
    STATE.clear()
    STATE.update({"ohlcv": {}, "trades": {}, "limits": {}, "fail": set()})


reset()


class _Sources:
    def use(self, *args, **kwargs):
        return None


sources = _Sources()


class _Asset:
    def __init__(self, symbol, source=None):
        self.symbol, self.source = symbol, source

    def ohlcv(self, start=None, end=None, interval="1D", source=None):
        used = source or self.source or "dnse"
        if used in STATE["fail"]:
            raise PermissionError(f"auth failed: {used}")
        empty = pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume"])
        frame = STATE["ohlcv"].get(self.symbol, empty).copy()
        if len(frame):
            days = frame["time"].dt.strftime("%Y-%m-%d")
            frame = frame[(days >= start) & (days <= end)].reset_index(drop=True)
        frame.attrs["source"] = used
        return frame

    def trades(self, limit=None):
        used = self.source or "dnse"
        if used in STATE["fail"]:
            raise PermissionError(f"auth failed: {used}")
        frame = STATE["trades"].get(self.symbol, pd.DataFrame()).copy()
        return frame.tail(limit) if limit else frame


class Market:
    def __init__(self, source=None):
        self.source = source

    def equity(self, symbol):
        return _Asset(symbol, self.source)

    def index(self, symbol):
        return _Asset(symbol, self.source)


class _ReferenceEquity:
    def __init__(self, source=None):
        self.source = source

    def price_limits(self, date=None, exchange=None, board="G1"):
        used = self.source or "dnse"
        if used in STATE["fail"]:
            raise PermissionError(f"auth failed: {used}")
        return STATE["limits"].get(date, pd.DataFrame())


class Reference:
    def __init__(self, source=None):
        self.equity = _ReferenceEquity(source)
