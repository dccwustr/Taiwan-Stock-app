"""tw_official：官方表解析、估值比較、流動性、連動。Fixtures 是 2026-12-07 實際抓到的 API 列。"""
import sys, unittest
from datetime import date
from pathlib import Path
import numpy as np, pandas as pd
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tw_official as o

TODAY = date(2026, 12, 7)
TWSE, TPEX = o.TWSE, o.TPEX
ROWS = {
    f"{TWSE}/exchangeReport/BWIBBU_ALL": [
        {"Date": "1151204", "Code": "2330", "Name": "台積電", "PEratio": "23.00", "DividendYield": "0.97", "PBratio": "8.38"},
        {"Date": "1151204", "Code": "2303", "Name": "聯電", "PEratio": "", "DividendYield": "-", "PBratio": "1,234.5"},
        {"Date": "1151204", "Code": "2454", "Name": "聯發科", "PEratio": "20.0", "DividendYield": "3", "PBratio": "5"},
        {"Date": "1151204", "Code": "3711", "Name": "日月光", "PEratio": "18.0", "DividendYield": "3", "PBratio": "2"},
        {"Date": "1151204", "Code": "2408", "Name": "南亞科", "PEratio": "40.0", "DividendYield": "0", "PBratio": "2"},
    ],
    f"{TPEX}/tpex_mainboard_peratio_analysis": [
        {"Date": "1151204", "SecuritiesCompanyCode": "6488", "CompanyName": "環球晶", "PriceEarningRatio": "32.55",
         "DividendPerShare": "6", "YieldRatio": "1.33", "PriceBookRatio": "2.09"},
    ],
    f"{TWSE}/announcement/punish": [
        {"Number": "1", "Date": "1151203", "Code": "2313", "Name": "華通", "ReasonsOfDisposition": "連續三次",
         "DispositionPeriod": "115/12/04～115/12/10", "DispositionMeasures": "第一次處置",
         "Detail": "ａ以人工管制之撮合終端機執行撮合作業（約每二分鐘撮合一次）。"},
        {"Number": "2", "Date": "1151120", "Code": "1111", "Name": "已結束", "ReasonsOfDisposition": "x",
         "DispositionPeriod": "115/11/21～115/11/27", "DispositionMeasures": "第一次處置", "Detail": ""},
    ],
    f"{TPEX}/tpex_disposal_information": [
        {"Date": "1151203", "SecuritiesCompanyCode": "15952", "CompanyName": "川寶二", "DispositionPeriod": "1151204~1151210",
         "DispositionReasons": "連續3個營業日", "DisposalCondition": "(1)以人工管制之撮合終端機執行撮合作業(約每2分鐘撮合一次)"},
    ],
    # 空清單時證交所回一筆 Code='' 的佔位列
    f"{TWSE}/announcement/notice": [
        {"Number": "0", "Code": "", "Name": "", "NumberOfAnnouncement": "0", "TradingInfoForAttention": "", "Date": "",
         "ClosingPrice": "0", "PE": "0"},
    ],
    f"{TPEX}/tpex_trading_warning_information": [
        {"Date": "1151204", "SecuritiesCompanyCode": "3081", "CompanyName": "聯亞",
         "TradingInformation": "當日本益比為106.51", "ClosePrice": "1670.00", "PriceEarningRatio": "106.51"},
    ],
    f"{TWSE}/exchangeReport/TWT48U_ALL": [
        {"Date": "1151210", "Code": "2330", "Name": "台積電", "Exdividend": "息", "CashDividend": "7.000001"},
    ],
    f"{TPEX}/tpex_exright_prepost": [
        {"ExRrightsExDividendDate": "1151126", "SecuritiesCompanyCode": "6523", "CompanyName": "達爾膚",
         "ExRrightsExDividend": "除息", "CashDividend": "4.00000000"},   # 已過去 → 不收
        {"ExRrightsExDividendDate": "1151229", "SecuritiesCompanyCode": "6488", "CompanyName": "環球晶",
         "ExRrightsExDividend": "除息", "CashDividend": "6.00000000"},
    ],
}


def fake_get(url):
    if url not in ROWS:
        raise OSError("blocked")
    return ROWS[url]


