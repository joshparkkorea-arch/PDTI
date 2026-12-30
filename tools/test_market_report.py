"""Offline acceptance tests. All writes, including build_site.py, go to a temporary copy."""
from datetime import datetime, timedelta
import html
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
from contextlib import ExitStack

import daily_news as dn
import market_report as report


real_volume_screen = report.volume_screen


class Clock(datetime):
    moment = None

    @classmethod
    def now(cls, tz=None):
        return cls.moment


class Publication(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        (root/"tools").mkdir()
        (root/"data").mkdir()
        (root/"newsletters").mkdir()
        shutil.copy(Path(__file__).with_name("build_site.py"), root/"tools")
        for key, suffix in dict(ROOT="", MANIFEST="manifest.json", TICKER="ticker.json",
                                NEWS_DIR="newsletters", KIMCHI_HISTORY="data/kimchi_history.json",
                                FX_HISTORY="data/fx_history.json").items():
            stack.enter_context(patch.object(dn, key, str(root/suffix)))
        stack.enter_context(patch.dict(os.environ, {"KIS_APP_KEY":"", "KIS_APP_SECRET":"",
                                                 "ECOS_API_KEY":"", "FORCE_REGEN":"", "PYTHONUTF8":"1"}))
        stack.enter_context(patch.object(dn, "datetime", Clock))
        stack.enter_context(patch.object(dn.urllib.request, "urlopen", side_effect=AssertionError("network")))
        self.write("manifest.json", {"publication":"INVEST STORY", "tagline":"테스트", "issues":[]})
        self.set_time(30, 8, 51)
        self.data = [{"name":n, "value":v, "change":c, "dir":"down" if "-" in c else "up"}
                     for n,v,c in [("KOSPI","5,233.54","+1.84%"), ("KOSDAQ","759.76","+2.99%"),
                                   ("나스닥","24,936.33","-0.61%"), ("S&P 500","7,393.40","-0.34%"),
                                   ("USD/KRW","1,335.9","+4.8"), ("WTI","$78.23","-0.89%")]]
        self.ticker()
        self.moves = [{"symbol":t,"name":n} for t,n in dn.US_UNIVERSE[:6]]
        quote = {"c":"$98.00", "pc":"$100.00","chg":"-2.00%","vol":"10,000주","mcap":"—"}
        krquote = {"c":"101,000원","pc":"100,000원","chg":"+1.00%","vol":"23,456주","mcap":"—"}
        history = {m:[dict(date=f"2026-12-{day}",frgn=300,orgn=-400,indv=100)
                       for day in [29,28,24,23,22]] for m in report.KR}
        crypto = dict(usdkrw=1335.9, rows=[dict(sym="BTC", krw="123", binance="1", chg="-1.2%",
                                               prem="+0.5%",prem_dir="up",dir="down")])
        for fn, result in dict(fetch_us_yields={}, fetch_oil_settle=None, fetch_us_index_week=None,
            fetch_investor_history=(history,"테스트"), fmp_index=None, yahoo_index=None, fetch_us_movers=self.moves,
            fetch_most_mentioned_us=None, fetch_trending_us=None, fmp_quotes={x["symbol"]:quote for x in self.moves},
            fetch_crypto_movers=crypto, yahoo_kr_stock_fallback=krquote, yahoo_stock_fallback=quote).items():
            stack.enter_context(patch.object(dn, fn, return_value=result))
        stack.enter_context(patch.object(dn, "_USQ", {}))
        stack.enter_context(patch.object(report, "volume_screen", return_value=[]))
        stack.enter_context(patch.object(report, "kr_daily", return_value=None))
        def get(url, **opt):
            return json.dumps([{"localTradedAt":"2026-12-30","closePrice":"5,238.44" if "KOSPI" in url else "761.80"},
                               {"localTradedAt":"2026-12-29","closePrice":"5,139.17" if "KOSPI" in url else "737.67"}])
        stack.enter_context(patch.object(dn, "_http_text", side_effect=get))

    def set_time(self,d,h,m):
        Clock.moment = datetime(2026,12,d,h,m,tzinfo=dn.KST)

    def write(self, path, data):
        (self.root/path).write_text(json.dumps(data,ensure_ascii=False), encoding="utf-8")

    def ticker(self):
        self.write("ticker.json", {"items":self.data,"asof":Clock.moment.strftime("%Y-%m-%d %H:%M KST")})

    def read(self, path):
        return (self.root/path).read_text(encoding="utf-8")

    def run_mode(self, mode):
        with patch.object(sys, "argv", ["daily_news.py",mode]):
            return dn.main()

    def note(self, mode, date="2026-12-30"):
        self.write(f"data/desk-{mode}.json", {"ready":True,"date":date,"mode":mode,
            "stories":[{"title":x,"body":"실제 발송을 하지 않는 검사입니다. 시장과 업종에 대한 확인된 배경과 조건을 함께 설명합니다.",
                       "sources":["https://example.com/a","https://example.org/b"]} for x in ["확인한 원고","두 번째 이슈"]],
            "stocks":[{"code":"NVDA" if mode=="open" else "005930","name":"시험종목",
                       "body":"실적과 거래량에 영향을 줄 수 있는 요인을 따로 분리해서 살펴봅니다.","source":"https://example.com/a"}]})

    def test_open_close_home_latest_and_duplicate(self):
        for i, mode in enumerate(["open","close"],1):
            if mode=="close":
                self.set_time(30,15,36)
                self.ticker()
            self.note(mode)
            self.assertEqual(self.run_mode(mode),0)
            entry = json.loads(self.read("data/latest.json"))["issues"][0]
            self.assertEqual(entry["no"],i)
            self.assertEqual(entry["file"],f"newsletters/2026-12-30-{mode}.html")
            article = self.read(entry["file"])
            self.assertIn("확인한 원고",article)
            self.assertIn("실적과 거래량",article)
            self.assertIn(entry["title"],html.unescape(article))
            self.assertIn(entry["file"],self.read("index.html"))
            self.assertEqual(article.count('class="outlook"'),10)
            self.assertEqual(article.count('class="trg"'),30)
            self.assertGreaterEqual(article.count('<svg '),2)
            self.assertNotIn("{{",article)
            if mode=="close":
                self.assertIn("5,238.44",article)
                self.assertNotIn("5,233.54",article)
            print("ACCEPT", mode, len(article.encode()), "bytes", article.count("<table"),"tables")
            before = self.read("manifest.json")
            self.assertEqual(self.run_mode(mode),0)
            self.assertEqual(self.read("manifest.json"),before)
            self.assertEqual(self.read(entry["file"]),article)
        self.assertEqual(len(json.loads(before)["issues"]),2)

    def test_stale_note_is_not_reused(self):
        self.note("open","2026-12-29")
        self.assertEqual(self.run_mode("open"),0)
        result = self.read("newsletters/2026-12-30-open.html")
        self.assertNotIn("확인한 원고",result)
        self.assertIn("미국 주목 5종목",result)

    def test_delayed_provider_and_missing_note(self):
        self.set_time(30,15,37)
        self.ticker()
        with patch.object(dn, "_http_text",side_effect=TimeoutError):
            self.assertEqual(self.run_mode("close"),0)
        self.assertIn("잠정치", self.read("newsletters/2026-12-30-close.html"))

    def test_alternate_close_page_after_json_outage(self):
        page = ("<table><tr><td><span>2026.12.30</span></td><td>&nbsp;5,200.00</td></tr>"
                "<tr><td>2026.12.29</td><td>5,000.00</td></tr></table>")
        self.set_time(30,15,36)
        with patch.object(dn, "_http_text", side_effect=[TimeoutError, page]):
            row, label = report.day_bars(dn, "KOSPI", Clock.moment)
        self.assertEqual(row["value"], "5,200.00")
        self.assertEqual(row["change"], "+4.00%")
        with patch.object(dn, "_http_text", side_effect=["[]", page.replace("12.30", "12.28")]):
            self.assertEqual(report.day_bars(dn, "KOSPI", Clock.moment), (None, None))

    def test_covered_stock_stays_in_report_after_rank_change(self):
        self.note("open")
        self.moves[:] = self.moves[1:]
        self.assertEqual(self.run_mode("open"), 0)
        article = self.read("newsletters/2026-12-30-open.html")
        self.assertIn("실적과 거래량", article)
        self.assertIn("미국 주목 5종목", article)

    def test_investor_cutoff_and_missing_row(self):
        rows = [dict(date=f"2026-12-{d}", frgn="1,000", orgn=-500, indv=-500) for d in (30,29,28,24)]
        rows[2]["frgn"] = None
        with patch.object(dn, "_DESK_FLOW", ({"KOSPI":rows}, "테스트"), create=True):
            section = report.flows(dn, Clock.moment, "open", {})
            self.assertNotIn("2026-12-30", section)
            self.assertIn("2026-12-29", section)
            self.assertNotIn("연속", section)
        with patch.object(dn, "_DESK_FLOW", (None, None), create=True):
            self.assertIn("집계가 확인되지 않아", report.flows(dn, Clock.moment, "open", {}))

    def test_holiday_and_early_close(self):
        self.assertEqual(self.run_mode("close"),0)
        self.set_time(31,8,51)
        self.assertEqual(self.run_mode("open"),0)
        Clock.moment = datetime(2027,1,1,15,36,tzinfo=dn.KST)
        self.assertEqual(self.run_mode("close"),0)
        self.assertFalse((self.root/"index.html").exists())

    def test_locked(self):
        page = self.root/"newsletters/2026-12-30-open.html"
        page.write_text("INVEST_STORY_LOCKED",encoding="utf-8")
        with patch.dict(os.environ, {"FORCE_REGEN":"1"}):
            self.assertEqual(self.run_mode("open"),0)
        self.assertEqual(page.read_text(),"INVEST_STORY_LOCKED")

    def test_block_stale_close(self):
        self.set_time(30,15,29)
        self.ticker()
        self.set_time(30,15,36)
        self.assertEqual(self.run_mode("close"),2)
        self.assertFalse((self.root/"index.html").exists())

    def test_block_carried_data(self):
        self.data[2]["carried"] = True
        self.ticker()
        self.assertEqual(self.run_mode("open"),2)
        self.assertFalse((self.root/"index.html").exists())

    def test_invalid_desk(self):
        self.write("data/desk-open.json",{"date":"2026-12-30","mode":"open","ready":True,"stories":42})
        self.assertEqual(report.desk_note(self.root,Clock.moment,"open"),{})
        self.assertEqual(report.source("javascript:alert(1)"),"")
        self.assertEqual(report.text("<script>"),"")
        self.assertEqual(report.text("{{STOCK}}"),"")

    def test_filtered_turnover(self):
        def rows(url, **opt):
            return json.dumps({"stocks":[{"itemCode":str(100000+k), "stockName":f"종목{k}", "closePrice":"8,500",
                                          "accumulatedTradingVolume":str(k*50)} for k in range(1,10)]})
        with patch.object(dn,"_http_text",side_effect=rows):
            self.assertEqual(real_volume_screen(dn)[0], ("100009","종목9"))

    def test_holiday_with_sources(self):
        self.write("data/desk-open.json",{"date":"2026-12-30","mode":"open","ready":True,
             "closed":True,"sources":["https://example.com/holiday","https://example.org/calendar"]})
        self.assertEqual(self.run_mode("open"),0)
        self.assertFalse((self.root/"index.html").exists())

    def test_holiday_requires_distinct_sources(self):
        self.write("data/desk-open.json",{"date":"2026-12-30","mode":"open","ready":True,
             "closed":True,"sources":["https://example.com/holiday","https://www.example.com/calendar"]})
        self.assertEqual(report.desk_note(self.root,Clock.moment,"open"), {})

    def test_report_cannot_publish_unverified_numbers(self):
        self.assertEqual(self.run_mode("open"),0)
        result = self.read("newsletters/2026-12-30-open.html")
        with self.assertRaises(ValueError):
            report.verify(dn, "open", Clock.moment, dn.load_ticker()[0],"",result.replace("24,936.33","25,000.00"))
        with self.assertRaises(ValueError):
            report.verify(dn, "open", Clock.moment, dn.load_ticker()[0],"",result.replace("</main>",""))

    def test_malformed_sources_and_wrong_slot(self):
        self.note("open")
        data = json.loads(self.read("data/desk-open.json"))
        for row in data["stories"]:
            row["sources"] = ["https://example.com/a","https://example.com/b"]
        self.write("data/desk-open.json",data)
        self.assertFalse(report.desk_note(self.root,Clock.moment,"open"))
        self.note("close")
        self.write("data/desk-open.json",json.loads(self.read("data/desk-close.json")))
        self.assertFalse(report.desk_note(self.root,Clock.moment,"open"))


if __name__ == "__main__":
    unittest.main()
