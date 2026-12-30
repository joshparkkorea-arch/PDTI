"""INVEST STORY market desk. No metered LLM client or outbound subscriber calls.

Input is a dated, reviewed desk note (optional) plus independent market data.
All external prose is plain text. A missing note never promotes yesterday's news.
"""
from datetime import datetime
from html import escape as esc, unescape
from html.parser import HTMLParser
from pathlib import Path
import json
import math
import re
from urllib.parse import urlsplit
from statistics import median

KR = ("KOSPI", "KOSDAQ")
US = ("S&P 500", "나스닥")
NAMES = {"KOSPI": "코스피", "KOSDAQ": "코스닥", "USD/KRW": "원·달러 환율(원)",
         "WTI": "WTI 선물(장중, 달러/배럴)", "국제 금": "국제 금(달러/온스)", "KRX 금": "KRX 금(원/g)"}
WATCH = [("005930", "삼성전자"), ("000660", "SK하이닉스"), ("005380", "현대차"),
         ("035420", "NAVER"), ("373220", "LG에너지솔루션"), ("105560", "KB금융"),
         ("006400", "삼성SDI"), ("000270", "기아")]
BAD = re.compile(r"[\x00-\x1f<>]|\{\{|\}\}|@@|\bTBD\b|open\.kakao|sk-ant-|[a-z]+://", re.I)


def text(value, limit=600):
    if not isinstance(value, str) or len(value) > limit or BAD.search(value):
        return ""
    return value.strip()


def source(url):
    try:
        u = urlsplit(url)
        if (u.scheme != "https" or not u.hostname or "." not in u.hostname or u.username
                or u.password or not re.fullmatch(r"[A-Za-z0-9.-]+", u.netloc)
                or re.search(r'[\s<>"\\]|open\.kakao|(?:token|api_key|password|secret)=', url, re.I)):
            return ""
        return f'<a href="{esc(url)}" rel="noopener noreferrer">{esc(u.hostname.removeprefix("www."))}</a>'
    except (ValueError, TypeError, AttributeError):
        return ""


def desk_note(root, now, mode):
    path = Path(root, "data", f"desk-{mode}.json")
    if not path.is_file():
        return {}
    try:
        if path.stat().st_size > 60000:
            return {}
        note = json.loads(path.read_text(encoding="utf-8-sig"))
        if (note.get("date") != now.date().isoformat() or note.get("mode") != mode
                or note.get("ready") is not True):
            return {}
        if note.get("closed") is True:
            hosts = {urlsplit(x).hostname.removeprefix("www.") for x in note.get("sources", []) if source(x)}
            return {"closed": True} if len(hosts) >= 2 else {}
        topics = []
        for item in note.get("stories", [])[:5]:
            title = text(item.get("title"), 85)
            body = text(item.get("body"), 650)
            links = list(dict.fromkeys(x for x in item.get("sources", []) if source(x)))[:3]
            if title and len(body) >= 40 and len({urlsplit(x).hostname.removeprefix("www.") for x in links}) >= 2:
                topics.append((title, body, links))
        if len(topics) < 2:
            return {}
        stocks = {}
        for row in note.get("stocks", [])[:10]:
            code = text(row.get("code"), 12)
            if not re.fullmatch(r"[A-Z][A-Z.-]{0,7}" if mode == "open" else r"[0-9]{6}", code):
                continue
            name, body, url = text(row.get("name"), 40), text(row.get("body")), row.get("source")
            if name and len(body) >= 25 and source(url):
                stocks[code] = (name, body, url)
        return dict(stories=topics, stocks=stocks, watch=text(note.get("watch")),
                    crypto=text(note.get("crypto")), flows=text(note.get("flows")))
    except (AttributeError, ValueError, OSError, TypeError, KeyError):
        print("::warning::편집 자료 형식 오류. 입력값을 제외하고 시장 자료로 작성합니다.")
        return {}


def number(s):
    try:
        v = float(str(s).strip().replace("−", "-").replace(",", "").strip("$%원주 "))
        if math.isfinite(v):
            return v
    except (TypeError, ValueError):
        pass
    return None


