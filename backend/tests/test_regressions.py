"""
Kiểm thử hồi quy cho các lỗi về giá, tín hiệu, file Excel và server.

    cd backend && python -m unittest discover -s tests -v

Dùng vnstock giả lập nên không cần khóa API hay mạng.
"""
import io
import os
import sys
import threading
import time
import unittest
from datetime import date, datetime
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS_DIR))
sys.path.insert(0, TESTS_DIR)

# Khóa giả để app coi dnse và fhsc là đã được cấu hình.
for _key in ("DNSE_API_KEY", "DNSE_API_SECRET", "FHSC_API_KEY"):
    os.environ[_key] = "test"

import fake_vnstock  # noqa: E402

sys.modules["vnstock"] = fake_vnstock

import numpy as np  # noqa: E402
import openpyxl  # noqa: E402
import pandas as pd  # noqa: E402

from app import app  # noqa: E402
import extensions  # noqa: E402
import services.data_sources as data_sources  # noqa: E402
import services.market_service as market_service  # noqa: E402
import services.stock_service as stock_service  # noqa: E402
import utils.validators as validators  # noqa: E402
from services.analysis_service import analyze_signal  # noqa: E402
from services.export_service import create_excel_report  # noqa: E402
from utils.dataframe_utils import prepare_ohlcv_dataframe, summarize_ohlcv_quality  # noqa: E402
from utils.helpers import normalize_price_value, tick_size  # noqa: E402
from utils.indicators import calculate_bollinger_bands, calculate_macd, calculate_rsi  # noqa: E402
from utils.risk import calculate_risk_management  # noqa: E402
from utils.simple_cache import _CACHE, cache_get, cache_set  # noqa: E402
from utils.support_resistance import find_support_resistance  # noqa: E402

TODAY = "2026-12-30"


def history(closes, end=TODAY, volumes=1_000_000, spread=0.01):
    """Nến ngày, giá tính bằng nghìn đồng."""
    closes = np.array(closes, dtype=float)
    days = pd.bdate_range(end=end, periods=len(closes))
    return pd.DataFrame(
        {
            "time": days.tz_localize("Asia/Ho_Chi_Minh") + pd.Timedelta(hours=7),
            "open": closes,
            "high": closes * (1 + spread),
            "low": closes * (1 - spread),
            "close": closes,
            "volume": np.full(len(closes), volumes) if np.isscalar(volumes) else np.array(volumes),
        }
    )


def trade(price, day=TODAY, hour="14:45:00"):
    return pd.DataFrame({"time": pd.to_datetime([f"{day} {hour}+07:00"]), "price": [price], "volume": [100]})


def price_limit(symbol, reference, exchange="HOSE"):
    return pd.DataFrame([{"symbol": symbol, "exchange": exchange, "board": "G1", "reference_price": reference}])


def wave(sessions, base=30.0, size=0.8, period=5):
    return list(base + size * np.sin(np.arange(sessions) / period))


class Base(unittest.TestCase):
    def setUp(self):
        fake_vnstock.reset()
        self.reset_caches()
        fake_vnstock.STATE["ohlcv"]["VNINDEX"] = history(1700 + np.arange(300) * 0.5)
        self.freeze(f"{TODAY}T16:00:00")

    def reset_caches(self):
        _CACHE.clear()
        data_sources._REFERENCE_CACHE.clear()
        market_service._VNINDEX_CACHE = None
        market_service._VNINDEX_NEXT_REFRESH_AT = 0
        market_service._VNINDEX_REFRESHING = False
        market_service._VNINDEX_REFRESH_EVENT = None

    def freeze(self, iso):
        frozen = datetime.fromisoformat(iso)

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return frozen.replace(tzinfo=tz) if tz else frozen

        for module in (stock_service, market_service, validators):
            patcher = mock.patch.object(module, "datetime", Frozen)
            patcher.start()
            self.addCleanup(patcher.stop)

    def analyze(self, symbol):
        _CACHE.clear()
        with app.app_context():
            body, code = stock_service.get_stock_analysis_data(symbol)
        self.assertEqual(code, 200, body)
        return body