class Parse(unittest.TestCase):
    def test_dates(self):
        self.assertEqual(o.roc_to_date("1151204"), date(2026, 12, 4))
        self.assertEqual(o.roc_to_date("115/12/04"), date(2026, 12, 4))
        self.assertEqual(o.roc_to_date("20261204"), date(2026, 12, 4))
        self.assertIsNone(o.roc_to_date(""))
        self.assertEqual(o.parse_period("115/12/04～115/12/10"), (date(2026, 12, 4), date(2026, 12, 10)))
        self.assertEqual(o.parse_period("1151204~1151210"), (date(2026, 12, 4), date(2026, 12, 10)))

    def test_numbers_and_interval(self):
        self.assertIsNone(o._num("-"))
        self.assertIsNone(o._num(""))
        self.assertEqual(o._num("1,234.5"), 1234.5)
        self.assertEqual(o.match_interval("約每二分鐘撮合一次"), 2)
        self.assertEqual(o.match_interval("約每20分鐘撮合一次"), 20)
        self.assertEqual(o.match_interval("約每二十分鐘撮合一次"), 20)
        self.assertIsNone(o.match_interval("無"))

    def test_fetch(self):
        f = o.fetch_official(today=TODAY, getter=fake_get)
        s = f["stocks"]
        self.assertEqual(s["2330"]["val"]["pe"], 23.0)
        self.assertIsNone(s["2303"]["val"]["pe"])               # 空本益比
        self.assertEqual(s["6488"]["val"]["mkt"], "上櫃")
        self.assertEqual(s["2313"]["disposal"]["interval_min"], 2)
        self.assertNotIn("1111", s)                             # 處置已結束
        self.assertIn("disposal", s["15952"])                   # CB 也會進表，App 只查自己的股票
        self.assertNotIn("", s)                                 # 佔位列不能變成一檔股票
        self.assertEqual(f["sources"]["twse_attention"], 0)
        self.assertIn("attention", s["3081"])
        self.assertEqual(s["2330"]["exdiv"]["date"], "2026-12-10")
        self.assertNotIn("6523", s)                             # 已除息
        self.assertEqual(f["market_pe_median"], 23.0)

    def test_source_failure_is_isolated(self):
        def partial(url):
            if "tpex" in url:
                raise OSError("blocked")
            return ROWS[url]
        f = o.fetch_official(today=TODAY, getter=partial)
        bad, fatal = o.problems(f)
        self.assertFalse(fatal)
        self.assertIn("tpex_valuation", bad)
        self.assertIn("2330", f["stocks"])
        _, fatal = o.problems(o.fetch_official(today=TODAY, getter=lambda u: (_ for _ in ()).throw(OSError())))
        self.assertTrue(fatal)


class Views(unittest.TestCase):
    def setUp(self):
        self.f = o.fetch_official(today=TODAY, getter=fake_get)

    def test_flags_for(self):
        fl = o.flags_for("2313.TW", self.f, today=TODAY)
        self.assertTrue(fl["disposal"]["active"])
        self.assertEqual(o.flags_for("2330.TW", self.f, today=TODAY)["exdiv"]["days_to"], 3)
        self.assertEqual(o.flags_for("2313.TW", self.f, today=date(2026, 12, 11)), {})   # 處置結束後消失
        badges = o.flag_badges(o.flags_for("2330.TW", self.f, today=TODAY))
        self.assertIn("現金 7 元", badges[0][1])
        self.assertEqual(o.flag_badges(o.flags_for("6488.TWO", self.f, today=TODAY)), [])   # 22 天後，不顯示

    def test_valuation_vs_peers(self):
        uni = {"2330.TW": {"sector": "半導體"}, "2454.TW": {"sector": "半導體"}, "3711.TW": {"sector": "半導體"},
               "2408.TW": {"sector": "半導體"}, "2303.TW": {"sector": "半導體"}}
        v = o.valuation_view("2330.TW", "半導體", self.f, uni)
        self.assertEqual(v["sector_med"], 20.0)                 # 20, 18, 40；2303 空值不算
        self.assertEqual(v["label"], "與同類股相近")
        self.assertEqual(o.valuation_view("2408.TW", "半導體", self.f, uni)["label"], "高於同類股")
        self.assertEqual(o.valuation_view("2303.TW", "半導體", self.f, uni)["tone"], "warn")
        self.assertEqual(o.valuation_view("9999.TW", "半導體", self.f, uni), {})

    def test_official_industry_groups_peers(self):
        f = {"stocks": {c: {"val": {"pe": pe}, "ind": "半導體"} for c, pe in
                        (("2330", 23.0), ("2454", 20.0), ("3711", 18.0), ("2408", 40.0), ("15952", 1.0))},
             "market_pe_median": 15.8}
        v = o.valuation_view("2330.TW", "晶圓代工", f, {})   # App 分類沒有同業，官方產業別有
        self.assertEqual(v["group"], "半導體")
        self.assertEqual(v["sector_med"], 20.0)              # 5 碼 CB 不算同業
        self.assertIn("半導體中位數", o.valuation_text(v))


def frame(closes, vols):
    return pd.DataFrame({"Close": closes, "Volume": vols}, index=pd.bdate_range("2026-10-01", periods=len(closes)))


class Liquidity(unittest.TestCase):
    def test_grade_and_impact(self):
        df = frame([100.0 + (i % 3) for i in range(25)], [2_000_000] * 25)  # ~NT$2 億/日
        L = o.liquidity_view(df, position_cost=150_000)
        self.assertEqual(L["grade"], "中")
        self.assertAlmostEqual(L["participation_pct"], 150_000 / L["adtv"] * 100)
        self.assertGreater(L["impact_bps"], 0)
        thin = o.liquidity_view(frame([20.0 + (i % 2) for i in range(25)], [50_000] * 25), 150_000)
        self.assertEqual(thin["grade"], "很低")
        self.assertTrue(thin["warn"])
        self.assertEqual(o.liquidity_view(frame([1.0] * 5, [1] * 5)), {})


class Comove(unittest.TestCase):
    def test_corr_and_beta(self):
        rng = np.random.default_rng(1)
        m = rng.normal(0, 0.01, 80)
        mk = lambda r: frame(100 * np.cumprod(1 + r), [1_000_000] * 80)
        px = {"A.TW": mk(m * 1.5), "B.TW": mk(m * 1.5 + rng.normal(0, 0.001, 80)), "C.TW": mk(rng.normal(0, 0.01, 80))}
        hits = o.comove_with("A.TW", {"B.TW": "乙", "C.TW": "丙"}, px)
        self.assertEqual([h[0] for h in hits], ["乙"])
        self.assertAlmostEqual(o.beta_vs(px["A.TW"], mk(m)["Close"]), 1.5, delta=0.05)


if __name__ == "__main__":
    unittest.main()