def color(v):
    return "up" if v > 0 else "down" if v < 0 else "flat"


def fmt(v):
    return f"{v:+.2f}%" if v else "0.00%"


def pct(s):
    return number(s) if "%" in str(s) else None


def pair(val, prev):
    if not val or not prev or val < 0 or prev < 0:
        return None
    diff = (val / prev - 1) * 100
    if not math.isfinite(diff) or abs(diff) > 35:
        return None
    return {"value": f"{val:,.2f}", "change": fmt(diff), "dir": color(diff)}


def day_bars(dn, name, now):
    """Only same-date Korean daily bars, excluding a lagging quote from a previous session."""
    date = now.strftime("%Y-%m-%d")
    try:
        url = f"https://m.stock.naver.com/api/index/{name}/price?pageSize=5&page=1"
        rows = json.loads(dn._http_text(url, timeout=6))
        if rows[0]["localTradedAt"] == date and rows[1]["localTradedAt"] < date:
            result = pair(number(rows[0]["closePrice"]), number(rows[1]["closePrice"]))
            if result:
                return result, "네이버증권 일별 시세"
    except (OSError, TypeError, KeyError, ValueError, IndexError, AttributeError):
        pass
    try:
        url = f"https://finance.naver.com/sise/sise_index_day.naver?code={name}&page=1"
        page = dn._http_text(url, timeout=6, enc="euc-kr")
        bars = []
        for tr in re.findall(r"<tr\b.*?</tr>", page, re.S | re.I):
            cells = [unescape(re.sub(r"<[^>]+>", "", s)).strip() for s in
                     re.findall(r"<td\b[^>]*>(.*?)</td>", tr, re.S | re.I)]
            if len(cells) >= 2 and re.fullmatch(r"\d{4}\.\d{2}\.\d{2}", cells[0]):
                bars.append((cells[0].replace(".", "-"), number(cells[1])))
        if len(bars) >= 2 and bars[0][0] == date and bars[1][0] < date:
            result = pair(bars[0][1], bars[1][1])
            if result:
                return result, "네이버증권 일별 시세"
    except (OSError, TypeError, ValueError):
        pass
    return None, None


def indices(dn, now, mode, items, asof):
    try:
        when = datetime.strptime(asof[:16], "%Y-%m-%d %H:%M").replace(tzinfo=dn.KST)
    except (ValueError, TypeError):
        raise ValueError("시세 수집 시각 확인 불가")
    if when.date() != now.date() or not -2 <= (now - when).total_seconds()/60 <= 45:
        raise ValueError("거래일 또는 시세 수집 시각 불일치")
    if mode == "close" and (when.hour, when.minute) < (15, 30):
        raise ValueError("장중 지수로 마감호 발행 불가")
    sources = []
    for name in (KR if mode == "close" else US):
        if mode == "close":
            fresh, label = day_bars(dn, name, now)
            if fresh:
                if fresh["value"] != items.get(name, {}).get("value"):
                    print(f"[desk] {name} 당일 일별 시세 적용 {fresh['value']}")
                items[name] = fresh
                sources.append(label)
        item = items.get(name, {})
        val, delta = number(item.get("value")), pct(item.get("change"))
        if not val or val <= 0 or delta is None or abs(delta) > 35 or item.get("carried"):
            raise ValueError(f"{name} 당일 지수 누락")
        item.update(value=f"{val:,.2f}", change=fmt(delta), dir=color(delta))
    if mode == "close":
        return "국내 지수는 " + ("네이버증권 당일 일별 시세(잠정)" if len(sources) == 2 else
            "장 마감 직후 수집한 잠정치") + " 기준입니다. 거래소 확정 집계와 차이가 있을 수 있습니다."
    return "미국 지수는 최근 정규장 기준입니다. 국내 지수는 개장 전 비교용으로만 표시합니다."