class PriceTests(Base):
    def test_price_unit_is_not_guessed_from_size(self):
        self.assertEqual(normalize_price_value(1358.7), 1_358_700)
        self.assertEqual(normalize_price_value(0.9), 900)

    def test_holiday_shows_last_session_change(self):
        fake_vnstock.STATE["ohlcv"]["AAA"] = history(wave(298, 22, 0.5) + [22.0, 23.0], end="2026-12-31")
        fake_vnstock.STATE["trades"]["AAA"] = trade(23.0, "2026-12-31")
        for now in ("2027-01-01T10:00:00", "2027-01-02T10:00:00"):
            self.freeze(now)
            body = self.analyze("AAA")
            self.assertEqual(body["priceChange"], 1000, now)
            self.assertEqual(body["percentChange"], 4.55, now)

    def test_upcom_uses_official_reference_price(self):
        fake_vnstock.STATE["ohlcv"]["UPC"] = history(wave(298, 12, 0.2) + [12.5, 12.4])
        fake_vnstock.STATE["trades"]["UPC"] = trade(12.4)
        for reference in (12.2, 12_200):  # nguồn trả nghìn đồng hoặc đồng đều đúng
            fake_vnstock.STATE["limits"][TODAY] = price_limit("UPC", reference, "UPCOM")
            data_sources._REFERENCE_CACHE.clear()
            body = self.analyze("UPC")
            self.assertEqual(body["referencePrice"], 12_200)
            self.assertEqual(body["previousClose"], 12_500)
            self.assertEqual(body["priceChange"], 200)
            self.assertEqual(body["status"], "up")

    def test_observed_price_is_not_rounded_to_tick(self):
        fake_vnstock.STATE["ohlcv"]["E1VFVN30"] = history(wave(298, 23, 0.3) + [23.52, 23.48])
        fake_vnstock.STATE["limits"][TODAY] = price_limit("E1VFVN30", 23.52)
        body = self.analyze("E1VFVN30")
        self.assertEqual(body["currentPrice"], 23_480)
        self.assertEqual(body["priceChange"], -40)

    def test_trade_without_history_bar_adds_today(self):
        fake_vnstock.STATE["ohlcv"]["NOB"] = history(wave(299, 20, 0.3) + [20.0], end="2026-12-29")
        fake_vnstock.STATE["trades"]["NOB"] = trade(21.0, TODAY, "10:00:00")
        self.freeze(f"{TODAY}T10:00:00")
        body = self.analyze("NOB")
        self.assertEqual(body["previousClose"], 20_000)
        self.assertEqual(body["currentPrice"], 21_000)
        self.assertEqual(body["data"][-1]["time"], TODAY)

    def test_rejected_primary_key_falls_back_to_next_source(self):
        fake_vnstock.STATE["ohlcv"]["FBK"] = history(wave(300))
        fake_vnstock.STATE["fail"] = {"dnse"}
        body = self.analyze("FBK")
        self.assertEqual(body["pricingMeta"]["historySource"], "fhsc")

    def test_index_symbol_is_rejected(self):
        with app.app_context():
            _, code = stock_service.get_stock_analysis_data("VNINDEX")
        self.assertEqual(code, 400)

    def test_merge_latest_trade_updates_volume_and_intraday_ohlc(self):
        # Trường hợp 1: phiên đã có nến lịch sử, lệnh khớp cập nhật thêm accumulated_volume.
        fake_vnstock.STATE["ohlcv"]["VOLU"] = history(wave(299, 25, 0.3) + [25.0], volumes=500_000)
        fake_vnstock.STATE["trades"]["VOLU"] = pd.DataFrame(
            {
                "time": pd.to_datetime([f"{TODAY} 10:00:00+07:00", f"{TODAY} 14:30:00+07:00"]),
                "price": [25.2, 25.5],
                "volume": [1000, 2000],
                "accumulated_volume": [700_000, 1_250_000],
            }
        )
        body = self.analyze("VOLU")
        self.assertEqual(body["volume"], 1_250_000)
        self.assertEqual(body["currentPrice"], 25_500)

        # Trường hợp 2: lịch sử chưa có nến hôm nay -> lấy open/high/low thật từ chuỗi khớp lệnh.
        fake_vnstock.STATE["ohlcv"]["NEWB"] = history(wave(299, 20, 0.3) + [20.0], end="2026-12-29")
        fake_vnstock.STATE["trades"]["NEWB"] = pd.DataFrame(
            {
                "time": pd.to_datetime(
                    [f"{TODAY} 09:30:00+07:00", f"{TODAY} 10:15:00+07:00", f"{TODAY} 11:00:00+07:00"]
                ),
                "price": [20.4, 21.2, 20.1],
                "volume": [1000, 2000, 1500],
                "accumulated_volume": [100_000, 300_000, 450_000],
            }
        )
        self.freeze(f"{TODAY}T11:05:00")
        body2 = self.analyze("NEWB")
        self.assertEqual(body2["open"], 20_400)
        self.assertEqual(body2["high"], 21_200)
        self.assertEqual(body2["low"], 20_100)
        self.assertEqual(body2["close"], 20_100)
        self.assertEqual(body2["volume"], 450_000)

    def test_utc_timestamps_convert_to_vietnam_trading_date(self):
        # 17:00 UTC ngày trước chính là 00:00+07:00 ngày giao dịch VN.
        raw_utc = pd.DataFrame(
            {
                "time": pd.to_datetime(["2026-12-28T17:00:00Z", "2026-12-29T17:00:00Z"]),
                "open": [20.0, 21.0],
                "high": [20.5, 21.5],
                "low": [19.8, 20.8],
                "close": [20.2, 21.2],
                "volume": [100_000, 200_000],
            }
        )
        prep = prepare_ohlcv_dataframe(raw_utc, multiply_price_by_1000=True)
        self.assertEqual(prep["time"].dt.strftime("%Y-%m-%d").tolist(), ["2026-12-29", "2026-12-30"])

    def test_price_limit_fails_over_and_preserves_multi_exchange_boards(self):
        fake_vnstock.STATE["limits"][TODAY] = pd.DataFrame(
            [
                {"symbol": "FPT", "exchange": "HSX", "board": "G4", "reference_price": 100.0},
                {"symbol": "FPT", "exchange": "HSX", "board": "G1", "reference_price": 120.0},
                {"symbol": "ACV", "exchange": "UPCOM", "board": "MAIN", "reference_price": 95.5},
            ]
        )
        fake_vnstock.STATE["fail"] = {"dnse"}
        with mock.patch.object(data_sources, "OHLCV_SOURCES", ("dnse", "fhsc", "ssi")):
            fpt_limit = data_sources.fetch_price_limit("FPT", date.fromisoformat(TODAY))
            acv_limit = data_sources.fetch_price_limit("ACV", date.fromisoformat(TODAY))
        self.assertEqual(fpt_limit, {"referencePrice": 120.0, "exchange": "HOSE"})
        self.assertEqual(acv_limit, {"referencePrice": 95.5, "exchange": "UPCOM"})

    def test_non_positive_close_rows_are_filtered(self):
        bad = history([20.0, 0.0, -5.0, 21.0])
        clean = prepare_ohlcv_dataframe(bad, multiply_price_by_1000=True)
        self.assertEqual(clean["close"].tolist(), [20_000.0, 21_000.0])

    def test_tick_size_covers_closed_end_funds_and_digit_warrants(self):
        self.assertEqual(tick_size(25_000, "HOSE", "FUCVREIT"), 10)
        self.assertEqual(tick_size(1_500, "HOSE", "CPC12501"), 10)
        self.assertEqual(tick_size(25_000, "HOSE", "FPT"), 50)