def volume_screen(dn):
    """Value-ranked candidates. When that feed is down, compare a public large-cap sample."""
    feeds = [
        "https://m.stock.naver.com/front-api/stock/domestic/stockList?sortType=priceTop&category={}&page=1&pageSize=20",
        "https://m.stock.naver.com/api/stocks/marketValue/{}?page=1&pageSize=60",
    ]
    for feed in feeds:
        results = {}
        for market in KR:
            try:
                data = json.loads(dn._http_text(feed.format(market), timeout=6))
                rows = data.get("result", data) if isinstance(data,dict) else data
                if isinstance(rows,dict):
                    rows = rows.get("stocks") or rows.get("stockList") or rows.get("list") or []
                for row in rows:
                    code = str(row.get("itemCode") or row.get("stockCode") or row.get("code") or "")
                    name = text(row.get("stockName") or row.get("name"), 45)
                    if not name or not re.fullmatch(r"\d{6}", code):
                        continue
                    if re.match(r"^(KODEX|TIGER|SOL |PLUS |ACE |RISE |HANARO|KIWOOM|KoAct|ETN)", name):
                        continue
                    # Consistent proxy across both markets, never represented as exchange rank or exact turnover.
                    price = number(row.get("closePrice") or row.get("currentPrice") or row.get("tradePrice"))
                    qty = number(row.get("accumulatedTradingVolume") or row.get("tradingVolume") or row.get("volume"))
                    if price and qty and price > 0 and qty > 0:
                        results[code] = (price * qty, name)
            except (AttributeError, ValueError, TypeError, OSError, IndexError):
                continue
        if len(results) >= 5:
            return [(c, results[c][1]) for c in sorted(results, key=lambda c: results[c][0], reverse=True)[:8]]
    return []


def kr_daily(dn, code, now):
    try:
        path = f"https://m.stock.naver.com/api/stock/{code}/price?pageSize=4&page=1"
        seq = json.loads(dn._http_text(path, timeout=5))
        if seq[0]["localTradedAt"] != now.date().isoformat() or seq[1]["localTradedAt"] >= seq[0]["localTradedAt"]:
            return None
        cur, prev = number(seq[0]["closePrice"]), number(seq[1]["closePrice"])
        row = pair(cur, prev)
        if not row:
            return None
        vol = number(seq[0].get("accumulatedTradingVolume"))
        return dict(c=f"{cur:,.0f}원", pc=f"{prev:,.0f}원", chg=row["change"], dir=row["dir"],
                    vol=f"{vol:,.0f}주" if vol else "—", mcap="—", dated=True)
    except (OSError, TypeError, ValueError, KeyError, IndexError):
        return None


def stock_rows(dn, mode, now, desk, movers, vol, token, key, secret):
    notes = desk.get("stocks", {})
    is_us = mode == "open"
    if is_us:
        names = [(str(x["symbol"]).upper(), x.get("name") or x["symbol"]) for x in (movers or [])]
        fallback = dn.US_UNIVERSE
    else:
        names = [(x.get("code"), x["name"]) for x in (vol or []) if x.get("code")]
        fallback = WATCH
    if not is_us and len(names) < 5 and len(notes) < 5:
        names += volume_screen(dn)
    # Keep researched names even if the volume ranking changed after the desk deadline.
    names = ([(k, n) for k, n in names if k in notes] +
             [(k, v[0]) for k, v in notes.items()] + names)
    order = {}
    for code, name in names + list(fallback):
        order.setdefault(code, name)
    out = []
    for code, name in list(order.items())[:12]:
        if len(out) == 5:
            break
        if not re.fullmatch(r"[A-Z][A-Z.-]{0,7}" if is_us else r"[0-9]{6}", code):
            continue
        try:
            if is_us:
                q = dn._USQ.get(code) or dn.yahoo_stock_fallback(code)
                if not q or not number(q.get("c")):
                    api = dn.os.environ.get("TWELVEDATA_API_KEY", "").strip()
                    q = dn.twelvedata_quote(code, api) if api else None
                name = dn.US_KR_NAMES.get(code, name)
            else:
                q = kr_daily(dn, code, now)
                if not q:
                    q = dn.kis_stock(code, token, key, secret) or dn.yahoo_kr_stock_fallback(code)
            if not q:
                continue
            price, base = number(q.get("c")), number(q.get("pc"))
            if not price or price <= 0:
                continue
            rate = pct(q.get("chg"))
            if base and base > 0:
                actual = 100 * (price / base - 1)
                if rate is None or abs(actual - rate) > .06:
                    rate = actual
            if rate is None or not math.isfinite(rate):
                continue
            q = {k: str(q.get(k) or "—") for k in ("pc", "c", "vol", "mcap")} | dict(chg=fmt(rate), dir=color(rate))
            out.append((code, name, q, rate))
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            continue
    return out

def para(value, css=""):
    return (f'<p class="{css}">' if css else "<p>") + esc(value) + "</p>" if value else ""


def section(name, body):
    return '<section class="sec"><h2>' + esc(name) + '</h2>' + body + '</section>\n'


def outlook(current, up, base, down):
    parts = ['<div class="outlook"><div class="ol-h">다음 거래에서 볼 조건</div>',
             para("현재  " + current, "ol-now"), "<ul>"]
    for i, (label, (result, trigger)) in enumerate(zip(("상방", "기본", "하방"), (up, base, down)), 1):
        parts.append(f'<li class="s{i}"><b>{label}</b> {esc(result)}<span class="trg">{esc(trigger)}</span></li>')
    return "".join(parts) + "</ul></div>"


def index_table(items, mode):
    rows = []
    core = US + ("다우존스",) + KR if mode == "open" else KR + US + ("다우존스",)
    for name in core + ("미국 10년물 금리", "미국 30년물 금리", "USD/KRW", "달러인덱스", "WTI", "KRX 금", "국제 금"):
        row = items.get(name) or {}
        if row.get("carried") or not number(row.get("value")):
            continue
        label = NAMES.get(name, name)
        if mode == "open" and name in KR:
            label += " (개장 전)"
        change = str(row.get("change") or "—")
        if name == "USD/KRW" and number(change) is not None:
            change += "원"
        cls = row.get("dir") if row.get("dir") in ("up", "down") else ""
        rows.append(f'<tr><td>{esc(label)}</td><td>{esc(str(row["value"]))}</td><td class="{cls}">{esc(change)}</td></tr>')
    return '<table class="grid"><thead><tr><th>시장</th><th>지수·가격</th><th>변동</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table>"


def comparison(a, b, x, y):
    if abs(x-y) < .005:
        return f"{a}와 {b}의 등락률은 같았습니다."
    lead, lag = (a, b) if x > y else (b, a)
    return f"{lead}의 등락률이 {lag}보다 {abs(x-y):.2f}%포인트 높았습니다."


def pulse(items, mode):
    a, b = US if mode == "open" else KR
    x, y = (pct(items[k]["change"]) for k in (a, b))
    a1, b1 = NAMES.get(a, a), NAMES.get(b, b)
    title = f"{a1} {fmt(x)} · {b1} {fmt(y)}"
    lead = (f"{a1} {items[a]['value']}({fmt(x)}), {b1} {items[b]['value']}({fmt(y)}). "
            + comparison(a1, b1, x, y))
    if x > 0 and y > 0:
        view = "두 지수가 함께 올랐습니다. 상승 종목 수와 거래대금도 같이 늘었는지 살펴야 상승세의 폭을 판단할 수 있습니다."
    elif x < 0 and y < 0:
        view = "두 지수가 함께 밀렸습니다. 낙폭이 더 작았던 시장도 하락한 만큼 반등의 첫 단서는 매도가 줄어드는 업종에서 찾을 수 있습니다."
    elif x*y < 0:
        view = "두 지수가 반대 방향으로 움직였습니다. 시가총액 비중이 큰 종목 몇 개가 지수를 움직였는지, 같은 업종 전반이 움직였는지 구분할 필요가 있습니다."
    else:
        view = "한쪽 이상이 보합권에 머물렀습니다. 지수 변화가 작아도 종목 사이의 수익률 차이는 클 수 있습니다."
    return title, lead, view, a1, b1, x, y


def breadth(current, a, b):
    return outlook(current,
        ("두 시장에 매수세가 함께 들어오는지 확인합니다.", f"{a}와 {b} 모두 기준 종가를 넘고 상승 종목 수가 늘어날 때"),
        ("종목별 실적과 거래대금의 영향이 커집니다.", "두 지수의 방향이 엇갈리거나 한쪽만 거래대금이 늘어날 때"),
        ("시장 전반에 매도가 번질 가능성이 커집니다.", "두 지수가 함께 하락하고 하락 종목 수가 상승 종목 수를 웃돌 때"))