class SignalTests(Base):
    def crash(self, sessions):
        base = wave(290)
        closes = base + [base[-1] * 0.93**i for i in range(1, sessions + 1)]
        fake_vnstock.STATE["ohlcv"]["CRS"] = history(
            closes, volumes=[1_000_000] * len(base) + [3_000_000] * sessions
        )
        return self.analyze("CRS")

    def test_support_break_is_reported(self):
        first = self.crash(1)
        self.assertIn(first["signal"]["action"], ("SELL", "CUT_LOSS"))
        self.assertTrue(any("thủng" in w for w in first["warnings"]), first["warnings"])
        self.assertIsNone(first["suggestedOrder"]["buyPrice"])

        third = self.crash(3)
        self.assertEqual(third["signal"]["action"], "CUT_LOSS")

    def test_strong_breakout_is_detected(self):
        base = wave(250, 28.5, 1.5, 6)
        fake_vnstock.STATE["ohlcv"]["BRK"] = history(base + [31.8], volumes=[1_000_000] * 250 + [3_000_000])
        body = self.analyze("BRK")
        self.assertLess(body["levels"]["resistanceNearest"], body["currentPrice"])
        self.assertIn("Giá vượt kháng cự kèm volume mạnh, có dấu hiệu breakout", body["reasons"])
        self.assertFalse(any("gần kháng cự" in w for w in body["warnings"]))

    def test_buy_zone_never_above_market_and_rr_uses_order_price(self):
        rng = np.random.default_rng(1)
        checked = 0
        for _ in range(300):
            closes = 30_000 * np.exp(np.cumsum(rng.normal(0, 0.02, 200)))
            frame = history(closes)
            price = float(closes[-1])
            ma20 = float(pd.Series(closes).tail(20).mean())
            levels = find_support_resistance(frame.iloc[:-1], price, exchange="HOSE")
            plan = calculate_risk_management(price, {"ma20": ma20}, levels, "HOSE")
            entry = plan["entryZone"]["to"]
            if entry is None:
                continue
            checked += 1
            self.assertLessEqual(entry, price)
            self.assertLessEqual(plan["entryZone"]["from"], entry)
            if plan["riskRewardRatio"] is not None:
                real = (plan["takeProfitZone"]["from"] - entry) / (entry - plan["stopLoss"])
                self.assertAlmostEqual(plan["riskRewardRatio"], real, places=1)
        self.assertGreater(checked, 100)

    def test_signal_does_not_depend_on_time_of_day(self):
        base = wave(280, 25, 0.6, 7)
        scores = []
        for hour, traded in (("09:30:00", 150_000), ("11:30:00", 550_000)):
            self.freeze(f"{TODAY}T{hour}")
            fake_vnstock.STATE["ohlcv"]["VOL"] = history(base + [base[-1]], volumes=[1_000_000] * 280 + [traded])
            body = self.analyze("VOL")
            self.assertTrue(body["pricingMeta"]["volumeIsPartial"])
            self.assertFalse(any(w.startswith("Volume yếu") for w in body["warnings"]))
            scores.append(body["signal"]["confidence"])
        self.assertEqual(scores[0], scores[1])

    def test_bollinger_uses_population_std(self):
        series = pd.Series(np.arange(1, 41, dtype=float))
        upper, _ = calculate_bollinger_bands(series)
        self.assertAlmostEqual(upper.iloc[-1], series.tail(20).mean() + 2 * series.tail(20).std(ddof=0))

    def test_ma200_is_empty_with_short_history(self):
        fake_vnstock.STATE["ohlcv"]["NEW"] = history(wave(100))
        body = self.analyze("NEW")
        self.assertIsNone(body["technical"]["ma200"])
        self.assertIn("Dữ liệu chưa đủ 200 phiên nên chưa tính được MA200.", body["warnings"])

    def test_very_stale_vnindex_is_not_served(self):
        market_service._VNINDEX_CACHE = {"vnindexPrice": 1000.0, "vnindexTrend": "DOWN", "marketCondition": "BAD"}
        market_service._VNINDEX_CACHE_UPDATED_AT = time.monotonic() - 6 * 3600
        fake_vnstock.STATE["ohlcv"]["MKT"] = history(wave(300))
        body = self.analyze("MKT")
        self.assertGreater(body["market"]["vnindexPrice"], 1700)

    def test_wilder_rsi_uses_sma_seed_and_nan_warmup(self):
        prices = pd.Series(
            [
                20000, 21400, 21200, 21000, 20900, 20700, 20600, 20500, 20400, 20300,
                20200, 20100, 20000, 19950, 19900, 19850, 19800, 19900, 19850, 19800,
                19750, 19700, 19650, 19600, 19550,
            ],
            dtype=float,
        )
        rsi = calculate_rsi(prices, 14)
        self.assertTrue(rsi.iloc[:14].isna().all())
        self.assertAlmostEqual(rsi.iloc[14], 48.28, places=2)
        self.assertAlmostEqual(rsi.iloc[24], 40.87, places=2)

    def test_macd_requires_minimum_warmup_sessions(self):
        prices = pd.Series(np.linspace(20_000, 25_000, 35))
        macd, signal, hist = calculate_macd(prices)
        self.assertTrue(macd.iloc[:25].isna().all())
        self.assertTrue(pd.notna(macd.iloc[25]))
        self.assertTrue(signal.iloc[:33].isna().all())
        self.assertTrue(pd.notna(signal.iloc[33]))
        self.assertTrue(pd.notna(hist.iloc[33]))

    def test_entry_zone_never_below_stop_loss_or_support(self):
        # price >= ma20 nhưng ma20 nằm sâu dưới support & stopLoss.
        plan = calculate_risk_management(
            current_price=35_000,
            technical={"ma20": 31_000},
            levels={"supportNearest": 34_000, "resistanceNearest": 38_000},
            exchange="HOSE",
            symbol="FPT",
        )
        self.assertGreater(plan["entryZone"]["from"], plan["stopLoss"])
        self.assertGreaterEqual(plan["entryZone"]["from"], 34_000)
        self.assertLessEqual(plan["entryZone"]["from"], plan["entryZone"]["to"])
        self.assertLessEqual(plan["entryZone"]["to"], 35_000)

        # price < ma20 nhưng vẫn trên support -> mép dưới entry không thấp hơn support.
        plan2 = calculate_risk_management(
            current_price=20_200,
            technical={"ma20": 21_500},
            levels={"supportNearest": 20_000, "resistanceNearest": 23_000},
            exchange="HOSE",
            symbol="FPT",
        )
        self.assertGreaterEqual(plan2["entryZone"]["from"], 20_000)
        self.assertGreater(plan2["entryZone"]["from"], plan2["stopLoss"])

    def test_support_does_not_teleport_down_during_multiday_crash(self):
        base = wave(60)
        # Phiên 1 sập -7%, phiên 2 tiếp tục giảm nhẹ -0.8% (vẫn dưới sâu hỗ trợ cũ).
        closes = base + [base[-1] * 0.93, base[-1] * 0.93 * 0.992]
        fake_vnstock.STATE["ohlcv"]["DRP"] = history(closes, volumes=1_000_000)
        body = self.analyze("DRP")
        self.assertLess(body["currentPrice"], body["levels"]["supportNearest"])
        self.assertEqual(body["signal"]["action"], "CUT_LOSS")
        self.assertIsNone(body["riskManagement"]["entryZone"]["from"])
        self.assertFalse(any("gần hỗ trợ" in r for r in body["reasons"]))

    def test_avg_volume20_matches_between_technical_and_chart_data(self):
        volumes = [1_000_000] * 250 + [3_500_000]
        fake_vnstock.STATE["ohlcv"]["AVV"] = history(wave(251), volumes=volumes)
        body = self.analyze("AVV")
        self.assertEqual(body["technical"]["avgVolume20"], body["data"][-1]["avgVolume20"])
        # Kiểm tra dữ liệu biểu đồ đã được làm tròn gọn.
        last_rsi = body["data"][-1]["RSI"]
        self.assertEqual(last_rsi, round(last_rsi, 2))

    def test_macd_uses_unrounded_comparison_and_zero_volume_warns(self):
        tech = {
            "rsi14": 55.0,
            "ma20": 25_000,
            "ma50": 24_000,
            "ma200": 22_000,
            "macd": 10.0,
            "macdSignal": 10.0,
            "volume": 0,
            "avgVolume20": 0,
            "volumeIsPartial": False,
        }
        df_dummy = pd.DataFrame(
            {"MACD": [9.999, 10.004], "Signal_Line": [9.998, 10.001], "MACD_Histogram": [0.001, 0.003]}
        )
        result = analyze_signal(
            26_000,
            tech,
            {
                "supportNearest": 25_500,
                "resistanceNearest": 29_000,
                "distanceToSupportPercent": 1.92,
                "distanceToResistancePercent": 11.54,
            },
            {"stopLoss": 24_850, "riskRewardRatio": 2.5},
            {"marketCondition": "GOOD", "vnindexTrend": "UP"},
            df_dummy,
        )
        self.assertIn("MACD đang cao hơn Signal", result["reasons"])
        self.assertNotIn("MACD đang thấp hơn Signal", result["warnings"])
        self.assertTrue(any(w.startswith("Volume yếu") for w in result["warnings"]))
        self.assertNotEqual(result["signal"]["action"], "BUY")

    def test_vnindex_cold_cache_concurrency_waits_for_inflight_refresh(self):
        calls = 0
        original_fetch = market_service._fetch_vnindex_market

        def slow_fetch():
            nonlocal calls
            calls += 1
            time.sleep(0.15)
            return original_fetch()

        results = []
        with mock.patch.object(market_service, "_fetch_vnindex_market", side_effect=slow_fetch):
            threads = [threading.Thread(target=lambda: results.append(market_service.analyze_vnindex_market())) for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(calls, 1)
        self.assertEqual(len(results), 3)
        for item in results:
            self.assertEqual(item["vnindexTrend"], "UP")
            self.assertGreater(item["vnindexPrice"], 1700)


class ExportTests(Base):
    def setUp(self):
        super().setUp()
        rng = np.random.default_rng(3)
        self.up = np.round(20 * np.exp(np.cumsum(rng.normal(0.004, 0.015, 600))), 2)
        fake_vnstock.STATE["ohlcv"]["UPP"] = history(self.up)

    def export(self, symbol, start, end=TODAY):
        with app.app_context():
            stream, _, error, code = create_excel_report(symbol, start, end)
        self.assertEqual(code, 200, error)
        return openpyxl.load_workbook(io.BytesIO(stream.getvalue()))

    def test_rsi_matches_web(self):
        sheet = self.export("UPP", "2026-07-01")["Dữ liệu sạch"]
        web = self.analyze("UPP")["technical"]["rsi14"]
        self.assertAlmostEqual(sheet.cell(sheet.max_row, 18).value, web, places=1)

    def test_first_row_uses_history_before_the_range(self):
        sheet = self.export("UPP", "2026-07-01")["Dữ liệu sạch"]
        self.assertNotEqual(sheet["G2"].value, 0)  # % thay đổi
        self.assertIsNotNone(sheet["M2"].value)  # MA20
        self.assertIsNotNone(sheet["R2"].value)  # RSI14

    def test_monthly_return_uses_previous_month_close(self):
        sheet = self.export("UPP", "2026-07-01")["Phân tích"]
        frame = fake_vnstock.STATE["ohlcv"]["UPP"]
        month_end = pd.Series(frame["close"].values, index=frame["time"].dt.strftime("%Y-%m")).groupby(level=0).last()
        expected = month_end.pct_change()
        rows = [r for r in range(18, 24) if sheet.cell(r, 1).value]
        self.assertEqual(len(rows), 6)
        for row in rows:
            self.assertAlmostEqual(sheet.cell(row, 5).value, expected[sheet.cell(row, 1).value], places=6)

    def test_short_range_still_has_rsi(self):
        rsi = self.export("UPP", "2026-12-17")["Dashboard quản trị"]["J5"].value
        self.assertNotEqual(rsi, "0.0")
        self.assertNotEqual(rsi, "N/A")

    def test_new_listing_shows_na_instead_of_zero(self):
        fake_vnstock.STATE["ohlcv"]["NEW"] = history([10, 10.5, 11, 10.8, 11.2, 11.5])
        self.assertEqual(self.export("NEW", "2026-12-01")["Dashboard quản trị"]["J5"].value, "N/A")

    def test_narrative_follows_the_data(self):
        workbook = self.export("UPP", "2026-07-01")
        summary = workbook["Executive Summary"]["A10"].value
        self.assertIn(" lên ", summary)
        self.assertNotIn("xuống", summary)
        texts = [c.value for ws in workbook for row in ws.iter_rows() for c in row if isinstance(c.value, str)]
        self.assertFalse([t for t in texts if "sếp" in t or "Repaired" in t])
        self.assertIsNone(workbook["Change Log"]["A3"].value)

    def test_data_issues_reports_real_problems(self):
        bad = history([5.0] * 60)
        bad["open"] = np.nan
        fake_vnstock.STATE["ohlcv"]["BAD"] = pd.concat([bad, bad.tail(3)])
        sheet = self.export("BAD", "2026-10-01")["Data Issues"]
        self.assertEqual(sheet["C5"].value, "Đã loại 3 dòng")
        self.assertEqual(sheet["C6"].value, "Đã xử lý")

    def test_price_above_one_million_is_not_mixed_up(self):
        closes = [560, 700, 850, 940, 1050, 1150, 1250, 1358.7, 1150, 990]
        fake_vnstock.STATE["ohlcv"]["VVV"] = history(closes)
        sheet = self.export("VVV", "2026-12-01")["Dữ liệu sạch"]
        values = [sheet.cell(r, 5).value for r in range(2, sheet.max_row + 1)]
        self.assertEqual(max(values), 1_358_700)
        self.assertEqual(min(values), 560_000)

    def test_empty_early_window_does_not_pin_a_fallback_source(self):
        fake_vnstock.STATE["ohlcv"]["LATE"] = history(wave(100))
        summary = self.export("LATE", "2019-01-01")["Executive Summary"]
        self.assertIn("DNSE", summary["C2"].value)

    def test_tables_match_their_content(self):
        workbook = self.export("UPP", "2025-01-01")
        for sheet in workbook:
            for table in sheet.tables.values():
                min_col, min_row, max_col, max_row = openpyxl.utils.range_boundaries(table.ref)
                headers = [str(sheet.cell(min_row, c).value) for c in range(min_col, max_col + 1)]
                self.assertEqual([c.name for c in table.tableColumns], headers, table.name)
                self.assertIsNotNone(sheet.cell(max_row, min_col).value, table.name)

    def test_dashboard_chart_starts_at_row_2_not_row_21(self):
        workbook = self.export("UPP", "2026-12-01")
        chart1 = workbook["Dashboard quản trị"]._charts[0]
        self.assertTrue(chart1.series[0].val.numRef.f.startswith("'Dữ liệu sạch'!$E$2:"))
        self.assertTrue(chart1.series[1].val.numRef.f.startswith("'Dữ liệu sạch'!$M$2:"))

    def test_methodology_data_rows_do_not_inherit_header_style(self):
        sheet = self.export("UPP", "2026-10-01")["Phương pháp"]
        self.assertNotEqual(sheet["A1"].fill.start_color.rgb, sheet["A2"].fill.start_color.rgb)
        self.assertTrue(sheet["A1"].font.bold)
        self.assertFalse(sheet["A2"].font.bold)

    def test_top5_filters_by_sign_and_keeps_style_when_more_than_5_months(self):
        # Tuần toàn giảm -> Top 5 tăng không được liệt kê ngày âm.
        down_closes = [20.0, 19.5, 19.0, 18.5, 18.0, 17.5]
        fake_vnstock.STATE["ohlcv"]["DWN"] = history(down_closes, end="2026-12-30")
        sheet_down = self.export("DWN", "2026-12-24", "2026-12-30")["Phân tích"]
        self.assertIsNone(sheet_down["A28"].value)
        self.assertLess(sheet_down["G28"].value, 0)

        # Xuất 12 tháng (> 5 tháng): bảng Top 5 dịch xuống vẫn giữ đúng màu nền header.
        wb_long = self.export("UPP", "2026-01-01", "2026-12-30")
        sheet_long = wb_long["Phân tích"]
        top_row = next(r for r in range(18, sheet_long.max_row + 1) if sheet_long.cell(r, 1).value == "Top 5 phiên tăng mạnh nhất")
        self.assertGreater(top_row, 26)
        self.assertEqual(sheet_long.cell(top_row, 1).fill.fill_type, "solid")
        self.assertNotEqual(sheet_long.cell(top_row, 1).fill.start_color.rgb, sheet_long.cell(top_row - 1, 1).fill.start_color.rgb)
        self.assertEqual(sheet_long.cell(top_row + 1, 1).fill.fill_type, "solid")

    def test_period_return_matches_monthly_return_and_single_day_change(self):
        days = pd.bdate_range("2026-01-01", "2026-07-31")
        closes = np.full(len(days), 20.0)
        closes[days >= "2026-07-01"] = 21.0
        closes[-1] = 21.2
        fake_vnstock.STATE["ohlcv"]["ONE"] = pd.DataFrame(
            {
                "time": days.tz_localize("Asia/Ho_Chi_Minh") + pd.Timedelta(hours=7),
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": np.full(len(days), 1_000_000),
            }
        )
        sheet_m = self.export("ONE", "2026-07-01", "2026-07-31")["Phân tích"]
        self.assertAlmostEqual(sheet_m["B7"].value, sheet_m["E18"].value, places=6)
        self.assertEqual(sheet_m["B13"].number_format, "0.0")

        sheet_1d = self.export("ONE", "2026-07-01", "2026-07-01")["Phân tích"]
        self.assertAlmostEqual(sheet_1d["B7"].value, 0.05, places=6)

    def test_new_listing_volume_ratio5_is_blank_and_quality_supports_date_col(self):
        fake_vnstock.STATE["ohlcv"]["IPO"] = history([10, 10.5, 11, 10.8, 11.2, 11.5])
        sheet = self.export("IPO", "2026-12-01")["Dữ liệu sạch"]
        self.assertIsNone(sheet["T2"].value)
        self.assertIsNotNone(sheet["T6"].value)

        raw_date_col = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-12-29T17:00:00Z", "2026-12-29T17:00:00Z"]),
                "open": [np.nan, 20.0],
                "high": [21.0, 21.0],
                "low": [19.0, 19.0],
                "close": [20.0, 20.0],
                "volume": [1000, 1000],
            }
        )
        quality = summarize_ohlcv_quality(raw_date_col, date(2026, 12, 30), date(2026, 12, 30))
        self.assertEqual(quality["duplicatedDates"], 1)
        self.assertEqual(quality["filledPrices"], 1)