def drivers(dn, items, mode, desk, rows, benchmark):
    stories = desk.get("stories") or []
    body = []
    for title, commentary, urls in stories:
        body.append("<h3>" + esc(title) + "</h3>" + para(commentary) +
                    '<p class="small">관련 자료  ' + " · ".join(source(x) for x in urls) + "</p>")
    if rows:
        high, low = max(rows, key=lambda r: r[3]), min(rows, key=lambda r: r[3])
        if len(rows) > 1:
            body.append("<h3>주목 종목 안에서 갈린 수익률</h3>" +
                        para(f"등락률이 가장 높은 {high[1]}({fmt(high[3])})와 가장 낮은 {low[1]}({fmt(low[3])})의 격차는 "
                             f"{high[3]-low[3]:.2f}%포인트였습니다. {len(rows)}종목의 중앙값은 {fmt(median(r[3] for r in rows))}이며, "
                             f"비교 지수보다 등락률이 높은 종목은 {sum(r[3]>benchmark for r in rows)}개입니다."))
    sox = dn._IDX_WEEK.get("필라델피아 반도체지수")
    if sox:
        body.append("<h3>반도체의 하루와 한 주</h3>" +
                    para(f"미국 현지 {sox[0]} 필라델피아 반도체지수는 하루 {fmt(sox[1])}, 직전 주 마지막 종가 대비 {fmt(sox[2])}를 기록했습니다. "
                         + ("하루와 주간 누적 방향이 반대입니다. 하루 움직임만으로 주간 추세가 바뀌었다고 보기 어렵습니다." if sox[1]*sox[2]<0
                            else "국내 메모리 업체까지 같은 방향으로 움직이는지는 원·달러 환율과 외국인 순매매를 함께 봐야 합니다.")))
    fx = dn.fx_context(items=items) if items.get("USD/KRW") else None
    if fx:
        body.append("<h3>최근 환율 범위에서 본 원화</h3>" + para(fx["line"] + "."))
    r10, r30 = [number((items.get(f"미국 {n}년물 금리") or {}).get("value")) for n in (10, 30)]
    if r10 and r30:
        body.append(para(f"미국 국채 30년물과 10년물의 금리 차는 {(r30-r10)*100:+.0f}bp입니다. 장기 금리가 빠르게 오르면 먼 미래의 이익 비중이 큰 기업의 현재가치에 부담이 됩니다."))
    if dn._ECOS_FACTS:
        stats = dn._ECOS_FACTS[0].split("]: ")[-1].split(" | ")
        body.append("<h3>한국은행 경제통계</h3><ul>" + "".join(
            "<li>" + esc(x.replace("기준금리: ", "기준금리 ").replace("통계청 작성·", "")) + "</li>" for x in stats[:6]) + "</ul>")
    body.append(outlook(stories[0][0] if stories else "금리와 환율이 주식시장에 미치는 영향을 함께 살펴봅니다.",
        ("성장주에 대한 할인율 부담이 누그러질 수 있습니다.", "미국 10년물 금리가 내리고 나스닥이 S&P 500을 앞설 때"),
        ("개별 기업의 실적과 수주 소식이 주가를 가를 수 있습니다.", "국채금리와 달러가 엇갈리고 업종별 강도가 다를 때"),
        ("달러 조달 부담과 기업의 자금 비용이 함께 커질 수 있습니다.", "미 국채금리와 달러인덱스가 동시에 오를 때")))
    return section("주요 뉴스와 시장 반응" if stories else "주식·채권·외환 시장의 움직임", "".join(body))