class ServerTests(unittest.TestCase):
    def test_health_is_not_rate_limited(self):
        client = app.test_client()
        codes = {client.get("/health").status_code for _ in range(200)}
        self.assertEqual(codes, {200})

    def test_client_ip_header_is_trusted_only_when_enabled(self):
        request = {"headers": {"CF-Connecting-IP": "1.2.3.4"}, "environ_base": {"REMOTE_ADDR": "10.0.0.1"}}
        with mock.patch.dict(os.environ, {"TRUST_CF_CONNECTING_IP": "false"}), app.test_request_context(**request):
            self.assertEqual(extensions.client_ip(), "10.0.0.1")
        with mock.patch.dict(os.environ, {"TRUST_CF_CONNECTING_IP": "true"}), app.test_request_context(**request):
            self.assertEqual(extensions.client_ip(), "1.2.3.4")

    def test_simple_cache_prunes_expired_and_bounds_size(self):
        _CACHE.clear()
        cache_set("expired", {"v": 0}, ttl_seconds=0.01, max_entries=2)
        time.sleep(0.03)
        cache_set("k1", {"v": 1}, ttl_seconds=60, max_entries=2)
        cache_set("k2", {"v": 2}, ttl_seconds=120, max_entries=2)
        self.assertNotIn("expired", _CACHE)
        cache_set("k3", {"v": 3}, ttl_seconds=180, max_entries=2)
        self.assertEqual(len(_CACHE), 2)
        self.assertIsNone(cache_get("k1"))
        self.assertEqual(cache_get("k3"), {"v": 3})


if __name__ == "__main__":
    unittest.main()