def company(dn, code, name, q, rate, index, ref, desk, mode):
    extra = desk.get("stocks", {}).get(code)
    diff = rate - ref
    initial = f"{name} {q['c']}({fmt(rate)})"
    main = f"{index} 대비 {abs(diff):.2f}%포인트 " + ("강했습니다." if diff>0 else "약했습니다.")
    if abs(diff) < .005:
        main = f"{index}와 등락률이 같았습니다."
    parts = [f"<h3>{esc(name)} · {esc(code)}</h3>", dn.std_stock_table(name, code, q).replace("금일 종가", "마감 직후 시세" if mode=="close" else "정규장 종가")]
    if extra:
        parts.append(para(extra[1]) + '<p class="small">관련 자료  ' + source(extra[2]) + "</p>")
    volume = number(q.get("vol"))
    price, prev = number(q["c"]), number(q["pc"])
    if price and prev:
        unit = "달러" if mode=="open" else "원"
        delta = f"{abs(price-prev):,.2f}" if mode=="open" else f"{abs(price-prev):,.0f}"
        move = "올랐습니다." if price>prev else "내렸습니다." if price<prev else "변동이 없었습니다."
        main += f" 직전 기준가보다 {delta}{unit} {move}" if price != prev else " 직전 기준가와 같습니다."
    if rate > 0 and diff < 0:
        main += " 시장 상승을 따라갔는지 보려면 반등 국면에서 거래량이 실리는지 확인해야 합니다."
    if rate < 0 and diff > 0:
        main += " 매수세가 돌아섰는지는 반등 때 거래량으로 확인할 수 있습니다."
    parts.append(para(main))
    line = f"거래량이 {volume:,.0f}주를 넘을 때" if volume else "거래량도 늘어날 때"
    parts.append(outlook(initial + f" · {index} 대비 {diff:+.2f}%포인트",
        ("최근 고점 부근 매물을 소화하는지 봅니다.", f"{q['c']} 위로 올라 {index}보다 강하고 {line}"),
        ("시장의 공통 요인이 반영되는 구간입니다.", f"{q['c']} 부근에서 {index}와의 등락률 차이가 좁혀질 때"),
        ("시장보다 매도 압력이 커질 수 있습니다.", f"{q['c']} 아래에서 {index} 대비 약세를 보이며 {line}")))
    return "".join(parts)


def flows(dn, now, mode, desk):
    blocks, summary, rows = [], [], []
    history, src = getattr(dn, "_DESK_FLOW", ({}, None))
    for market in KR:
        last = []
        for r in (history or {}).get(market) or []:
            stamp = r.get("date", "")
            if not stamp or stamp > now.date().isoformat() or (mode == "open" and stamp == now.date().isoformat()):
                continue
            values = {k: number(r.get(k)) for k in ("indv", "orgn", "frgn")}
            if any(v is None for v in values.values()):
                break
            last.append(dict(date=stamp, **values))
        if not last:
            continue
        day = last[0]
        label = NAMES[market]
        stamp = day["date"] + (" 잠정" if day["date"] == now.date().isoformat() else " 집계")
        vals = [dn._eok(day[k]) for k in ("frgn", "orgn", "indv")]
        rows.append(f"<tr><td>{label}<br>{esc(stamp)}</td>" + "".join("<td>"+esc(x)+"</td>" for x in vals)+"</tr>")
        summary.append(f"{label} 외국인 {vals[0]} ({stamp})")
        for k, actor in (("frgn", "외국인"), ("orgn", "기관")):
            run = dn._streak(last, k)[0]
            if run["days"] >= 2:
                side = "순매수" if run["sign"] > 0 else "순매도"
                at_least = "최소 " if len(last) == run["days"] else ""
                blocks.append(para(f"{label} 시장에서 {actor}은 {run['from']}부터 {run['to']}까지 {at_least}{run['days']}거래일 연속 {side}했습니다. 이 기간 순매매 합계는 {dn._eok(run['sum'])}입니다."))
    if rows:
        blocks.insert(0, '<table class="grid"><thead><tr><th>시장·기준일</th><th>외국인</th><th>기관</th><th>개인</th></tr></thead><tbody>' + "".join(rows) + '</tbody></table>' +
                      para(f"순매수 금액 기준 · {src}. 마감 직후 수치는 정정될 수 있습니다.", "small"))
    else:
        blocks.append(para("투자자별 집계가 확인되지 않아 금액과 연속 순매매 일수를 제외했습니다."))
    blocks += [para(desk.get("flows")), outlook(" · ".join(summary) or "투자자별 매매 동향은 후속 집계에서 확인합니다.",
        ("매수가 여러 업종으로 확대될 여지가 있습니다.", "외국인과 기관이 동반 순매수하고 지수도 오를 때"),
        ("매도 물량을 다른 주체가 소화하는 과정일 수 있습니다.", "외국인과 기관의 순매매 방향이 엇갈릴 때"),
        ("대형주의 부담이 지수로 이어질 수 있습니다.", "두 주체가 동반 순매도하고 대형주 거래가 늘어날 때"))]
    return section("외국인·기관과 개인의 순매매", "".join(blocks))

def coin_market(dn, crypto, desk):
    data = (crypto or {}).get("rows") or []
    rates = [(r.get("sym"), pct(r.get("prem"))) for r in data if pct(r.get("prem")) is not None]
    if rates:
        hi, lo = max(rates, key=lambda t:t[1]), min(rates, key=lambda t:t[1])
        current = (f"{len(rates)}개 자산에서 국내외 가격 차이의 중앙값은 {median(r[1] for r in rates):+.1f}%입니다. "
                   f"가장 높은 {hi[0]}와 가장 낮은 {lo[0]}의 차이는 {hi[1]-lo[1]:.1f}%포인트입니다.") if len(rates)>1 else f"{hi[0]} 국내외 가격 차이는 {hi[1]:+.1f}%입니다."
    else:
        current = "동일한 기준으로 비교할 국내외 호가가 부족해 프리미엄 판단을 보류합니다."
    table = dn.inject_crypto_table("{{CRYPTO_TABLE}}", crypto) if data and rates else ""
    return section("암호화폐와 국내외 가격 차이", para(desk.get("crypto")) + table + para(current) +
                   para("원화 가격이 뛰어도 달러 가격이나 환율도 같은 폭으로 오르면 국내 프리미엄은 커지지 않습니다. 시세 차이에 거래·출금 비용은 반영되지 않습니다.") +
                   outlook(f"비교 가능한 자산 {len(rates)}개",
                       ("국내 매수 수요가 강해졌을 수 있습니다.", "환율이 안정된 가운데 원화 가격 상승률이 해외 상승률을 웃돌 때"),
                       ("환율과 해외 시세의 영향을 먼저 봅니다.", "원화 환산 해외 가격과 국내 가격이 비슷하게 움직일 때"),
                       ("국내 수요가 해외보다 약해질 수 있습니다.", "여러 코인의 국내 프리미엄이 동시에 축소될 때")))


def compose(dn, mode, now, items, asof, vol, rank_up, rank_dn, movers, crypto, token, key, secret):
    note = desk_note(dn.ROOT, now, mode)
    status = indices(dn, now, mode, items, asof)
    stocks = stock_rows(dn, mode, now, note, movers, vol, token, key, secret)
    title, lead, view, a, b, x, y = pulse(items, mode)
    actual = "개장 전" if mode=="open" else "장 마감 후"
    if note.get("stories"):
        title += " | " + note["stories"][0][0]
    print(f"[desk] {mode} 편집 기사 {len(note.get('stories', []))}개, 종목 {len(stocks)}개")
    body = [para(lead, "lead-para")]
    body.append(section("주요 지수와 시장 가격", para(view) + index_table(items, mode) +
        para(f"{asof[:16]} 한국시간 수집. {status} WTI 표의 가격은 수집 시점 기준입니다.", "small") +
        breadth(f"{a} {fmt(x)} · {b} {fmt(y)}", a, b)))
    body.append(drivers(dn, items, mode, note, stocks, x))
    if stocks:
        area = "미국" if mode=="open" else "국내"
        rows = [para(f"{area} 주요 거래 종목과 뉴스에 등장한 기업 가운데 시세를 확인한 종목입니다. 비교 지수는 {a}입니다. "
                     + ("미국 정규장 기준입니다." if mode=="open" else "장 마감 직후 집계이며 일부 시세는 지연될 수 있습니다."), "small")]
        bars = [(r[0] if mode=="open" else r[1][:11], r[3], color(r[3])) for r in stocks]
        if len(bars) > 1:
            rows.append(dn._chart_fig(dn.svg_bar_h("주목 종목 등락률", "직전 거래일 대비", bars, decimals=2), "종목별 등락률 · 단위 %"))
        rows += [company(dn, *row, a, x, note, mode) for row in stocks]
        body.append(section(f"{area} 주목 {len(stocks)}종목 심층 분석", "".join(rows)))
    else:
        print("::warning::개별 종목 시세 미확보. 사후 확인 필요")
    body.append(flows(dn, now, mode, note))
    watch = note.get("watch")
    if mode == "open":
        focus = ("나스닥이 S&P 500보다 강했습니다. 국내에서도 대형 기술주가 코스피보다 강한지 살펴볼 만합니다." if y > x else
                 "국내 기술주가 미국 시장과 비슷한 방향으로 출발하는지, 오전 외국인 순매매가 이를 뒷받침하는지 확인할 때입니다.")
    else:
        focus = (f"코스닥과 코스피의 등락률 차이는 {y-x:+.2f}%포인트였습니다. "
                 "다음 거래일에는 이 격차가 업종 전반에서 이어지는지, 거래대금이 일부 종목에만 몰리는지 함께 살펴볼 만합니다.")
    body.append(section("한국 증시에서 확인할 변수" if mode=="open" else "다음 거래일의 관전 포인트",
        para(watch) + para(focus) + outlook("원화와 외국인 매매 방향이 함께 움직이는지 확인합니다.",
            ("외국인 매수가 지수 상승을 뒷받침할 수 있습니다.", "원·달러 환율이 하락하고 외국인이 현물을 순매수할 때"),
            ("업종별 수급 차이를 확인할 구간입니다.", "원화 강세에도 외국인이 지수 대형주를 선별 매수할 때"),
            ("수입 원가와 외국인 환차손 부담이 커질 수 있습니다.", "원·달러 환율이 오르고 외국인이 순매도할 때"))))
    body.append(coin_market(dn, crypto, note))
    links = ["https://finance.naver.com/sise/", "https://finance.yahoo.com/", "https://ecos.bok.or.kr/",
             "https://data.krx.co.kr/", "https://upbit.com/", "https://www.binance.com/"]
    body.append('<p class="small">시세 및 통계 확인  ' + " · ".join(source(s) for s in links) + "</p>")
    out = dn.inject_charts("".join(body), mode, items, crypto=crypto)
    if len(stocks) < 5:
        print("::warning::종목 시세 일부 누락. 검수 단계에서 확인하세요.")
    return {"title": title, "subtitle": f"{actual} 시장 브리핑 · {asof[11:16]} KST 시세",
            "summary": dn.complete_summary(lead + " " + view), "body_html": out}


class Tags(HTMLParser):
    void = set("br hr img meta link input wbr source col area base embed param track".split())
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        if tag not in self.void:
            self.tags.append(tag)

    def handle_endtag(self, tag):
        if tag not in self.void and (not self.tags or self.tags.pop() != tag):
            raise ValueError("태그 불일치 " + tag)


def verify(dn, mode, now, items, asof, page):
    if page.count('<section class="sec"') < 5 or page.count('class="trg"') < 15:
        raise ValueError("분석 또는 조건 누락")
    if re.search(r"\{\{|\bTBD\b|@@|open\.kakao\.com", page, re.I):
        raise ValueError("미완성 문구 또는 금지된 링크")
    parser = Tags()
    parser.feed(page)
    parser.close()
    if parser.tags:
        raise ValueError("닫는 태그 누락")
    checks = [dn.verify_event_weekdays(page, now), dn.verify_outlook_blocks(page)]
    if mode == "close":
        checks.append(dn.verify_index_figures(page, items, asof))
    for ok, issues in checks:
        if not ok:
            raise ValueError(" / ".join(issues[:3]))
    for name in KR if mode == "close" else US:
        r = items[name]
        if esc(r["value"]) not in page or esc(r["change"]) not in page:
            raise ValueError("지수 표기 누락 " + name)
    if not dn.verify_fx_narrative(page, items)[0]:
        print("::warning::환율 문구 점검 필요")
