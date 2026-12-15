# -*- coding: utf-8 -*-
"""daily_news.py — INVEST STORY 데일리 자동 발행기 (개장 브리핑 / 마감 시황).

실행:
  python tools/daily_news.py close          # 마감 시황(장 종료 직후)
  python tools/daily_news.py open           # 개장 브리핑(장 시작 직후)
  python tools/daily_news.py close --force   # 휴장일 판정 무시하고 강제 생성
  python tools/daily_news.py close --selftest# 파일 안 쓰고 데이터 소스만 점검(권장: 첫 도입 시)

동작 개요
  1) 거래일 판정: KIS 휴장일조회 API(1순위) → 실패 시 주말+하드코딩 백업.
     거래일이 아니면 아무것도 만들지 않고 종료(코드 0).
  2) 지수: ticker.json(앞 단계 update_ticker.py가 갱신)에서 7종을 읽음.
  3) (마감) 등락주 TOP·외국인/기관 수급: KIS로 best-effort 수신. 실패한 섹션은
     기사에서 자동 생략(절대 크래시 안 함). 어떤 게 됐는지 로그로 남김.
  4) 기사 HTML 생성 → newsletters/ 에 저장.
  5) manifest.json 에 '데일리'로 등록(같은 날짜·모드면 갱신).
  6) build_site.py 재실행 → index.html 재생성.
  커밋/푸시는 워크플로(daily-news.yml)가 담당.
"""
import json, os, sys, time, html, subprocess, urllib.request, urllib.error
import re
import http.client  # 사고#44
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NEWS_DIR = os.path.join(ROOT, "newsletters")
MANIFEST = os.path.join(ROOT, "manifest.json")
KIMCHI_HISTORY = os.path.join(ROOT, "data", "kimchi_history.json")
FX_HISTORY = os.path.join(ROOT, "data", "fx_history.json")
TICKER   = os.path.join(ROOT, "ticker.json")
KST = timezone(timedelta(hours=9))
KIS_BASE = "https://openapi.koreainvestment.com:9443"
UA = "INVEST-STORY-daily/1.0"

WEEKDAY_KR = ["월", "화", "수", "목", "금", "토", "일"]

# KIS가 닿지 않을 때만 쓰는 백업 휴장일(2026, KRX 추정). KIS API가 1순위이므로 보조용.
# 확실치 않은 날은 KIS가 최종 판정하니, 의심되면 KIS 결과를 신뢰.
HOLIDAYS_FALLBACK = {
    "2026-01-01",  # 신정
    "2026-02-16", "2026-02-17", "2026-02-18",  # 설날 연휴
    "2026-03-02",  # 삼일절 대체(3/1 일)
    "2026-05-01",  # 근로자의 날(증시 휴장)
    "2026-05-05",  # 어린이날
    "2026-05-25",  # 부처님오신날 대체(5/24 일)
    "2026-06-03",  # 지방선거(추정)
    "2026-08-17",  # 광복절 대체(8/15 토)
    "2026-09-24", "2026-09-25", "2026-09-28",  # 추석 연휴(+대체)
    "2026-10-05",  # 개천절 대체(10/3 토)
    "2026-10-09",  # 한글날
    "2026-12-25",  # 성탄절
    "2026-12-31",  # 연말 휴장
}


def esc(s):
    return html.escape(str(s if s is not None else ""), quote=True)


# ----------------------------- KIS -----------------------------
def kis_token(app_key, app_secret):
    """접근토큰: 공용 캐시(.cache/kis_token.json)에서 재사용, 없으면 1회 발급(+캐시).
    update_ticker는 발급하지 않으므로, 실제 발급은 매일 9:05 개장 실행 때 여기서만 일어난다
    → 한투 '1일 1회 발급 원칙' 준수. 발급 시 1분당 1회 제한은 kis_auth가 65초 재시도로 회피."""
    import kis_auth
    return kis_auth.get_token(app_key, app_secret, allow_issue=True)


def kis_get(path, tr_id, params, token, app_key, app_secret):
    qs = "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in params.items())
    req = urllib.request.Request(KIS_BASE + path + ("?" + qs if qs else ""), headers={
        "Content-Type": "application/json", "User-Agent": UA,
        "authorization": "Bearer " + token,
        "appkey": app_key, "appsecret": app_secret,
        "tr_id": tr_id, "custtype": "P",
    })
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


import urllib.parse  # (kis_get에서 사용)


def is_open_day_kis(date_kst, token, app_key, app_secret):
    """KIS 국내휴장일조회로 개장일 여부 판정. (개장이면 True, 휴장이면 False, 불명이면 None)"""
    try:
        ymd = date_kst.strftime("%Y%m%d")
        data = kis_get("/uapi/domestic-stock/v1/quotations/chk-holiday", "CTCA0903R",
                       {"BASS_DT": ymd, "CTX_AREA_NK": "", "CTX_AREA_FK": ""},
                       token, app_key, app_secret)
        if data.get("rt_cd") != "0":
            return None
        for o in data.get("output", []):
            if o.get("bass_dt") == ymd:
                return (o.get("opnd_yn") == "Y")   # 개장일여부
        return None
    except Exception as e:
        sys.stderr.write(f"[holiday] KIS 휴장일조회 실패: {e}\n")
        return None


def trading_day(date_kst, token, app_key, app_secret):
    """(거래일여부, 판정근거)"""
    if date_kst.weekday() >= 5:
        return False, "주말"
    if token:
        kis = is_open_day_kis(date_kst, token, app_key, app_secret)
        if kis is True:
            return True, "KIS 개장일"
        if kis is False:
            return False, "KIS 휴장일"
    # KIS 불명/토큰없음 → 백업
    if date_kst.strftime("%Y-%m-%d") in HOLIDAYS_FALLBACK:
        return False, "백업 휴장일표"
    return True, "백업(주말·휴장표 제외)"


def fetch_topcap_codes(token, app_key, app_secret, n=100):
    """시가총액 상위 n위 종목코드 집합 — 등락률 상하위 필터용. 실패 시 None."""
    try:
        params = {
            "fid_cond_mrkt_div_code": "J", "fid_cond_scr_div_code": "20174",
            "fid_input_iscd": "0000", "fid_div_cls_code": "0",
            "fid_trgt_cls_code": "0", "fid_trgt_exls_cls_code": "0",
            "fid_input_price_1": "", "fid_input_price_2": "", "fid_vol_cnt": "",
        }
        data = kis_get("/uapi/domestic-stock/v1/ranking/market-cap", "FHPST01740000",
                       params, token, app_key, app_secret)
        if data.get("rt_cd") != "0":
            return None
        codes = set()
        for o in data.get("output", [])[:n]:
            c = o.get("mksc_shrn_iscd") or o.get("stck_shrn_iscd") or ""
            if c:
                codes.add(c)
        return codes or None
    except Exception as e:
        sys.stderr.write(f"[topcap] 시총상위 실패: {e}\n")
        return None


def fetch_fluctuation(token, app_key, app_secret, sort_code, n=5, allow=None):
    """등락률 순위. sort_code: '0'=상승률 상위, '1'=하락률 상위. 실패 시 None.
    allow가 주어지면(시총 상위 코드집합) 그 안의 종목만 채택."""
    try:
        params = {
            "fid_cond_mrkt_div_code": "J", "fid_cond_scr_div_code": "20170",
            "fid_input_iscd": "0000", "fid_rank_sort_cls_code": sort_code,
            "fid_input_cnt_1": "0", "fid_prc_cls_code": "0",
            "fid_input_price_1": "", "fid_input_price_2": "",
            "fid_vol_cnt": "", "fid_trgt_cls_code": "0",
            "fid_trgt_exls_cls_code": "0", "fid_div_cls_code": "0",
            "fid_rsfl_rate1": "", "fid_rsfl_rate2": "",
        }
        data = kis_get("/uapi/domestic-stock/v1/ranking/fluctuation", "FHPST01700000",
                       params, token, app_key, app_secret)
        if data.get("rt_cd") != "0":
            return None
        out = []
        for o in data.get("output", []):
            code = o.get("stck_shrn_iscd") or o.get("mksc_shrn_iscd") or ""
            if allow is not None and code not in allow:
                continue
            out.append({
                "name": o.get("hts_kor_isnm", "—"),
                "code": code,
                "price": o.get("stck_prpr", "—"),
                "ctrt": o.get("prdy_ctrt", "—"),   # 등락률(%)
                "sign": o.get("prdy_vrss_sign", "3"),
            })
            if len(out) >= n:
                break
        return out or None
    except Exception as e:
        sys.stderr.write(f"[rank] 등락률({sort_code}) 실패: {e}\n")
        return None


def fetch_investors(token, app_key, app_secret):
    """시장(코스피/코스닥) 외국인·기관 순매수 — best-effort.
    KIS 계정/엔드포인트에 따라 응답이 다를 수 있어, 실패 시 None 반환하고 섹션 생략."""
    try:
        # 업종별 투자자 순매수: 시장구분 U, 코스피=0001 / 코스닥=1001
        out = {}
        for nm, iscd in (("코스피", "0001"), ("코스닥", "1001")):
            data = kis_get("/uapi/domestic-stock/v1/quotations/inquire-investor",
                           "FHPTJ04030000",
                           {"fid_cond_mrkt_div_code": "U", "fid_input_iscd": iscd},
                           token, app_key, app_secret)
            if data.get("rt_cd") != "0":
                continue
            rows = data.get("output", [])
            row = rows[0] if isinstance(rows, list) and rows else (rows if isinstance(rows, dict) else None)
            if not row:
                continue
            out[nm] = {
                "frgn": row.get("frgn_ntby_qty") or row.get("frgn_ntby_tr_pbmn") or "—",
                "orgn": row.get("orgn_ntby_qty") or row.get("orgn_ntby_tr_pbmn") or "—",
                "indv": row.get("prsn_ntby_qty") or row.get("prsn_ntby_tr_pbmn") or "—",
            }
        return out or None
    except Exception as e:
        sys.stderr.write(f"[flow] 수급 실패: {e}\n")
        return None


# ===================== 사고#42: 확정 수급 이력 · 유가 정산가 · 금액 단위 =====================
_FLOW_FACTS = []      # 프롬프트에 넣을 '확정 수급' 줄(코드 계산)
_FLOW_STATE = {}      # 결정적 교정용: {"KOSPI": {"frgn": (sign, days), ...}}
_ECOS_FACTS = []      # 한국은행 ECOS 공식 통계 줄(코드 계산) — 2026-11-26 도입
_OIL_SETTLE = {}      # {"WTI": (정산가, 등락%), "브렌트": (...)}
_IDX_WEEK = {}        # 사고#43: {"필라델피아 반도체지수": ("11/13(금)", 일간%, 주간%), ...}

def _http_text(url, headers=None, timeout=20, enc="utf-8"):
    h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"}
    h.update(headers or {})
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        return r.read().decode(enc, "ignore")

def _flows_daum(market):
    """다음금융(한국거래소 집계) 일별 투자자 순매수 금액 → [{date, frgn, orgn, indv}] (억원, 최신순)."""
    j = json.loads(_http_text(
        f"https://finance.daum.net/api/market_index/days?page=1&perPage=20&market={market}&pagination=true",
        {"Referer": "https://finance.daum.net/", "Accept": "application/json"}))
    rows = []
    for x in j.get("data") or []:
        rows.append({"date": str(x.get("date", ""))[:10],
                     "frgn": float(x.get("foreignStraightPurchasePrice") or 0) / 1e8,
                     "orgn": float(x.get("institutionStraightPurchasePrice") or 0) / 1e8,
                     "indv": float(x.get("individualStraightPurchasePrice") or 0) / 1e8})
    return rows

def _flows_naver(sosok):
    """네이버 '투자자별 매매동향(일별)' 표(억원) → [{date, frgn, orgn, indv}] 최신순. sosok 01=코스피, 02=코스닥."""
    rows = []
    today = datetime.now(KST).strftime("%Y%m%d")
    for page in (1, 2):
        html_ = _http_text(f"https://finance.naver.com/sise/investorDealTrendDay.naver?bizdate={today}&sosok={sosok}&page={page}",
                           {"Referer": "https://finance.naver.com/"}, enc="euc-kr")
        for m in re.finditer(r'<td class="date2">\s*(\d\d)\.(\d\d)\.(\d\d)\s*</td>(.*?)</tr>', html_, re.S):
            nums = [n.replace(",", "") for n in re.findall(r">\s*([+\-]?[\d,]+)\s*<", m.group(4))]
            if len(nums) < 3:
                continue
            rows.append({"date": f"20{m.group(1)}-{m.group(2)}-{m.group(3)}",
                         "indv": float(nums[0]), "frgn": float(nums[1]), "orgn": float(nums[2])})
    return rows

def fetch_investor_history():
    """확정 수급 이력. 다음금융 → 네이버 순으로 시도. 반환 ({"KOSPI": rows, "KOSDAQ": rows}, 출처) 또는 ({}, None)."""
    for src, fn, args in (("다음금융(한국거래소 집계)", _flows_daum, ("KOSPI", "KOSDAQ")),
                          ("네이버금융(한국거래소 집계)", _flows_naver, ("01", "02"))):
        try:
            k, q = fn(args[0]), fn(args[1])
            if k and len(k) >= 5:
                return {"KOSPI": k, "KOSDAQ": q or []}, src
        except Exception as e:
            sys.stderr.write(f"[flow-hist] {src} 실패: {e}\n")
    return {}, None

def _streak(rows, key):
    """최신일부터 같은 부호가 이어진 일수·누적·기간, 그리고 직전 반대 부호 구간."""
    if not rows:
        return None
    sg = lambda v: 1 if v > 0 else (-1 if v < 0 else 0)
    s0 = sg(rows[0][key]); n = 0; tot = 0.0
    while n < len(rows) and sg(rows[n][key]) == s0 and s0 != 0:
        tot += rows[n][key]; n += 1
    cur = {"sign": s0, "days": n, "sum": tot, "from": rows[n - 1]["date"] if n else rows[0]["date"], "to": rows[0]["date"]}
    m = n; s1 = sg(rows[m][key]) if m < len(rows) else 0; k = 0; tot2 = 0.0
    while m + k < len(rows) and sg(rows[m + k][key]) == s1 and s1 != 0:
        tot2 += rows[m + k][key]; k += 1
    prev = {"sign": s1, "days": k, "sum": tot2,
            "from": rows[m + k - 1]["date"] if k else None, "to": rows[m]["date"] if k else None}
    return cur, prev

def _eok(v):
    a = abs(v); sgn = "+" if v > 0 else ("−" if v < 0 else "")
    if a >= 10000:
        jo, rest = int(a // 10000), int(round(a % 10000))
        return f"{sgn}{jo}조" + (f" {rest:,}억" if rest else "") + "원"
    return f"{sgn}{a:,.0f}억원"

def _mdw(d):
    """'2026-11-13' → '11/13(금)' (요일은 달력 계산값 · 사고#43)."""
    try:
        dt = datetime.strptime(str(d)[:10], "%Y-%m-%d")
        return f"{dt.month}/{dt.day}({WEEKDAY_KR[dt.weekday()]})"
    except Exception:
        return str(d)[5:10].replace("-", "/")

def build_flow_facts(now, mode):
    """프롬프트용 '확정 수급' 줄을 만들고 결정적 교정용 상태를 저장."""
    _FLOW_FACTS.clear(); _FLOW_STATE.clear()
    hist, src = fetch_investor_history()
    if not hist:
        print("::warning title=확정 수급 미확보::다음금융·네이버 모두 실패 — 수급 금액·연속 일수는 AI가 쓰지 않도록 규칙 적용(사고#42)")
        _FLOW_FACTS.append("확정 수급: 미확보 — 투자자별 순매수 금액과 '연속 순매수/순매도 일수'를 쓰지 마세요. 장중 집계를 쓸 경우 반드시 '오후 ○시 ○분 기준 잠정'이라고 밝히세요.")
        return
    today = now.strftime("%Y-%m-%d")
    for mk, label in (("KOSPI", "유가증권시장(코스피)"), ("KOSDAQ", "코스닥")):
        rows = hist.get(mk) or []
        if not rows:
            continue
        r0 = rows[0]
        stale = (mode == "close" and r0["date"] != today)
        prelim = (mode == "close" and r0["date"] == today)
        head = (f"{label} {_mdw(r0['date'])}{'(마감 직후 잠정치)' if prelim else ''} 외국인 {_eok(r0['frgn'])} · 기관 {_eok(r0['orgn'])} · 개인 {_eok(r0['indv'])}")
        recent = ", ".join(f"{_mdw(r['date'])} {_eok(r['frgn'])}/{_eok(r['orgn'])}/{_eok(r['indv'])}" for r in rows[:7])
        parts = [head, f"최근 일별(외국인/기관/개인): {recent}"]
        st = {}
        for key, nm in (("frgn", "외국인"), ("orgn", "기관")):
            res = _streak(rows, key)
            if not res:
                continue
            cur, prev = res
            if cur["sign"] == 0:
                continue
            side = "순매수" if cur["sign"] > 0 else "순매도"
            txt = (f"{label} {nm} {cur['days']}거래일 연속 {side}({_mdw(cur['from'])}~{_mdw(cur['to'])}, 누적 {_eok(cur['sum'])})")
            if prev["days"]:
                pside = "순매수" if prev["sign"] > 0 else "순매도"
                txt += f" · 그 직전 {prev['days']}거래일 연속 {pside}(누적 {_eok(prev['sum'])})"
            parts.append(txt)
            st[key] = (cur["sign"], cur["days"], cur["from"], cur["to"])
        _FLOW_STATE[mk] = st
        if mk == "KOSPI":
            _FLOW_STATE["_asof"] = r0["date"]
        _FLOW_FACTS.append(f"확정 수급[{label}, 출처 {src}{', 오늘 확정치 미반영(전 거래일까지)' if stale else ''}]: " + " | ".join(parts))
    _FLOW_FACTS.append("(수급 표기 규칙 · 사고#43 — 날짜 뒤 요일은 코드가 달력으로 계산한 값이니 표·본문에 그대로 옮기고 직접 계산하지 마세요. "
                       "수급표를 만들면 외국인·기관·개인 칸을 위 일별 값으로 모두 채우세요. '○거래일 연속'은 시장(코스피·코스닥)과 주체(외국인·기관)별 "
                       "위 값을 쓰고, 문장에 시장을 꼭 밝히세요. '마감 직후 잠정치'로 표시된 값은 본문에 '잠정'이라고 밝히세요.)")
    print(f"[flow-hist] 확정 수급 {len(_FLOW_FACTS)}줄 확보({src})")

# ===================== 한국은행 ECOS 공식 통계 (2026-11-26 도입) =====================
# 기준금리·국고채·원/달러 매매기준율·소비자물가를 한은 1차 자료로 프롬프트에 주입한다.
# 키는 환경변수 ECOS_API_KEY(Actions 시크릿)로만 받으며 로그·예외 메시지에 노출하지 않는다.
# 실패해도 발행은 계속(해당 줄만 생략).
def _ecos_rows(key, stat, cycle, start, end, item, n=100):
    url = f"https://ecos.bok.or.kr/api/StatisticSearch/{key}/json/kr/1/{n}/{stat}/{cycle}/{start}/{end}/{item}"
    try:
        j = json.loads(_http_text(url, timeout=20))
    except Exception as e:
        raise RuntimeError(f"ECOS {stat} 호출 실패: {e}".replace(key, "***")[:200])
    s = j.get("StatisticSearch")
    if not s:
        msg = str((j.get("RESULT") or {}).get("MESSAGE", "응답 없음"))
        raise RuntimeError(f"ECOS {stat}: {msg}".replace(key, "***")[:200])
    out = []
    for r in s.get("row", []):
        try:
            out.append((r["TIME"], float(r["DATA_VALUE"])))
        except (TypeError, ValueError, KeyError):
            pass
    out.sort()
    return out

def _fd(t):
    """'YYYYMMDD' → 'M/D'"""
    return f"{int(t[4:6])}/{int(t[6:8])}"

def build_ecos_facts(now):
    """한국은행 ECOS → 프롬프트용 '한국은행 공식 통계' 줄. 숫자는 코드가 계산(bp·전년비)."""
    _ECOS_FACTS.clear(); _ECOS_FACTS_RAW.clear()
    key = os.environ.get("ECOS_API_KEY", "").strip()
    if not key:
        print("::notice title=ECOS 키 없음::ECOS_API_KEY 미설정 — 한국은행 공식 통계 블록 생략")
        return
    end = now.strftime("%Y%m%d")
    s21 = (now - timedelta(days=21)).strftime("%Y%m%d")
    s500 = (now - timedelta(days=500)).strftime("%Y%m%d")
    lines, fails = [], []
    base_now = None
    try:   # 기준금리(일별) — 마지막 변경일 추적
        rows = _ecos_rows(key, "722Y001", "D", s500, end, "0101000", n=700)
        cur_t, cur_v = rows[-1]
        i = len(rows) - 1
        while i > 0 and rows[i - 1][1] == cur_v:
            i -= 1
        base_now = cur_v
        if i > 0:
            lines.append(f"기준금리: 연 {cur_v:.2f}% ({_fd(rows[i][0])}부터 적용, 직전 {rows[i-1][1]:.2f}%, ECOS {_fd(cur_t)} 조회)")
        else:
            lines.append(f"기준금리: 연 {cur_v:.2f}% (최근 500일 변경 없음, ECOS {_fd(cur_t)} 조회)")
    except Exception as e:
        fails.append(str(e))
    for label, item in (("국고채 3년", "010200000"), ("국고채 10년", "010210000")):
        try:
            rows = _ecos_rows(key, "817Y002", "D", s21, end, item)
            if len(rows) < 2:
                raise RuntimeError(f"ECOS {label}: 데이터 부족")
            (t, v), (tp, vp) = rows[-1], rows[-2]
            seg = f"{label} {v:.3f}%({_fd(t)}) · 전 거래일({_fd(tp)}) 대비 {round((v - vp) * 100, 1):+.1f}bp"
            if len(rows) >= 6:
                t5, v5 = rows[-6]
                seg += f" · 5거래일 전({_fd(t5)}) 대비 {round((v - v5) * 100, 1):+.1f}bp"
            if base_now is not None:
                seg += f" · 기준금리와의 차 {round((v - base_now) * 100, 1):+.1f}bp"
            lines.append(seg)
            _ECOS_FACTS_RAW[label] = rows[-1]
        except Exception as e:
            fails.append(str(e))
    if "국고채 3년" in _ECOS_FACTS_RAW and "국고채 10년" in _ECOS_FACTS_RAW:
        a, b = _ECOS_FACTS_RAW["국고채 3년"], _ECOS_FACTS_RAW["국고채 10년"]
        if a[0] == b[0]:
            lines.append(f"국고채 10년-3년 스프레드 {round((b[1] - a[1]) * 100, 1):+.1f}bp({_fd(a[0])})")
    try:
        rows = _ecos_rows(key, "731Y001", "D", s21, end, "0000001")
        (t, v), (tp, vp) = rows[-1], rows[-2]
        lines.append(f"원/달러 매매기준율 {v:,.1f}원({_fd(t)}) · 전 거래일({_fd(tp)}) 대비 {v - vp:+.1f}원 (장중 시세 아님)")
    except Exception as e:
        fails.append(str(e))
    try:   # 소비자물가지수 총지수(2020=100) 전년동월비
        s14 = (now.replace(day=1) - timedelta(days=430)).strftime("%Y%m")
        rows = _ecos_rows(key, "901Y009", "M", s14, now.strftime("%Y%m"), "0")
        t, v = rows[-1]
        prev_y = f"{int(t[:4]) - 1}{t[4:6]}"
        d = dict(rows)
        if prev_y in d and len(rows) >= 2:
            yoy = (v / d[prev_y] - 1) * 100
            mom = (v / rows[-2][1] - 1) * 100
            lines.append(f"소비자물가지수(총지수) {t[:4]}년 {int(t[4:6])}월 전년동월비 {yoy:+.1f}% · 전월비 {mom:+.1f}% (지수 {v:.2f}, 통계청 작성·ECOS 수록)")
    except Exception as e:
        fails.append(str(e))
    for f in fails:
        print(f"::warning title=ECOS 일부 실패::{f}")
    if not lines:
        return
    _ECOS_FACTS.append("[한국은행 공식 통계(ECOS) — 1차 자료. 아래 값은 코드가 계산한 확정치]: " + " | ".join(lines))
    _ECOS_FACTS.append("(ECOS 사용 규칙 — 기준금리·국고채(3년·10년) 금리·원/달러 매매기준율·소비자물가 전년비는 위 값만 쓰세요. "
                       "웹 검색 기사 값과 다르면 위 값을 따르고 날짜를 함께 밝히세요. 날짜가 오늘보다 앞서면 '○일 기준'으로 쓰고 오늘 값처럼 쓰지 마세요. "
                       "국고채 금리 변동은 위 bp 계산값을 그대로 옮기세요. 매매기준율은 장중 시세가 아니라 고시 기준환율이며 USD/KRW 현재 시세(지표표)와 구분하세요.)")
    print(f"[ecos] 공식 통계 {len(lines)}줄 확보" + (f" (실패 {len(fails)})" if fails else ""))

_ECOS_FACTS_RAW = {}


def fetch_us_index_week():
    """사고#43: 미 주요 지수의 마지막 거래일 '하루' 등락과 '주간'(직전 주 마지막 종가 대비) 등락. 야후 일봉."""
    out = {}
    for sym, nm in (("^SOX", "필라델피아 반도체지수"), ("^IXIC", "나스닥"), ("^GSPC", "S&P 500"), ("^DJI", "다우")):
        try:
            j = _yahoo_get(f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=1mo&interval=1d")
            r = j["chart"]["result"][0]
            ts = r.get("timestamp") or []
            cl = (r["indicators"]["quote"][0]).get("close") or []
            bars = [(datetime.fromtimestamp(t, timezone(timedelta(hours=-5))).date(), c) for t, c in zip(ts, cl) if c]
            if len(bars) < 6:
                continue
            d1, c1 = bars[-1]; c0 = bars[-2][1]
            wk = d1.isocalendar()[:2]
            prevw = [c for d, c in bars if d.isocalendar()[:2] < wk]
            if not prevw:
                continue
            out[nm] = (f"{d1.month}/{d1.day}({WEEKDAY_KR[d1.weekday()]})", (c1 / c0 - 1) * 100, (c1 / prevw[-1] - 1) * 100)
        except Exception as e:
            sys.stderr.write(f"[idx-week] {nm} 실패: {e}\n")
    _IDX_WEEK.clear(); _IDX_WEEK.update(out)
    if out:
        print("[idx-week] " + ", ".join(f"{k} {v[0]} 일간 {v[1]:+.2f}% · 주간 {v[2]:+.2f}%" for k, v in out.items()))
    return out

_IDX_ALIAS = {"필라델피아 반도체지수": ("필라델피아 반도체", "필라델피아반도체", "SOX"),
              "나스닥": ("나스닥",), "S&P 500": ("S&amp;P", "S&P"), "다우": ("다우",)}

def fix_daily_weekly_mixups(htmlstr):
    """사고#43: '지수 … 주간 X%'의 X가 실제로는 마지막 거래일 하루 등락이고 주간 값과 다르면 '주간'→'하루'로 교정."""
    msgs = []
    if not _IDX_WEEK:
        return htmlstr, msgs
    def _one(part):
        for nm, (dlab, dpct, wpct) in _IDX_WEEK.items():
            for al in _IDX_ALIAS.get(nm, (nm,)):
                pat = re.compile(re.escape(al) + r"[^.。!?]{0,60}?(주간)((?:\s|<[^>]+>)*)[+\-−]?(\d+(?:\.\d+)?)\s*%")
                def _r(m):
                    v = float(m.group(3)); nd = len(m.group(3).split(".")[1]) if "." in m.group(3) else 0
                    if round(abs(dpct), nd) == round(v, nd) and abs(abs(wpct) - v) > 0.15:
                        msgs.append(f"{nm} '주간 {m.group(3)}%' → '하루 {m.group(3)}%'({dlab} 일간, 주간은 {wpct:+.2f}%)")
                        a, b = m.span(1)
                        return m.group(0)[:a - m.start()] + "하루" + m.group(0)[b - m.start():]
                    return m.group(0)
                part = pat.sub(_r, part)
        return part
    parts = re.split(r"(<svg.*?</svg>)", htmlstr, flags=re.S)
    return "".join(p if p.startswith("<svg") else _one(p) for p in parts), msgs

def fix_guidance_bounds(htmlstr):
    """사고#43: '가이던스(X) 상단/하단'에서 X가 기사에 'X(±p%)'로 적힌 중앙값이면 실제 상·하단 값으로 교정."""
    msgs = []
    plain = re.sub(r"<[^>]+>", "", htmlstr)
    mids = {}
    for m in re.finditer(r"([\d,]+)억\s*달러\s*\(\s*±\s*(\d+(?:\.\d+)?)\s*%\s*\)", plain):
        mids[m.group(1)] = float(m.group(2))
    if not mids:
        return htmlstr, msgs
    pat = re.compile(r"가이던스\s*\(\s*((?:<[^>]+>)*)([\d,]+)억\s*달러((?:</[^>]+>)*)\s*\)\s*(상단|하단)")
    def _r(m):
        x = m.group(2)
        if x not in mids:
            return m.group(0)
        mid = float(x.replace(",", "")); p = mids[x]
        bound = mid * (1 + p / 100) if m.group(4) == "상단" else mid * (1 - p / 100)
        b = f"{int(round(bound)):,}"
        msgs.append(f"가이던스({x}억 달러) {m.group(4)} → {m.group(4)} 약 {b}억 달러(중앙값 {x}억 달러, ±{p:g}%)")
        return f"가이던스 {m.group(4)}({m.group(1)}약 {b}억 달러{m.group(3)}, 중앙값 {x}억 달러)"
    return pat.sub(_r, htmlstr), msgs

def fetch_oil_settle():
    """WTI·브렌트 '간밤 정산가'와 그 등락(전 정산 대비). 야후 일봉 기준."""
    out = {}
    for sym, nm in (("CL=F", "WTI"), ("BZ=F", "브렌트")):
        try:
            j1 = _yahoo_get(f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=1d&interval=1d")
            s1 = float((((j1.get("chart") or {}).get("result") or [{}])[0].get("meta") or {}).get("chartPreviousClose"))
            j2 = _yahoo_get(f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=1mo&interval=1d")
            closes = [c for c in (((j2["chart"]["result"][0]["indicators"]["quote"][0]).get("close")) or []) if c]
            hit = [i for i, c in enumerate(closes) if abs(c - s1) < 0.006]
            if hit:
                idx = max(hit)
            else:
                # 야후 chartPreviousClose가 일봉 종가와 정확히 안 맞는 날(2026-12-01 사고) —
                # 가장 가까운 일봉(0.5% 이내)을 정산가로 본다. 그래도 없으면 실패 처리.
                idx = min(range(len(closes)), key=lambda i: abs(closes[i] - s1))
                if abs(closes[idx] - s1) / s1 > 0.005:
                    raise ValueError(f"기준가 {s1}와 맞는 일봉 없음")
            if idx < 1:
                raise ValueError("직전 정산가 없음")
            s0 = closes[idx - 1]
            out[nm] = (closes[idx], (closes[idx] / s0 - 1) * 100)
        except Exception as e:
            sys.stderr.write(f"[oil] {nm} 정산가 확보 실패: {e}\n")
    _OIL_SETTLE.clear(); _OIL_SETTLE.update(out)
    if out:
        print("[oil] 간밤 정산가: " + ", ".join(f"{k} ${v[0]:.2f}({v[1]:+.2f}%)" for k, v in out.items()))
    return out

def _krw_amount(val, price=None, vol=None):
    """거래대금 원시값 → 'X조 X,XXX억원'. 가격×거래량과 비교해 단위(원/백만원)를 판별."""
    try:
        v = float(str(val).replace(",", ""))
    except Exception:
        return "—"
    try:
        approx = float(price) * float(vol)
        if approx > 0 and 0.2 < (v * 1e6) / approx < 5:
            v *= 1e6          # 백만원 단위였음
    except Exception:
        pass
    return _eok(v / 1e8).lstrip("+")

def fix_flow_streaks(htmlstr):
    """사고#42→#43: '(코스피|코스닥) (외국인|기관) N거래일 연속 순매수/순매도'의 N을 확정 수급 계산값으로 교정.
    시장은 같은 문단(p·li·td)의 같은 문장 안에서 그 문구 바로 앞에 나온 '코스닥/코스피(유가증권)'로 판단하고,
    문장에 시장 언급이 없으면 코스피로 보되 그 숫자가 코스닥 값과 같으면 건드리지 않는다.
    과거 구간 서술(직전·앞선·당시, 기준일과 다른 'M월 D일', 끝 날짜가 기준일이 아닌 'M/D~M/D')은 교정하지 않는다."""
    msgs = []
    if not any(k in _FLOW_STATE for k in ("KOSPI", "KOSDAQ")):
        return htmlstr, msgs
    asof = _FLOW_STATE.get("_asof", "")
    ok_md = set()
    for d in (asof, datetime.now(KST).strftime("%Y-%m-%d")):
        if d:
            ok_md.add((int(d[5:7]), int(d[8:10])))
    pat = re.compile(r"(?P<who>외국인|기관)(?P<j>(?:투자자)?(?:은|이|의|도)?\s*(?:<[^>]+>\s*)*)(?P<n>\d+)"
                     r"(?P<mid>거래일\s*연속\s*(?:\((?P<rng>[^)]{0,24})\)\s*)?(?:소폭\s*|대규모\s*)?)(?P<side>순매수|순매도)")
    MK = {"KOSPI": "코스피", "KOSDAQ": "코스닥"}
    def _market(src, pos):
        blk = max(src.rfind(t, 0, pos) for t in ("<p", "<li", "<td", "<h1", "<h2", "<h3", '<div class="ah-'))
        pre_blk = re.sub(r"<[^>]+>", "", src[max(0, blk):pos])
        pre_blk = re.split(r"[.!?](?:\s|$)", pre_blk)[-1]   # 같은 문장 안에서만 시장을 찾는다
        hits = [(mm.start(), mm.group(0)) for mm in re.finditer(r"코스닥|코스피|유가증권", pre_blk)]
        if hits:
            return ("KOSDAQ" if hits[-1][1] == "코스닥" else "KOSPI"), True
        return "KOSPI", False
    def _fix_part(src):
        out, last = [], 0
        for m in pat.finditer(src):
            key = "frgn" if m.group("who") == "외국인" else "orgn"
            mk, sure = _market(src, m.start())
            st = (_FLOW_STATE.get(mk) or {}).get(key)
            if not st:
                continue
            sign, days, d_from, d_to = st
            side = "순매수" if sign > 0 else "순매도"
            n = int(m.group("n"))
            if m.group("side") != side or n == days:
                continue
            if not sure:
                other = (_FLOW_STATE.get("KOSDAQ" if mk == "KOSPI" else "KOSPI") or {}).get(key)
                if other and other[1] == n:
                    continue
            _pre = re.sub(r"<[^>]+>", "", src[max(0, m.start() - 240):m.start()])
            _pre = re.split(r"[.!?]\s|\n", _pre)[-1]
            _post = re.sub(r"<[^>]+>", "", src[m.end():m.end() + 80]).split(".")[0]
            sent = _pre + re.sub(r"<[^>]+>", "", m.group(0)) + _post
            if re.search(r"(직전|앞선|이전|그 전|당시|지난주)\s*\S{0,6}\s*$", _pre[-14:]):
                continue
            if any((int(a), int(b_)) not in ok_md for a, b_ in re.findall(r"(\d{1,2})월\s*(\d{1,2})일", sent)):
                continue
            rng = m.group("rng") or ""
            new_mid = m.group("mid")
            if rng:
                ends = re.findall(r"(\d{1,2})/(\d{1,2})", rng)
                if not ends or (int(ends[-1][0]), int(ends[-1][1])) not in ok_md:
                    continue
                new_rng = f"{int(d_from[5:7])}/{int(d_from[8:10])}~{int(d_to[5:7])}/{int(d_to[8:10])}"
                new_mid = new_mid.replace(f"({rng})", f"({new_rng})")
            msgs.append(f"{MK[mk]} {m.group('who')} {n}거래일 연속 {side} → {days}거래일(확정 수급 계산값{'' if sure else ', 시장 미표기→코스피로 판단'})")
            out.append(src[last:m.start()])
            out.append(m.group("who") + m.group("j") + str(days) + new_mid + m.group("side"))
            last = m.end()
        out.append(src[last:])
        return "".join(out)
    parts = re.split(r"(<svg.*?</svg>)", htmlstr, flags=re.S)
    htmlstr = "".join(p if p.startswith("<svg") else _fix_part(p) for p in parts)
    return htmlstr, msgs

def add_oil_note(htmlstr):
    """표에 WTI가 있으면 '작성 시각 시세 vs 간밤 정산가' 안내를 표 바로 아래 자동 삽입."""
    w = _OIL_SETTLE.get("WTI")
    if not w:
        return htmlstr
    m = re.search(r"<table[^>]*>(?:(?!</table>).)*WTI(?:(?!</table>).)*</table>", htmlstr, re.S)
    if not m:
        return htmlstr
    b = _OIL_SETTLE.get("브렌트")
    note = (f'\n<p class="small">※ 표의 WTI는 작성 시각(한국시간) 시세와 직전 정산가 대비 등락입니다. 간밤 뉴욕상업거래소(NYMEX) 정산가는 '
            f'배럴당 {w[0]:,.2f}달러({w[1]:+.2f}%)' + (f', 브렌트 {b[0]:,.2f}달러({b[1]:+.2f}%)' if b else '') + '입니다.</p>\n')
    return htmlstr[:m.end()] + note + htmlstr[m.end():]


def fetch_value_rank(token, app_key, app_secret, n=5):
    """국내 거래대금(거래금액) 상위 종목 — best-effort. 저가주 쏠림 방지 위해 거래량 대신 거래대금 기준. 실패 시 None."""
    try:
        params = {
            "fid_cond_mrkt_div_code": "J", "fid_cond_scr_div_code": "20171",
            "fid_input_iscd": "0000", "fid_div_cls_code": "0", "fid_blng_cls_code": "3",  # 3=거래금액(거래대금)순
            "fid_trgt_cls_code": "111111111", "fid_trgt_exls_cls_code": "0000000000",
            "fid_input_price_1": "", "fid_input_price_2": "", "fid_vol_cnt": "",
            "fid_input_date_1": "",
        }
        data = kis_get("/uapi/domestic-stock/v1/quotations/volume-rank", "FHPST01710000",
                       params, token, app_key, app_secret)
        if data.get("rt_cd") != "0":
            return None
        out = []
        for o in data.get("output", [])[:n]:
            out.append({
                "name": o.get("hts_kor_isnm", "—"),
                "code": o.get("mksc_shrn_iscd") or o.get("stck_shrn_iscd") or "",
                "price": o.get("stck_prpr", "—"),
                "ctrt": o.get("prdy_ctrt", "—"),
                "vol": o.get("acml_vol", "—"),
                "val": _krw_amount(o.get("acml_tr_pbmn"), o.get("stck_prpr"), o.get("acml_vol")),   # 사고#42: 단위 포함
                "sign": o.get("prdy_vrss_sign", "3"),
            })
        return out or None
    except Exception as e:
        sys.stderr.write(f"[val] 거래대금순위 실패: {e}\n")
        return None


# --------------------- 종목 핵심지표(전일종가/금일종가/거래량/시가총액) ---------------------
# AI는 표를 직접 쓰지 않고 본문에 {{STOCK|시장|식별자|종목명}} 토큰만 남긴다.
# 그 자리에 코드가 KIS(한국)/FMP(미국)로 실제 숫자를 받아 '항상 동일한 4줄 표'를 박는다.
FMP_BASE = "https://financialmodelingprep.com/api/v3"

def _ci(n):
    try:
        return f"{int(round(float(n))):,}"
    except Exception:
        return None

def _mcap_usd(raw):
    try:
        v = float(raw)
    except Exception:
        return None
    if v <= 0:
        return None
    if v >= 1e12: return f"${v/1e12:.2f}T"
    if v >= 1e9:  return f"${v/1e9:.1f}B"
    if v >= 1e6:  return f"${v/1e6:.1f}M"
    return f"${v:,.0f}"

def _mcap_kr(eok):
    try:
        v = float(eok)
    except Exception:
        return None
    if v <= 0:
        return None
    jo = int(v // 10000); rem = int(round(v % 10000))
    if jo and rem: return f"{jo:,}조 {rem:,}억원"
    if jo:         return f"{jo:,}조원"
    return f"{rem:,}억원"

_CHGCOLOR = {"up": "#C0392B", "down": "#1B5E9B", "flat": "#1a1a1a"}  # 상승 빨강 / 하락 파랑 / 보합 검정

def _pct_disp(rate):
    """부호 있는 실수(%) → ('+10.64%'|'-0.37%'|'0.00%', 'up'|'down'|'flat'). 실패 시 (None,'flat')."""
    try:
        v = float(rate)
    except Exception:
        return (None, "flat")
    if v > 0:
        return (f"+{v:.2f}%", "up")
    if v < 0:
        return (f"{v:.2f}%", "down")
    return ("0.00%", "flat")


_FMP_BAD = {}   # {경로: 연속 402/401/403 횟수} — 2026-12-01: FMP 402(결제 필요) 연타로 실행이 길어지고 로그가 묻히는 문제

def _fmp_get(url):
    """JSON GET. FMP 호스트는 같은 경로가 2회 연속 402/401로 막히면 이후 호출을 즉시 건너뛴다(서킷브레이커)."""
    host_path = None
    if "financialmodelingprep.com" in url:
        host_path = urllib.parse.urlparse(url).path
        if _FMP_BAD.get(host_path, 0) >= 2:
            raise urllib.error.HTTPError(url.split("?")[0], 402, "FMP 경로 차단됨(연속 402) — 호출 생략", None, None)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20) as r:
            data = json.load(r)
        if host_path:
            _FMP_BAD.pop(host_path, None)
        return data
    except urllib.error.HTTPError as e:
        if host_path and e.code in (401, 402):
            _FMP_BAD[host_path] = _FMP_BAD.get(host_path, 0) + 1
            if _FMP_BAD[host_path] == 2:
                print(f"::error title=FMP {e.code} 연속 발생::{host_path} — FMP 요금제·결제·한도 확인 필요(FMP_API_KEY). 이후 같은 경로 호출은 생략하고 야후/웹검색 폴백으로 진행")
        raise

def fmp_quote(ticker, fmp_key):
    """미국 종목 → {pc,c,vol,mcap}. FMP stable /quote 우선, 실패 시 구버전 v3, 그래도 안 되면 None."""
    if not fmp_key:
        sys.stderr.write("[fmp] FMP_API_KEY 비어있음 — Actions 시크릿 확인 필요\n")
        return None
    t = urllib.parse.quote(ticker); k = urllib.parse.quote(fmp_key)
    urls = [
        f"https://financialmodelingprep.com/stable/quote?symbol={t}&apikey={k}",
        f"https://financialmodelingprep.com/api/v3/quote/{t}?apikey={k}",
    ]
    for u in urls:
        try:
            arr = _fmp_get(u)
            if isinstance(arr, dict):
                if arr.get("Error Message") or arr.get("error"):
                    sys.stderr.write(f"[fmp] {ticker} API응답오류: {str(arr)[:140]}\n")
                    continue
                arr = [arr]
            if not arr:
                continue
            q = arr[0]
            pc, c, vol, mc = q.get("previousClose"), q.get("price"), q.get("volume"), q.get("marketCap")
            if c is None and pc is None:
                continue
            chg_disp, chg_dir = _pct_disp(q.get("changePercentage", q.get("changesPercentage")))
            return {
                "pc":   (f"${float(pc):,.2f}" if pc is not None else "—"),
                "c":    (f"${float(c):,.2f}"  if c  is not None else "—"),
                "chg":  chg_disp, "dir": chg_dir,
                "vol":  ((_ci(vol) + "주") if _ci(vol) else "—"),
                "mcap": (_mcap_usd(mc) or "—"),
            }
        except Exception as e:
            code = getattr(e, "code", None)
            sys.stderr.write(f"[fmp] {ticker} 실패{(' HTTP '+str(code)) if code else ''}: {e}\n")
    return None

def twelvedata_quote(symbol, td_key):
    """FMP가 빈값을 준 미국 종목의 2차 폴백.
    Twelve Data quote → {pc,c,chg,dir,vol,mcap}. 시가총액은 무료 플랜 미제공이라 '—'."""
    if not td_key:
        return None
    try:
        sym = urllib.parse.quote(symbol.strip().upper())
        url = (f"https://api.twelvedata.com/quote?symbol={sym}"
               f"&apikey={urllib.parse.quote(td_key)}")
        j = _fmp_get(url)  # 동일한 JSON GET 헬퍼 재사용
    except Exception as e:
        sys.stderr.write(f"[td] {symbol} 호출 실패: {e}\n")
        return None
    if not isinstance(j, dict) or j.get("status") == "error" or j.get("code"):
        sys.stderr.write(f"[td] {symbol} 응답오류: {str(j)[:140]}\n")
        return None
    pc, c, vol = j.get("previous_close"), j.get("close"), j.get("volume")
    if c is None and pc is None:
        return None
    def _usd(x):
        try:
            return f"${float(x):,.2f}"
        except Exception:
            return "—"
    chg_disp, chg_dir = _pct_disp(j.get("percent_change"))
    return {
        "pc":   (_usd(pc) if pc is not None else "—"),
        "c":    (_usd(c)  if c  is not None else "—"),
        "chg":  chg_disp, "dir": chg_dir,
        "vol":  ((_ci(vol) + "주") if _ci(vol) else "—"),
        "mcap": "—",  # Twelve Data 무료: 시가총액 미제공 → 그 칸만 '—'
    }


def fmp_index(symbol, fmp_key):
    """지수(예: ^DJI) → {value,change,dir}. 실패 시 None."""
    if not fmp_key:
        return None
    t = urllib.parse.quote(symbol); k = urllib.parse.quote(fmp_key)
    for u in (f"https://financialmodelingprep.com/stable/quote?symbol={t}&apikey={k}",
              f"https://financialmodelingprep.com/api/v3/quote/{t}?apikey={k}"):
        try:
            arr = _fmp_get(u)
            if isinstance(arr, dict):
                arr = [arr]
            if not arr:
                continue
            q = arr[0]
            price = q.get("price")
            chg = q.get("changePercentage", q.get("changesPercentage"))
            if price is None:
                continue
            c = float(chg) if chg is not None else 0.0
            return {"value": f"{float(price):,.2f}",
                    "change": f"{'+' if c >= 0 else ''}{c:.2f}%",
                    "dir": "up" if c >= 0 else "down"}
        except Exception as e:
            sys.stderr.write(f"[fmp-index] {symbol} 실패: {e}\n")
    return None


# ---------------- 무료(야후) 미국 데이터 경로 — FMP 유료화 대응(2026-07-07) ----------------
# FMP Free 플랜이 quote/most-actives/news를 402(Payment Required)로 막으면서 신설.
# 야후 파이낸스 공개 엔드포인트(키·인증 불필요)를 폴백으로 사용한다. 호출 순서는
# 항상 FMP 먼저 → 실패 시 야후. (추후 FMP 유료 전환 시 자동으로 FMP 경로 복귀)

def _yahoo_get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"}), timeout=20) as r:
        return json.load(r)

def yahoo_chart_quote(sym):
    """야후 v8 chart(무키) → {'price','prev','vol','pct'} 또는 None."""
    try:
        j = _yahoo_get(f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=1d&interval=1d")
        meta = ((j.get("chart") or {}).get("result") or [{}])[0].get("meta") or {}
        price = meta.get("regularMarketPrice")
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        vol = meta.get("regularMarketVolume")
        if price is None:
            return None
        pct = ((float(price) / float(prev)) - 1.0) * 100.0 if prev else None
        return {"price": float(price), "prev": (float(prev) if prev else None),
                "vol": (float(vol) if vol else 0.0), "pct": pct}
    except Exception as e:
        sys.stderr.write(f"[yh] {sym} chart 실패: {e}\n")
        return None

def yahoo_index(symbol):
    """지수(예: ^DJI) → {value,change,dir}. fmp_index와 동일 형태. 실패 시 None."""
    q = yahoo_chart_quote(symbol)
    if not q or q.get("pct") is None:
        return None
    c = q["pct"]
    return {"value": f"{q['price']:,.2f}",
            "change": f"{'+' if c >= 0 else ''}{c:.2f}%",
            "dir": "up" if c >= 0 else "down"}

def yahoo_stock_fallback(sym):
    """개별 미국 종목 3차 폴백 → std_stock_table용 dict. 시가총액은 미제공 '—'."""
    q = yahoo_chart_quote(sym)
    if not q:
        return None
    chg_disp, chg_dir = _pct_disp(q.get("pct"))
    return {"pc": (f"${q['prev']:,.2f}" if q.get("prev") else "—"),
            "c": f"${q['price']:,.2f}",
            "chg": chg_disp, "dir": chg_dir,
            "vol": ((_ci(q.get("vol")) + "주") if _ci(q.get("vol")) else "—"),
            "mcap": "—"}

def fetch_us_yields():
    """미국 국채금리(^TNX 10년물, ^TYX 30년물) — 야후 무키 경로. (독자 피드백 반영, 2026-07-07)
    야후 금리 지수는 수익률×10 관례가 혼재하므로 20 초과 시 10으로 나눠 정규화.
    반환: {'미국 10년물 금리': {value,change,dir}, ...} · 실패 항목은 생략(비치명)."""
    out = {}
    for sym, name in (("^TNX", "미국 10년물 금리"), ("^TYX", "미국 30년물 금리")):
        q = yahoo_chart_quote(sym)
        if not q or q.get("prev") is None:
            continue
        v, pv = q["price"], q["prev"]
        if v > 20: v /= 10.0
        if pv > 20: pv /= 10.0
        d = v - pv
        out[name] = {"value": f"{v:.2f}%",
                     "change": f"{'+' if d >= 0 else ''}{d:.2f}%p",
                     "dir": "up" if d >= 0 else "down"}
    if out:
        print("[yh] 국채금리 확보: " + ", ".join(f"{k} {v['value']}({v['change']})" for k, v in out.items()))
    return out


# 무료 경로 후보 유니버스 — 미국 대형·초대형 유동성 상위 40종목(거래대금 상위권 상시 커버).
# 시총 필터를 API 없이 대신하는 장치이므로, 신규 대형주 등장 시 여기에 추가할 것.
US_UNIVERSE = [
    ("NVDA","엔비디아"),("TSLA","테슬라"),("AAPL","애플"),("MSFT","마이크로소프트"),
    ("AMZN","아마존"),("META","메타"),("GOOGL","알파벳"),("AVGO","브로드컴"),
    ("AMD","AMD"),("MU","마이크론"),("INTC","인텔"),("PLTR","팔란티어"),
    ("SMCI","슈퍼마이크로"),("QCOM","퀄컴"),("ARM","Arm"),("TSM","TSMC"),
    ("COIN","코인베이스"),("MSTR","스트래티지"),("LRCX","램리서치"),("AMAT","어플라이드머티어리얼즈"),
    ("KLAC","KLA"),("WDC","웨스턴디지털"),("STX","씨게이트"),("SNDK","샌디스크"),
    ("DELL","델"),("ORCL","오라클"),("NFLX","넷플릭스"),("CRM","세일즈포스"),
    ("PANW","팔로알토네트웍스"),("NOW","서비스나우"),("UBER","우버"),("HOOD","로빈후드"),
    ("JPM","JP모건"),("XOM","엑슨모빌"),("LLY","일라이릴리"),("UNH","유나이티드헬스"),
    ("WMT","월마트"),("COST","코스트코"),("VRT","버티브"),("CEG","컨스텔레이션에너지"),
]
US_KR_NAMES = dict(US_UNIVERSE)

def fetch_us_movers_free(n=5):
    """무료 경로: 유니버스 40종목을 야후 차트로 훑어 거래대금(주가×거래량) 상위 n 반환.
    유니버스 자체가 대형주라 페니·소형주 필터가 내장된 셈. 실패 시 None."""
    rows = []
    for i, (sym, kr) in enumerate(US_UNIVERSE):
        if i:
            time.sleep(0.12)
        q = yahoo_chart_quote(sym)
        if not q or q["price"] < 5.0:
            continue
        val = q["price"] * (q.get("vol") or 0.0)
        if val <= 0:
            continue
        chg, _ = _pct_disp(q.get("pct"))
        rows.append({"symbol": sym, "name": kr,
                     "price": f"${q['price']:,.2f}", "chg": chg, "_val": val})
    if not rows:
        return None
    rows.sort(key=lambda r: r["_val"], reverse=True)
    print(f"[yh] 무료 경로 거래대금 상위: {', '.join(r['symbol'] for r in rows[:n])}")
    return [{k: v for k, v in r.items() if k != "_val"} for r in rows[:n]]

def fetch_trending_us():
    """무료 뉴스픽 대체: 야후 트렌딩(US) 상위 티커 중 대형·유동성 조건
    (주가 $5+ · 당일 거래대금 $10억+) 통과 첫 종목. 실패 시 None."""
    try:
        j = _yahoo_get("https://query1.finance.yahoo.com/v1/finance/trending/US?count=10")
        quotes = ((j.get("finance") or {}).get("result") or [{}])[0].get("quotes") or []
        syms = [str(q.get("symbol") or "").strip().upper() for q in quotes]
        syms = [s for s in syms if s and s.isalpha() and 1 <= len(s) <= 5]
    except Exception as e:
        sys.stderr.write(f"[yh] 트렌딩 조회 실패: {e}\n")
        return None
    for i, sym in enumerate(syms[:6]):
        if i:
            time.sleep(0.12)
        q = yahoo_chart_quote(sym)
        if not q or q["price"] < 5.0:
            continue
        if q["price"] * (q.get("vol") or 0.0) < 1.0e9:
            continue
        chg, _ = _pct_disp(q.get("pct"))
        print(f"[yh] 화제성 픽(야후 트렌딩): {sym}")
        return {"symbol": sym, "name": US_KR_NAMES.get(sym, ""),
                "price": f"${q['price']:,.2f}", "chg": chg, "news": True}
    return None

def kis_stock(code, token, key, sec):

    """한국 종목 → {pc,c,vol,mcap}. 실패 시 None. (inquire-price FHKST01010100)"""
    if not token or not code:
        return None
    try:
        data = kis_get("/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100",
                       {"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code},
                       token, key, sec)
        if data.get("rt_cd") != "0":
            return None
        o = data.get("output") or {}
        c  = o.get("stck_prpr")    # 현재가(=금일 종가)
        pc = o.get("stck_sdpr")    # 기준가(=전일 종가)
        vol = o.get("acml_vol")    # 누적거래량
        mc = o.get("hts_avls")     # 시가총액(억원)
        sign = o.get("prdy_vrss_sign", "3")   # 1·2 상승 / 4·5 하락 / 3 보합
        try:
            mag = abs(float(o.get("prdy_ctrt", "0")))
            signed = mag if sign in ("1", "2") else (-mag if sign in ("4", "5") else 0.0)
            chg_disp, chg_dir = _pct_disp(signed)
        except Exception:
            chg_disp, chg_dir = (None, "flat")
        return {
            "pc":   ((_ci(pc) + "원") if _ci(pc) else "—"),
            "c":    ((_ci(c) + "원") if _ci(c) else "—"),
            "chg":  chg_disp, "dir": chg_dir,
            "vol":  ((_ci(vol) + "주") if _ci(vol) else "—"),
            "mcap": (_mcap_kr(mc) or "—"),
        }
    except Exception as e:
        sys.stderr.write(f"[kis-stock] {code} 실패: {e}\n")
        return None

def yahoo_kr_stock_fallback(code):
    """국내 종목 2차 폴백(KIS 장애 대비, 2026-07-07 신설) — 야후 {code}.KS→.KQ 순차 시도.
    kis_stock과 동일 형태 {pc,c,chg,dir,vol,mcap} 반환. 시가총액은 미제공 '—'."""
    for suf in (".KS", ".KQ"):
        q = yahoo_chart_quote(f"{code}{suf}")
        if q and q.get("prev"):
            chg_disp, chg_dir = _pct_disp(((q["price"] / q["prev"]) - 1.0) * 100.0)
            print(f"[yh] 국내 {code}{suf} 폴백 성공(시가총액 제외)")
            return {"pc": (_ci(q["prev"]) + "원") if _ci(q["prev"]) else "—",
                    "c": (_ci(q["price"]) + "원") if _ci(q["price"]) else "—",
                    "chg": chg_disp, "dir": chg_dir,
                    "vol": ((_ci(q.get("vol")) + "주") if _ci(q.get("vol")) else "—"),
                    "mcap": "—"}
    return None


def std_stock_table(name, ident, d):
    """전일 종가 / 금일 종가(+등락률) / 거래량 / 시가총액 — 모든 종목 동일한 4줄 표."""
    if d is None:
        d = {"pc": "—", "c": "—", "vol": "—", "mcap": "—"}
    c_cell = esc(d["c"])
    chg = d.get("chg")
    if chg:
        col = _CHGCOLOR.get(d.get("dir", "flat"), "#1a1a1a")
        c_cell += f' <span style="color:{col};font-weight:600">({esc(chg)})</span>'
    head = f'<div class="src-cat">{esc(name)} ({esc(ident)}) — 핵심 지표</div>' if name else ""
    return (head +
        '<table class="grid"><thead><tr><th>항목</th><th>수치</th></tr></thead><tbody>'
        f'<tr><td>전일 종가</td><td>{esc(d["pc"])}</td></tr>'
        f'<tr><td>금일 종가</td><td>{c_cell}</td></tr>'
        f'<tr><td>거래량</td><td>{esc(d["vol"])}</td></tr>'
        f'<tr><td>시가총액</td><td>{esc(d["mcap"])}</td></tr>'
        '</tbody></table>')

def _fmp_fmt(q):
    """FMP quote dict → {pc,c,chg,dir,vol,mcap} 표시문자열."""
    pc, c, vol, mc = q.get("previousClose"), q.get("price"), q.get("volume"), q.get("marketCap")
    chg_disp, chg_dir = _pct_disp(q.get("changePercentage", q.get("changesPercentage")))
    return {
        "pc":   (f"${float(pc):,.2f}" if pc is not None else "—"),
        "c":    (f"${float(c):,.2f}"  if c  is not None else "—"),
        "chg":  chg_disp, "dir": chg_dir,
        "vol":  ((_ci(vol) + "주") if _ci(vol) else "—"),
        "mcap": (_mcap_usd(mc) or "—"),
    }

def _fmp_try(url):
    """URL 1회 호출 → quote dict 리스트(실패/오류 시 빈 리스트)."""
    try:
        arr = _fmp_get(url)
        if isinstance(arr, dict):
            if arr.get("Error Message") or arr.get("error"):
                sys.stderr.write(f"[fmp] 응답오류: {str(arr)[:140]}\n")
                return []
            arr = [arr]
        return arr or []
    except Exception as e:
        code = getattr(e, "code", None)
        tail = url.split("?")[0].rsplit("/", 1)[-1]
        sys.stderr.write(f"[fmp] {tail} 실패{(' HTTP ' + str(code)) if code else ''}: {e}\n")
        return []

def fmp_quotes(tickers, fmp_key):
    """여러 미국 티커 → {TICKER: {...}}. 배치로 한 번에 시도하고,
    빠진 종목은 단일 호출로 보강(분당/버스트 제한 회피: 호출 간격 + 실패 시 대기 후 재시도)."""
    out = {}
    syms = sorted({t.strip().upper() for t in tickers if t and t.strip()})
    if not fmp_key:
        sys.stderr.write("[fmp] FMP_API_KEY 비어있음 — Actions 시크릿 확인 필요\n")
        return out
    if not syms:
        return out
    k = urllib.parse.quote(fmp_key)
    js = urllib.parse.quote(",".join(syms), safe=",")
    # 1) 배치 빠른 경로(되면 1회로 끝, 무료에서 막히면 빈 응답 → 폴백)
    for u in (f"https://financialmodelingprep.com/stable/batch-quote?symbols={js}&apikey={k}",
              f"https://financialmodelingprep.com/stable/quote?symbol={js}&apikey={k}"):
        for q in _fmp_try(u):
            sym = (q.get("symbol") or "").upper()
            if sym and sym not in out:
                out[sym] = _fmp_fmt(q)
        if all(s in out for s in syms):
            return out
    # 2) 빠진 종목은 단일 호출(검증된 엔드포인트). 간격 2초 + 실패 시 20초 후 1회 재시도.
    miss = [s for s in syms if s not in out]
    if miss:
        print(f"[fmp] 배치 미해결 {len(miss)}종목 단일 호출 보강: {', '.join(miss)}")
    for i, sym in enumerate(miss):
        # 사고#46(2026-12-08): FMP가 402로 막힌 날 종목마다 20초씩 쉬며 재시도해 런이 4분 이상 늘었다.
        # 이 경로가 연속 402/401로 차단 상태면 단일 호출·대기를 통째로 생략한다(폴백: Twelve Data·야후).
        if _FMP_BAD.get("/stable/quote", 0) >= 2:
            print("[fmp] /stable/quote 연속 402 — 단일 호출 보강·대기 생략")
            break
        if i:
            time.sleep(2)
        one = f"https://financialmodelingprep.com/stable/quote?symbol={urllib.parse.quote(sym)}&apikey={k}"
        arr = _fmp_try(one)
        if not arr:
            if _FMP_BAD.get("/stable/quote", 0) >= 2:
                continue     # 방금 차단됨 → 20초 대기 무의미
            time.sleep(20)  # 분당 한도 리셋 대기 후 재시도
            arr = _fmp_try(one)
        if arr:
            out[sym] = _fmp_fmt(arr[0])
    return out

def fetch_us_movers(fmp_key, n=5):
    """간밤 미국장 '거래대금(주가×거래량)' 상위 대형주 — 페니주/소형주 배제. 실패 시 None.
    most-actives(거래활발)로 후보를 받은 뒤 quote로 거래량·시총을 확보해 거래대금 기준 재정렬한다."""
    if not fmp_key:
        return None
    k = urllib.parse.quote(fmp_key)
    # 1) 후보군: most-actives(거래활발 상위) — 최대 40종목
    cands = []
    for u in (f"https://financialmodelingprep.com/stable/most-actives?apikey={k}",
              f"https://financialmodelingprep.com/api/v3/stock_market/actives?apikey={k}"):
        try:
            arr = _fmp_get(u)
            if isinstance(arr, dict):
                if arr.get("Error Message") or arr.get("error"):
                    continue
                arr = arr.get("mostActiveStock") or arr.get("data") or []
            if not arr:
                continue
            for q in arr[:40]:
                sym = q.get("symbol") or q.get("ticker") or ""
                if sym and sym not in cands:
                    cands.append(sym)
            if cands:
                break
        except Exception as e:
            sys.stderr.write(f"[us_movers] most-actives 실패: {e}\n")
    if not cands:
        return None
    # 2) 후보 배치 시세(quote)로 거래량·시총 확보 → 거래대금 계산
    syms = urllib.parse.quote(",".join(cands[:40]))
    quotes = None
    for u in (f"https://financialmodelingprep.com/stable/quote?symbol={syms}&apikey={k}",
              f"https://financialmodelingprep.com/api/v3/quote/{syms}?apikey={k}"):
        try:
            quotes = _fmp_get(u)
            if quotes:
                break
        except Exception as e:
            sys.stderr.write(f"[us_movers] quote 실패: {e}\n")
    if not quotes:
        return None
    rows = []
    for q in quotes:
        sym = q.get("symbol") or ""
        if not sym:
            continue
        try:
            price = float(q.get("price") or 0)
            vol = float(q.get("volume") or 0)
        except Exception:
            continue
        try:
            mcap = float(q.get("marketCap") or 0)
        except Exception:
            mcap = 0.0
        # 페니주·소형주 배제: 주가 $5 미만 또는 시총 100억달러 미만 제외(잡주 필터)
        if price < 5.0:
            continue
        if mcap and mcap < 1.0e10:
            continue
        val = price * vol  # 거래대금(달러)
        if val <= 0:
            continue
        chg, _ = _pct_disp(q.get("changesPercentage", q.get("changePercentage")))
        rows.append({"symbol": sym, "name": q.get("name", ""),
                     "price": f"${price:,.2f}", "chg": chg, "_val": val})
    if not rows:
        return None
    rows.sort(key=lambda r: r["_val"], reverse=True)
    return [{kk: vv for kk, vv in r.items() if kk != "_val"} for r in rows[:n]]



def fetch_most_mentioned_us(fmp_key, lookback=120):
    """최근 미국 주식 뉴스에서 가장 많이 언급된 대형주 1개 — 실패 시 None.
    뉴스 목록의 종목 심볼 빈도를 세고, 상위 후보 중 대형주(주가 $5+·시총 100억$+)를 고른다."""
    if not fmp_key:
        return None
    k = urllib.parse.quote(fmp_key)
    arts = None
    for u in (f"https://financialmodelingprep.com/stable/news/stock-latest?limit={lookback}&apikey={k}",
              f"https://financialmodelingprep.com/api/v3/stock_news?limit={lookback}&apikey={k}"):
        try:
            arts = _fmp_get(u)
            if isinstance(arts, dict):
                arts = arts.get("data") or arts.get("content") or []
            if arts:
                break
        except Exception as e:
            sys.stderr.write(f"[most_mentioned] 뉴스 조회 실패: {e}\n")
    if not arts:
        return None
    from collections import Counter
    cnt = Counter()
    for a in arts:
        sym = str(a.get("symbol") or a.get("ticker") or "").strip().upper()
        if sym and sym.isalpha() and 1 <= len(sym) <= 5:
            cnt[sym] += 1
    if not cnt:
        return None
    for sym, _n in cnt.most_common(8):
        try:
            q = (_fmp_get(f"https://financialmodelingprep.com/stable/quote?symbol={sym}&apikey={k}")
                 or _fmp_get(f"https://financialmodelingprep.com/api/v3/quote/{sym}?apikey={k}"))
            if isinstance(q, list) and q:
                q = q[0]
            if not isinstance(q, dict):
                continue
            price = float(q.get("price") or 0); mcap = float(q.get("marketCap") or 0)
            if price < 5.0 or (mcap and mcap < 1.0e10):
                continue
            chg, _ = _pct_disp(q.get("changesPercentage", q.get("changePercentage")))
            return {"symbol": sym, "name": q.get("name", ""),
                    "price": f"${price:,.2f}", "chg": chg, "news": True, "mentions": _n}
        except Exception:
            continue
    return None


def combine_us_focus(base, news_pick, n=5):
    """미국 주목 n종목 = 거래대금 상위 4 + 뉴스 최다 언급 1.
    뉴스픽이 거래대금 상위4와 겹치거나 없으면 거래대금 5순위로 채운다."""
    if not base:
        return base
    top = base[:4]
    syms = {b.get("symbol") for b in top}
    if news_pick and news_pick.get("symbol") and news_pick["symbol"] not in syms:
        np = dict(news_pick); np["news"] = True
        return top + [np]
    return base[:n]  # 겹치거나 뉴스픽 없음 → 거래대금 상위 n


def _prem_disp(p):
    """김치 프리미엄(%) → ('+1.2%'|'-0.8%'|'0.0%', 'up'|'down'|'flat'). 소수 1자리."""
    try:
        v = round(float(p), 1)
    except Exception:
        return (None, "flat")
    if v > 0:
        return (f"+{v:.1f}%", "up")
    if v < 0:
        return (f"{v:.1f}%", "down")
    return ("0.0%", "flat")  # 반올림 후 0이면 보합(±0.0% 어색함 방지)


def _krw_big(won):
    """원화 큰 금액 → '1.2조원' / '3,450억원' / '—'(국내 거래대금 표기용)."""
    try:
        v = float(won)
    except Exception:
        return None
    if v >= 1e12:
        return f"{v/1e12:.1f}조원"
    if v >= 1e8:
        return f"{v/1e8:,.0f}억원"
    return f"{v:,.0f}원"


def fetch_crypto_movers(td_key=None, fx_fallback=None):
    """업비트(원화)·바이낸스(USDT)·USD/KRW로 주요 코인 시세 + 김치 프리미엄 계산.
    공개 시장 데이터(인증/키 불필요)만 사용. 업비트=api.upbit.com,
    바이낸스=data-api.binance.vision(지역차단 회피). 실패 시 None(섹션 자동 생략)."""
    SPECS = [
        ("USDT", "테더",    "KRW-USDT", None),       # 스테이블코인: 기준환율 대비 프리미엄
        ("BTC",  "비트코인", "KRW-BTC",  "BTCUSDT"),
        ("ETH",  "이더리움", "KRW-ETH",  "ETHUSDT"),
        ("XRP",  "리플",    "KRW-XRP",  "XRPUSDT"),
    ]
    # 1) USD/KRW 기준환율 — 사고#39(2026-11-09): Twelve Data 단일 소스가 9/8부터 조용히 실패해
    #    김프 칸이 두 달간 '—'로 나가고 김프 추이 그래프가 9/7에서 멈췄다.
    #    → Twelve Data → 야후(KRW=X, 24시간 호가) → ticker.json USD/KRW 순으로 폴백하고,
    #      어느 소스를 썼는지 표 주석에 남긴다. 셋 다 실패하면 ::warning::으로 알린다.
    usdkrw = None; fx_src = None
    if td_key:
        try:
            k = urllib.parse.quote(td_key)
            j = _fmp_get(f"https://api.twelvedata.com/price?symbol=USD/KRW&apikey={k}")
            if isinstance(j, dict) and j.get("price"):
                usdkrw = float(j["price"]); fx_src = "Twelve Data"
            else:
                sys.stderr.write(f"[crypto] Twelve Data USD/KRW 응답에 price 없음: {str(j)[:160]}\n")
        except Exception as e:
            sys.stderr.write(f"[crypto] USD/KRW 환율(Twelve Data) 실패: {e}\n")
    if usdkrw is None:
        try:
            q = yahoo_chart_quote("KRW=X")
            if q and 900 < float(q.get("price") or 0) < 2500:
                usdkrw = float(q["price"]); fx_src = "야후"
        except Exception as e:
            sys.stderr.write(f"[crypto] USD/KRW 환율(야후) 실패: {e}\n")
    if usdkrw is None and fx_fallback:
        try:
            v = float(str(fx_fallback).replace(",", "").replace("원", "").strip())
            if 900 < v < 2500:
                usdkrw = v; fx_src = "시세판"
        except Exception:
            pass
    if usdkrw is None:
        print("::warning title=김프 계산 불가::USD/KRW 기준환율을 Twelve Data·야후·ticker 어디서도 얻지 못했습니다 — 김프 칸이 '—'로 발행됩니다(사고#39).")
    elif fx_src != "Twelve Data":
        print(f"[crypto] USD/KRW 기준환율 폴백 사용: {fx_src} {usdkrw:,.2f}")
    # 2) 업비트 원화 시세 (공개 quotation, 인증 불필요)
    up = {}
    try:
        mk = ",".join(s[2] for s in SPECS)
        arr = _fmp_get(f"https://api.upbit.com/v1/ticker?markets={urllib.parse.quote(mk)}")
        for o in (arr or []):
            up[o.get("market")] = o
    except Exception as e:
        sys.stderr.write(f"[crypto] 업비트 시세 실패: {e}\n")
        return None
    if not up:
        return None
    # 3) 바이낸스 USDT 시세 (data-api.binance.vision — 공개·미국IP 차단 회피)
    bn = {}
    try:
        syms = [x[3] for x in SPECS if x[3]]
        q = urllib.parse.quote(json.dumps(syms, separators=(",", ":")))
        arr = _fmp_get(f"https://data-api.binance.vision/api/v3/ticker/price?symbols={q}")
        for o in (arr or []):
            try:
                bn[o.get("symbol")] = float(o.get("price"))
            except Exception:
                pass
    except Exception as e:
        sys.stderr.write(f"[crypto] 바이낸스 시세 실패: {e}\n")
    rows, headline = [], {}
    for sym, kname, umk, bsym in SPECS:
        uo = up.get(umk)
        if not uo:
            continue
        krw = uo.get("trade_price")
        try:
            chg_disp, chg_dir = _pct_disp(float(uo.get("signed_change_rate", 0)) * 100.0)
        except Exception:
            chg_disp, chg_dir = (None, "flat")
        prem_pct = prem_dir = None
        binance_disp = "—"
        if sym == "USDT":
            binance_disp = "$1.00"
            if usdkrw and krw:
                pp = (float(krw) / usdkrw - 1.0) * 100.0
                prem_pct, prem_dir = _prem_disp(pp); headline["USDT"] = pp
        else:
            bp = bn.get(bsym)
            if bp:
                binance_disp = (f"${bp:,.2f}" if bp >= 1 else f"${bp:,.4f}")
                if usdkrw and krw:
                    pp = (float(krw) / (bp * usdkrw) - 1.0) * 100.0
                    prem_pct, prem_dir = _prem_disp(pp)
                    if sym == "BTC":
                        headline["BTC"] = pp
        val24h = _krw_big(uo.get("acc_trade_price_24h"))   # 업비트 24h 거래대금(국내 수급 신호)
        rows.append({
            "sym": sym, "name": kname,
            "krw": (f"₩{float(krw):,.0f}" if krw else "—"),
            "chg": (chg_disp or "—"), "dir": chg_dir,
            "binance": binance_disp,
            "prem": prem_pct, "prem_dir": prem_dir,
            "val24h": val24h,
        })
    if not rows:
        return None
    if usdkrw and not any(r.get("prem") for r in rows if r.get("sym") != "USDT"):
        print("::warning title=김프 계산 불가::기준환율은 있으나 바이낸스 시세가 없어 코인 김프를 계산하지 못했습니다(사고#39).")
    return {"usdkrw": usdkrw, "fx_src": fx_src, "rows": rows, "headline": headline}


_USQ = {}   # 사고#40: 미국 종목 공식 시세 캐시(표·프롬프트·차트 공용)


def inject_stock_tables(body, token, key, sec):
    """본문의 {{STOCK|시장|식별자|종목명}} 토큰을 공식 4줄 표로 치환.
    미국 종목은 콤마로 묶어 1회만 호출(분당 제한 회피), 한국 종목은 KIS로 개별 조회."""
    import re
    body = body or ""
    fmp_key = os.environ.get("FMP_API_KEY", "").strip()
    pat = r"(?:<p>\s*)?\{\{\s*STOCK\s*\|\s*([a-zA-Z]+)\s*\|\s*([^|}]+?)\s*\|\s*([^}]*?)\s*\}\}(?:\s*</p>)?"
    toks = re.findall(pat, body)
    us_syms = [ident for (mkt, ident, _nm) in toks if mkt.strip().lower() == "us"]
    # 사고#40: 개장호 '미국 주목 종목'은 main에서 이미 받은 공식 시세(_USQ)를 그대로 써서
    #          프롬프트·차트·표의 등락률/거래량이 한 소스로 맞도록 한다.
    us_data = {s_.upper(): _USQ[s_.upper()] for s_ in us_syms if s_.upper() in _USQ}
    _rest = [s_ for s_ in us_syms if s_.upper() not in us_data]
    if _rest:
        us_data.update(fmp_quotes(_rest, fmp_key))

    # FMP에서 누락됐거나 값이 빈 미국 종목 → Twelve Data 2차 폴백
    # (가격·전일종가·등락률·거래량 보강. 시가총액은 무료 미제공이라 그 칸만 '—'.)
    def _is_blank(dd):
        return (not dd) or (dd.get("c") in (None, "—") and dd.get("pc") in (None, "—"))
    if us_syms:
        td_key = os.environ.get("TWELVEDATA_API_KEY", "").strip()
        need = sorted({s.upper() for s in us_syms if _is_blank(us_data.get(s.upper()))})
        if need and td_key:
            print(f"[td] FMP 누락 {len(need)}종목 → Twelve Data 폴백: {', '.join(need)}")
            for i, sym in enumerate(need):
                if i:
                    time.sleep(1)  # 무료 8req/분 → 호출 간격
                td = twelvedata_quote(sym, td_key)
                if td and not _is_blank(td):
                    us_data[sym] = td
                    print(f"[td] {sym} 보강 성공(시가총액 제외)")
        elif need and not td_key:
            sys.stderr.write("[td] TWELVEDATA_API_KEY 없음 — 폴백 불가(워크플로 env 확인)\n")
        # Twelve Data 이후에도 빈 종목 → 야후 차트 3차 폴백
        rem = sorted({s.upper() for s in us_syms if _is_blank(us_data.get(s.upper()))})
        if rem:
            print(f"[yh] 잔여 {len(rem)}종목 → 야후 차트 3차 폴백: {', '.join(rem)}")
            for sym in rem:
                yq = yahoo_stock_fallback(sym)
                if yq and not _is_blank(yq):
                    us_data[sym] = yq
                    print(f"[yh] {sym} 보강 성공(시가총액 제외)")
        # 세 소스 모두 실패해 빈 표가 될 종목 경고(아침에 바로 눈에 띄게)
        still = sorted({s.upper() for s in us_syms if _is_blank(us_data.get(s.upper()))})
        if still:
            sys.stderr.write(f"[stock][경고] FMP·TwelveData 모두 실패 → 빈 표: {', '.join(still)}\n")

    kr_cache = {}
    def repl(m):
        market = (m.group(1) or "").strip().lower()
        ident  = (m.group(2) or "").strip()
        name   = (m.group(3) or "").strip()
        if market == "us":
            d = us_data.get(ident.upper())
        elif market == "kr":
            if ident not in kr_cache:
                kr_cache[ident] = kis_stock(ident, token, key, sec) or yahoo_kr_stock_fallback(ident)
            d = kr_cache[ident]
        else:
            d = None
        return std_stock_table(name, ident, d)
    return re.sub(pat, repl, body)


def inject_crypto_table(body, crypto):
    """본문의 {{CRYPTO_TABLE}} 토큰을 업비트·바이낸스·김프 5열 표로 치환.
    crypto가 없으면 토큰만 제거(섹션 자동 생략). 공개 시세라 키 불필요."""
    import re as _re
    body = body or ""
    pat = r"(?:<p>\s*)?\{\{\s*CRYPTO_TABLE\s*\}\}(?:\s*</p>)?"
    if not crypto or not crypto.get("rows"):
        return _re.sub(pat, "", body)
    rows_html = []
    for r in crypto["rows"]:
        ch = r.get("chg")
        if ch and ch != "—":
            cc = _CHGCOLOR.get(r.get("dir", "flat"), "#1a1a1a")
            chg_cell = f'<span style="color:{cc};font-weight:600">{esc(ch)}</span>'
        else:
            chg_cell = "—"
        pr = r.get("prem")
        if pr:
            pc = _CHGCOLOR.get(r.get("prem_dir", "flat"), "#1a1a1a")
            prem_cell = f'<span style="color:{pc};font-weight:700">{esc(pr)}</span>'
        else:
            prem_cell = "—"
        rows_html.append(
            "<tr>"
            f'<td><strong>{esc(r.get("sym",""))}</strong> {esc(r.get("name",""))}</td>'
            f'<td>{esc(r.get("krw","—"))}</td>'
            f'<td>{chg_cell}</td>'
            f'<td>{esc(r.get("binance","—"))}</td>'
            f'<td>{prem_cell}</td>'
            "</tr>")
    fx = crypto.get("usdkrw")
    fxnote = (f"기준환율 USD/KRW ₩{float(fx):,.2f}"
              + (f"({crypto.get('fx_src')})" if crypto.get("fx_src") else "") + " · " if fx else "")
    table = (
        '<div class="src-cat">암호화폐 시세 · 김치 프리미엄</div>'
        '<table class="grid"><thead><tr>'
        '<th>코인</th><th>업비트(₩)</th><th>24h</th><th>바이낸스($)</th><th>김프</th>'
        '</tr></thead><tbody>' + "".join(rows_html) + '</tbody></table>'
        f'<p class="small">{fxnote}김프(김치 프리미엄)=업비트 원화가가 '
        '\u2018바이낸스 USDT가\u00d7기준환율\u2019 대비 얼마나 비싼지(테더는 기준환율 대비). '
        '(+)=국내 프리미엄(빨강)\u00b7(\u2212)=역프리미엄(파랑). '
        '출처: 업비트\u00b7바이낸스\u00b7Twelve Data, 작성시점 공개 시세.</p>')
    return _re.sub(pat, table, body)



# ----------------------------- 자동 막대 차트(인라인 SVG) -----------------------------
# 브라우저 폰트로 한글 렌더 → matplotlib/폰트파일 의존 없음. 텍스트는 코드가 직접 써서 오타 통제.
# 관례: 지수 일간 등락률=세로 막대, 종목/코인 순위=가로 막대(KRX 등락률 상하위 방식).
_CH_FONT = "font-family:'Noto Sans KR','Malgun Gothic','Apple SD Gothic Neo',sans-serif"
def _ch_esc(x):
    return str(x).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
def _ch_col(d):
    return {"up": "#C0392B", "down": "#1B5E9B"}.get(d, "#6b6b6b")

def _parse_pct(s):
    if s is None:
        return None
    t = str(s).replace("%", "").replace("\u2212", "-").replace("+", "").replace(",", "").strip()
    if not t or t in ("\u2014", "-"):
        return None
    try:
        v = float(t)
    except Exception:
        return None
    return (v, "up" if v > 0 else ("down" if v < 0 else "flat"))

def svg_bar_v(title, sub, data, note=""):
    """세로 막대(지수 등락률 비교). data=[(label,pct,dir)]"""
    W, H = 660, 368; padL, padR, padT, padB = 46, 24, 80, 60
    plotW, plotH = W - padL - padR, H - padT - padB
    vals = [d[1] for d in data]
    vmax = max(vals + [0.0]); vmin = min(vals + [0.0]); span = (vmax - vmin) or 1.0
    vmax += span * 0.20; vmin -= (span * 0.20 if vmin < 0 else 0.0); span = (vmax - vmin) or 1.0
    def y(v): return padT + plotH * (vmax - v) / span
    zeroY = y(0.0); n = len(data); slot = plotW / n; bw = min(slot * 0.46, 58)
    p = [f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" role="img" '
         f'style="width:100%;height:auto;max-width:660px;display:block;margin:0 auto;{_CH_FONT}">']
    p.append(f'<rect width="{W}" height="{H}" fill="#ffffff"/>')
    p.append(f'<text x="{padL-8}" y="30" font-size="19" font-weight="700" fill="#16335C">{_ch_esc(title)}</text>')
    p.append(f'<rect x="{padL-8}" y="39" width="160" height="3" fill="#C9A654"/>')
    if sub: p.append(f'<text x="{padL-8}" y="58" font-size="12" fill="#5b5b5b">{_ch_esc(sub)}</text>')
    p.append(f'<line x1="{padL}" y1="{zeroY:.1f}" x2="{W-padR}" y2="{zeroY:.1f}" stroke="#cccccc" stroke-width="1"/>')
    for i, (lab, v, d) in enumerate(data):
        cx = padL + slot * i + slot / 2; c = _ch_col(d); yv = y(v)
        top = min(yv, zeroY); h = max(abs(yv - zeroY), 1)
        p.append(f'<rect x="{cx-bw/2:.1f}" y="{top:.1f}" width="{bw:.1f}" height="{h:.1f}" rx="2.5" fill="{c}"/>')
        sign = "+" if v > 0 else ("\u2212" if v < 0 else "")
        vy = (top - 7) if v >= 0 else (yv + 17)
        p.append(f'<text x="{cx:.1f}" y="{vy:.1f}" font-size="13" font-weight="700" fill="{c}" text-anchor="middle">{sign}{abs(v):.2f}%</text>')
        p.append(f'<text x="{cx:.1f}" y="{H-padB+24:.1f}" font-size="12.5" fill="#333333" text-anchor="middle">{_ch_esc(lab)}</text>')
    p.append(f'<text x="{padL-8}" y="{H-12}" font-size="10" font-weight="700" fill="#C9A654">INVEST STORY</text>')
    if note: p.append(f'<text x="{W-padR}" y="{H-12}" font-size="9.5" fill="#9a9a9a" text-anchor="end">{_ch_esc(note)}</text>')
    p.append('</svg>'); return "".join(p)

def svg_bar_h(title, sub, data, note="", decimals=1):
    """가로 막대(종목/코인 등락·김프 순위). data=[(label,value,dir)]"""
    W = 660; rowH = 36; padT = 82; padB = 46; padL = 176; padR = 76
    H = padT + rowH * len(data) + padB; barMaxW = W - padL - padR
    vmax = max([abs(d[1]) for d in data] + [0.001])
    p = [f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" role="img" '
         f'style="width:100%;height:auto;max-width:660px;display:block;margin:0 auto;{_CH_FONT}">']
    p.append(f'<rect width="{W}" height="{H}" fill="#ffffff"/>')
    p.append(f'<text x="{padL-24}" y="32" font-size="19" font-weight="700" fill="#16335C">{_ch_esc(title)}</text>')
    p.append(f'<rect x="{padL-24}" y="41" width="160" height="3" fill="#C9A654"/>')
    if sub: p.append(f'<text x="{padL-24}" y="60" font-size="12" fill="#5b5b5b">{_ch_esc(sub)}</text>')
    for i, (lab, v, d) in enumerate(data):
        cy = padT + rowH * i; c = _ch_col(d); bw = barMaxW * abs(v) / vmax
        p.append(f'<text x="{padL-12}" y="{cy+rowH/2+4:.1f}" font-size="12.5" fill="#333333" text-anchor="end">{_ch_esc(lab)}</text>')
        p.append(f'<rect x="{padL}" y="{cy+7:.1f}" width="{max(bw,1):.1f}" height="{rowH-16}" rx="2.5" fill="{c}"/>')
        sign = "+" if v > 0 else ("\u2212" if v < 0 else "")
        p.append(f'<text x="{padL+bw+9:.1f}" y="{cy+rowH/2+4:.1f}" font-size="12.5" font-weight="700" fill="{c}">{sign}{abs(v):.{decimals}f}%</text>')
    p.append(f'<text x="{padL-24}" y="{H-12}" font-size="10" font-weight="700" fill="#C9A654">INVEST STORY</text>')
    if note: p.append(f'<text x="{W-padR}" y="{H-12}" font-size="9.5" fill="#9a9a9a" text-anchor="end">{_ch_esc(note)}</text>')
    p.append('</svg>'); return "".join(p)



# ----------------------------- 김치 프리미엄 히스토리(90일 누적) -----------------------------
_KIMCHI_COLORS = [("USDT", "#6B7785"), ("BTC", "#C9A654"), ("ETH", "#16335C"), ("XRP", "#7fb0e8")]

def _load_kimchi_history():
    """data/kimchi_history.json 로드. 없으면 []."""
    try:
        with open(KIMCHI_HISTORY, encoding="utf-8") as f:
            h = json.load(f)
        return h if isinstance(h, list) else []
    except Exception:
        return []

def update_kimchi_history(crypto, mode):
    """이번 발행분 김프를 히스토리에 추가(같은 날짜·모드는 교체), 90일 초과분 앞쪽 절삭 후 저장."""
    try:
        if not crypto or not crypto.get("rows"):
            return _load_kimchi_history()
        prem = {}
        for r in crypto["rows"]:
            s = str(r.get("sym", "")).strip()
            m = re.search(r"([+\-\u2212]?\d+(?:\.\d+)?)\s*%", str(r.get("prem", "")))
            if s and m:
                prem[s] = float(m.group(1).replace("\u2212", "-"))
        if not prem:
            return _load_kimchi_history()
        today = datetime.now(KST).strftime("%Y-%m-%d")
        hist = [e for e in _load_kimchi_history()
                if not (e.get("date") == today and e.get("mode") == mode)]
        hist.append({"date": today, "mode": mode, "prem": prem})
        hist.sort(key=lambda e: (e.get("date", ""), 0 if e.get("mode") == "open" else 1))
        cutoff = (datetime.now(KST) - timedelta(days=90)).strftime("%Y-%m-%d")
        hist = [e for e in hist if e.get("date", "") >= cutoff]
        os.makedirs(os.path.dirname(KIMCHI_HISTORY), exist_ok=True)
        with open(KIMCHI_HISTORY, "w", encoding="utf-8") as f:
            json.dump(hist, f, ensure_ascii=False, indent=1)
        print(f"[daily_news] 김프 히스토리 갱신: {len(hist)}건 (90일 롤링)")
        return hist
    except Exception as e:
        sys.stderr.write(f"[kimchi] 히스토리 갱신 경고(무시): {e}\n")
        return _load_kimchi_history()

# ──────────────────────────────────────────────────────────────────
# 원·달러 레벨 맥락 (사고#37, 2026-10-13 신설)
# 배경: 10/13 개장호가 1,334.5원(+0.4, +0.03%)을 "고환율 부담 — 원화 약세 지속"으로
#   적고 증시 리스크 요인 ③번으로 올렸다. 실제로는 8/19~10/13 범위
#   1,333.7~1,397.8원의 사실상 최하단, 두 달간 63원(-4.5%) 내린 '원화 강세' 흐름이었다.
#   원인은 AI에게 넘기는 데이터가 '오늘 값'과 '전일 대비' 둘뿐이라 레벨 판단 재료가
#   아예 없었던 것. 10월 발행분을 전수 대조하니 일간 부호가 +면 무조건 '약세',
#   -면 무조건 '강세'로 100% 기계적으로 붙고 있었다.
# 대응: 발행분마다 환율을 히스토리에 쌓고, 60거래일 범위 내 위치와 20거래일 변화율을
#   프롬프트에 함께 넘긴다. 레벨을 판단할 재료를 주는 것이 1차 방어고,
#   verify_fx_narrative()의 경고가 2차 방어다(비차단 — 미발행을 만들지 않는다).
# ──────────────────────────────────────────────────────────────────

def _load_fx_history():
    """data/fx_history.json 로드. 없으면 []."""
    try:
        with open(FX_HISTORY, encoding="utf-8") as f:
            h = json.load(f)
        return h if isinstance(h, list) else []
    except Exception:
        return []


def update_fx_history(items, mode):
    """이번 발행분 USD/KRW를 히스토리에 추가(같은 날짜·모드는 교체), 180일 롤링."""
    try:
        it = (items or {}).get("USD/KRW") or {}
        v = _g_num(it.get("value"))
        if v is None or v <= 0:
            return _load_fx_history()
        today = datetime.now(KST).strftime("%Y-%m-%d")
        hist = [e for e in _load_fx_history()
                if not (e.get("date") == today and e.get("mode") == mode)]
        hist.append({"date": today, "mode": mode, "value": round(v, 2)})
        hist.sort(key=lambda e: (e.get("date", ""), 0 if e.get("mode") == "open" else 1))
        cutoff = (datetime.now(KST) - timedelta(days=180)).strftime("%Y-%m-%d")
        hist = [e for e in hist if e.get("date", "") >= cutoff]
        os.makedirs(os.path.dirname(FX_HISTORY), exist_ok=True)
        with open(FX_HISTORY, "w", encoding="utf-8") as f:
            json.dump(hist, f, ensure_ascii=False, indent=1)
        print(f"[daily_news] 환율 히스토리 갱신: {len(hist)}건 (180일 롤링)")
        return hist
    except Exception as e:
        sys.stderr.write(f"[fx] 히스토리 갱신 경고(무시): {e}\n")
        return _load_fx_history()


FX_BAND_LOW = 25.0     # 60거래일 범위에서 이 백분위 이하면 '하단권'
FX_BAND_HIGH = 75.0    # 이 백분위 이상이면 '상단권'
FX_FLAT_PCT = 0.10     # 일간 등락률이 이 미만(%)이면 '보합' — 약세/강세 단정 금지
FX_TREND_PCT = 0.30    # 20거래일 변화율이 이 이상이면 추세 방향이 섰다고 본다


def fx_context(hist=None, items=None):
    """원·달러 레벨을 '추세 안에서' 읽을 재료를 만든다.

    일간 등락 부호 하나로 고환율/저환율을 판정하는 사고#37을 막기 위한 것이다.
    반환: dict(cur, band, pct60, lo60, hi60, lo20, hi20, chg5, chg20, days, line)
          또는 재료가 모자라면 None(그 경우 호출자는 기존 동작 그대로).
    """
    try:
        hist = _load_fx_history() if hist is None else hist
        rows = [e for e in hist if isinstance(e, dict) and _g_num(e.get("value")) is not None]
        if len(rows) < 10:
            return None
        rows.sort(key=lambda e: (e.get("date", ""), 0 if e.get("mode") == "open" else 1))
        cur = _g_num((items or {}).get("USD/KRW", {}).get("value"))
        if cur is None:
            cur = _g_num(rows[-1]["value"])
        if cur is None:
            return None

        dates = sorted({e.get("date", "") for e in rows})
        def _win(n):
            keep = set(dates[-n:])
            return [_g_num(e["value"]) for e in rows if e.get("date") in keep]
        w60, w20 = _win(60), _win(20)
        if not w60 or not w20:
            return None
        lo60, hi60 = min(w60 + [cur]), max(w60 + [cur])
        lo20, hi20 = min(w20 + [cur]), max(w20 + [cur])
        span = hi60 - lo60
        pct60 = 50.0 if span < 1e-9 else (cur - lo60) / span * 100.0

        def _back(n):
            """n거래일 전 마지막 값(없으면 None)."""
            if len(dates) <= n:
                return None
            d = dates[-(n + 1)]
            vs = [_g_num(e["value"]) for e in rows if e.get("date") == d]
            return vs[-1] if vs else None
        def _chg(n):
            b = _back(n)
            return None if not b else (cur - b) / b * 100.0
        chg5, chg20 = _chg(5), _chg(20)

        band = ("하단권" if pct60 <= FX_BAND_LOW
                else "상단권" if pct60 >= FX_BAND_HIGH else "중단권")
        n60 = min(60, len(dates))
        # 추세 방향 — 5거래일·20거래일 중 뚜렷한 쪽을 따른다(둘이 엇갈리면 '혼조').
        downs = [c for c in (chg5, chg20) if c is not None and c <= -FX_TREND_PCT]
        ups = [c for c in (chg5, chg20) if c is not None and c >= FX_TREND_PCT]
        trend = ("원화 강세 방향" if downs and not ups
                 else "원화 약세 방향" if ups and not downs
                 else "혼조" if (downs and ups) else "방향성 약함")

        parts = [f"현재 {cur:,.1f}원",
                 f"최근 {n60}거래일 범위 {lo60:,.1f}~{hi60:,.1f}원 중 "
                 f"하단에서 {pct60:.1f}% 지점({band})",
                 f"20거래일 범위 {lo20:,.1f}~{hi20:,.1f}원"]
        if chg5 is not None:
            parts.append(f"5거래일 {chg5:+.2f}%")
        if chg20 is not None:
            parts.append(f"20거래일 {chg20:+.2f}%")
        parts.append(f"추세 {trend}")
        return {"cur": cur, "band": band, "pct60": pct60, "lo60": lo60, "hi60": hi60,
                "lo20": lo20, "hi20": hi20, "chg5": chg5, "chg20": chg20,
                "trend": trend, "days": n60, "line": " · ".join(parts)}
    except Exception as e:
        sys.stderr.write(f"[fx] 레벨 맥락 계산 경고(무시): {e}\n")
        return None


# '레벨'을 주장하는 표현 — 범위 내 위치로만 참·거짓이 갈린다.
FX_LEVEL_HIGH = ("고환율", "환율 고공", "높은 환율")
FX_LEVEL_LOW = ("저환율", "낮은 환율")
FX_LEVEL_STRICT = 10.0   # 레벨 주장은 범위 하위/상위 10% 밖으로 벗어났을 때만 모순으로 본다

# '방향(추세)'을 단정하는 표현.
# 중요 — 단어만 보면 안 된다. "원화 약세는 수출주에 유리하다"(일반론),
# "원화 약세가 심화될 경우"(가정)처럼 사실 주장이 아닌 쓰임이 훨씬 많다.
# 그래서 '방향어 + 지속/이어지/계속/심화/확대'가 붙은 **단정형**만 잡고,
# 바로 뒤에 '경우/되면/하면' 같은 가정 어미가 오면 제외한다.
_FX_ASSERT_TAIL = r"\s*(?:가|이|는|을|를)?\s*(?:지속|이어지|이어가|계속|심화|확대)(?!.{0,6}(?:경우|되면|하면|진다면|한다면|수도))"
FX_TREND_UP_PAT = r"(원화 약세|원화 가치 하락|원화 값 하락|환율 상승|환율 급등|환율 오름세)" + _FX_ASSERT_TAIL
FX_TREND_DOWN_PAT = r"(원화 강세|원화 가치 상승|원화 값 상승|환율 하락|환율 급락|환율 내림세)" + _FX_ASSERT_TAIL

# 가정·시나리오 절은 사실 주장이 아니다. "원화 약세 지속 시 외국인 매도",
# "하락 시나리오: 고환율·고금리 장기화" 같은 문장까지 잡으면 경고가 쓸모없어진다.
FX_COND_MARKERS = ("시나리오", "경우", " 시 ", " 시,", " 시:", "하면", "되면",
                   "다면", "가정", "가령", "전환되면", "라면")
_FX_CLAUSE_SPLIT = re.compile(
    r"(?:[.!?。]\s+|\n+|\s*[①②③④⑤⑥⑦⑧⑨⑩]\s*|\s*[▲▼]\s*|\s+[\-\u2013\u2014]\s+)")


def _fx_plain(htmlstr):
    """검사용 평문화 — 블록 태그는 줄바꿈으로 바꿔 절 경계를 살린다."""
    t = re.sub(r"<\s*/\s*(?:p|div|td|th|tr|li|h[1-6]|section|br)\s*/?>", "\n",
               htmlstr or "", flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"[ \t]+", " ", t)


def _fx_assertive(txt):
    """가정·시나리오 절을 걷어낸 '사실 주장' 절만 돌려준다."""
    return [c for c in _FX_CLAUSE_SPLIT.split(txt)
            if c and not any(k in c for k in FX_COND_MARKERS)]



def fix_usd_eok_notation(htmlstr):
    """사고#41: '$108억'·'$1.2조' 같은 달러기호+억/조 혼용을 결정적으로 고친다.
    같은 기사에 'N×10억 달러'(= $N B를 한국식으로 쓴 값)가 따로 있으면 그 표기로 통일하고,
    없으면 '$N억' → 'N억 달러'로만 바꿔 기호 혼용을 없앤다(값 자체는 숫자 교열 단계가 판단)."""
    msgs = []
    plain = re.sub(r"<[^>]+>", "", htmlstr)
    def _num(x):
        return float(x.replace(",", ""))
    def _fmt_eok(v):
        return f"{v:,.0f}" if abs(v - round(v)) < 1e-9 else f"{v:,.1f}"
    def repl(m):
        n, unit = m.group(1), m.group(2)
        try:
            v = _num(n)
        except Exception:
            return m.group(0)
        if unit == "억":
            alt = _fmt_eok(v * 10) + "억 달러"
            if alt in plain and (_fmt_eok(v) + "억 달러") not in plain:
                msgs.append(f"'${n}억' → '{alt}'(기사 내 같은 금액 표기로 통일)")
                return alt
            msgs.append(f"'${n}억' → '{n}억 달러'(기호 혼용 제거 — 값은 교열 단계 확인)")
            return f"{n}억 달러"
        msgs.append(f"'${n}조' → '{n}조 달러'(기호 혼용 제거)")
        return f"{n}조 달러"
    pat = re.compile(r"\$\s?([\d][\d,]*(?:\.\d+)?)\s?(억|조)(?:\s*달러)?")
    parts = re.split(r"(<svg.*?</svg>|<[^>]+>)", htmlstr, flags=re.S)
    out = [p if (p.startswith("<")) else pat.sub(repl, p) for p in parts]
    return "".join(out), msgs


_AUDIT_SYS = ("당신은 경제 뉴스레터의 숫자 교열 담당 기자입니다. 문장을 다듬지 않고 숫자만 봅니다. "
              "확정 데이터와 기사 안의 다른 숫자들을 대조해 '확실히 틀린 숫자'만 골라 JSON으로만 답합니다.")

def numeric_audit_fixes(api_key, facts_text, htmlstr):
    """사고#41: 숫자 교열 AI 호출 → [{"wrong","right","context","reason"}], [notes]. 실패 시 ([], [사유])."""
    body = re.sub(r"<svg.*?</svg>|<style.*?</style>|<script.*?</script>", " ", htmlstr, flags=re.S)
    body = re.sub(r"</(p|li|h2|h3|div|tr|table)>", "\n", body)
    body = re.sub(r"<[^>]+>", "", body)
    body = re.sub(r"[ \t]+", " ", body)
    body = re.sub(r"\n\s*\n+", "\n", body).strip()
    tables = []
    for m in re.finditer(r'<div class="src-cat">([^<]*?) — 핵심 지표</div><table class="grid">(.*?)</table>', htmlstr, re.S):
        cells = re.sub(r"<[^>]+>", " ", m.group(2))
        tables.append(m.group(1).strip() + ": " + re.sub(r"\s+", " ", cells).strip())
    user = (
        "[확정 데이터 — 정답 기준]\n" + facts_text.strip() + "\n\n"
        "[종목 표(공식 시세) — 정답 기준]\n" + ("\n".join(tables) or "(없음)") + "\n\n"
        "[기사 전문]\n" + body[:60000] + "\n\n"
        "[할 일] 기사 전문에서 아래 네 가지에 해당하는 '확실히 틀린 숫자'만 찾으세요.\n"
        "1) 확정 데이터·종목 표와 다른 숫자(등락률·종가·전일종가·거래량·지수·환율). 단 '장중', '시간 외', '프리마켓'처럼 다른 시점임을 밝힌 숫자는 제외.\n"
        "2) 같은 대상(같은 회사의 같은 지표·같은 기간)의 숫자가 기사 안에서 서로 다른 경우 — 확정 데이터·표에 있으면 그 값, 없으면 해당 사건을 직접 다룬 문단(실적 문단 등)의 값을 정답으로.\n"
        "3) 단위 환산 오류 — $1B = 10억 달러, $108B = 1,080억 달러, $3.66B = 36억 6,000만 달러. '$108억'처럼 기호와 억을 섞어 10배 틀린 경우 포함.\n"
        "4) 산식 모순 — 'A가 전년 대비 X% 증가'와 '전년 B'가 맞지 않음, 전일·금일 종가와 등락률이 맞지 않음 등. 계산으로 맞는 값을 구할 수 있을 때만.\n"
        "5) 수급 금액·'○거래일 연속' 일수가 확정 수급과 다르거나 장중 집계가 확정치처럼 쓰인 경우, 유가 방향이 간밤 정산가와 반대로 쓰인 경우.\n"
        "6) [사고#43] 시장(코스피/코스닥)이나 주체(외국인/기관)를 바꿔 쓴 '○거래일 연속' 일수(예: 코스닥 외국인 8거래일인데 박스에 2거래일), 수급표의 빈칸('—')인데 확정 수급에 값이 있는 경우, 하루 등락을 '주간'으로 쓴 경우(이건 notes에), 가이던스 중앙값을 '상단/하단' 값으로 쓴 경우.\n"
        "(참고로만 notes에) 장 마감 후 발표된 실적을 그날 정규장 등락의 원인으로 쓴 시점·인과 혼동.\n"
        "고치지 말 것: 전망·시나리오의 가격 범위, 목표가, 의견, 출처로 확인 불가한 숫자, 반올림 차이(0.01%p·표기 자릿수 차이).\n"
        "확신이 없으면 fixes가 아니라 notes에 적으세요.\n\n"
        "[출력 — JSON만, 코드펜스·설명 금지]\n"
        '{"fixes":[{"wrong":"기사에 적힌 숫자 표기 그대로(예: +2.92%)","right":"바꿀 표기(예: +2.87%)",'
        '"context":"wrong 바로 앞 6~20자 기사 원문 그대로(숫자·태그 없이 글자만)","reason":"근거 한 줄"}],'
        '"notes":["확신 없는 의심 사항"]}'
    )
    try:
        raw = call_anthropic(api_key, _AUDIT_SYS, user, max_tokens=4000, max_attempts=2, use_search=False)
        raw = raw.strip()
        if raw.startswith("```"):
            raw = raw.strip("`")
            raw = raw[raw.find("{"):]
        j = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
        fixes = [f for f in (j.get("fixes") or []) if isinstance(f, dict)]
        notes = [str(n) for n in (j.get("notes") or [])]
        return fixes, notes
    except Exception as e:
        return [], [f"숫자 교열 호출/해석 실패: {e}"]


def apply_numeric_fixes(htmlstr, fixes):
    """교열 결과를 '앞 문맥이 일치하는 그 자리'에만 적용. 반환 (html, 적용 로그, 미적용 로그)."""
    done, skipped = [], []
    norm = lambda t: re.sub(r"\s+", "", t)
    for f in fixes:
        w, r_, ctx = str(f.get("wrong", "")).strip(), str(f.get("right", "")).strip(), str(f.get("context", "")).strip()
        why = str(f.get("reason", ""))[:120]
        if (not w or not r_ or w == r_ or len(w) > 40 or len(r_) > 40
                or not re.search(r"\d", w) or not re.search(r"\d", r_) or not ctx):
            skipped.append(f"형식 부적합: {w}→{r_}")
            continue
        nctx = norm(ctx)[-20:]
        hits = []
        for m in re.finditer(re.escape(w), htmlstr):
            pre = re.sub(r"<[^>]+>", "", htmlstr[max(0, m.start() - 600):m.start()])
            if nctx and norm(pre).endswith(nctx) or (nctx and nctx in norm(pre)[-60:]):
                # svg 내부(차트 라벨)는 문맥이 다르므로 제외 — 차트는 원천 데이터로 그린다
                if htmlstr.rfind("<svg", 0, m.start()) > htmlstr.rfind("</svg>", 0, m.start()):
                    continue
                hits.append(m)
        if not hits:
            skipped.append(f"문맥 불일치로 미적용: {w}→{r_} (문맥 '{ctx}')")
            continue
        for m in reversed(hits):
            htmlstr = htmlstr[:m.start()] + r_ + htmlstr[m.end():]
        done.append(f"{w} → {r_} ×{len(hits)} ({why})")
    return htmlstr, done, skipped


def fix_stock_pct_consistency(htmlstr):
    """사고#40: 종목 표의 '금일 종가 $X (±Y%)'를 기준으로, 본문에서 같은 가격 $X 바로 뒤에 붙은
    다른 등락률을 표 값으로 교정한다(가격이 같은데 등락률만 다른 경우만 → 오교정 위험 낮음).
    또 '$123억'처럼 달러 기호와 억·조 단위를 섞은 표기를 찾아 경고한다. 반환: (html, [메시지])"""
    msgs = []
    try:
        pairs = re.findall(r'<td>금일 종가</td><td>(\$[\d,]+\.\d{2}) <span[^>]*>\(([+\-−]?[\d.]+%)\)</span>', htmlstr)
        for price, pct in pairs:
            pat = re.compile(r'(' + re.escape(price) + r'(?:</span>)?\s*\(<span class="(?:up|down)">)([+\-−]?[\d.]+%)(</span>)')
            def _r(m):
                if m.group(2).replace("−", "-") != pct.replace("−", "-"):
                    msgs.append(f"{price} 등락률 {m.group(2)} → {pct}(종목 표 기준) 교정")
                    return m.group(1) + pct + m.group(3)
                return m.group(0)
            htmlstr = pat.sub(_r, htmlstr)
        for m in re.finditer(r'\$\s?[\d,.]+\s?(?:</span>)?\s?(억|조)', re.sub(r'<svg.*?</svg>', '', htmlstr, flags=re.S)):
            msgs.append(f"(경고) 달러 기호와 '{m.group(1)}' 단위 혼용: '{m.group(0)}' — 1,000억 달러 식으로 표기해야 함")
    except Exception as e:
        msgs.append(f"(경고) 수치 일관성 점검 오류: {e}")
    return htmlstr, msgs


def verify_outlook_blocks(htmlstr):
    """사고#39: 모든 섹션에 '현재·전망·트리거' 박스가 있는지 점검.
    섹션(<section class="sec">) 단위로 잘라 div.outlook 안에 ol-now 1개 + 시나리오 li 2개 이상 + trg 2개 이상인지 본다.
    반환: (ok, [문제 섹션 메시지])"""
    try:
        body = htmlstr
        parts = re.split(r'<section class="sec"', body)
        issues = []
        for chunk in parts[1:]:
            hm = re.search(r'<h2[^>]*>(.*?)</h2>', chunk, re.S)
            name = re.sub(r'<[^>]+>', '', hm.group(1)).strip() if hm else "(제목 없음)"
            boxes = re.findall(r'<div class="outlook">(.*?)</ul>\s*</div>', chunk, re.S)
            good = [b for b in boxes if 'ol-now' in b and len(re.findall(r'<li', b)) >= 2
                    and len(re.findall(r'class="trg"', b)) >= 2]
            if not good:
                issues.append(f"'{name}' 섹션에 현재·전망·트리거 박스 없음/불완전")
        return (not issues), issues
    except Exception as e:
        return True, [f"(경고) outlook 점검 오류: {e}"]


def verify_fx_narrative(htmlstr, items, fxc=None):
    """환율 서술이 '레벨'·'추세' 사실과 어긋나는지 점검한다(사고#37).

    두 종류의 주장을 각각 다른 기준으로 본다.
      · 레벨 주장('고환율'·'저환율') → 60거래일 범위 안에서의 위치로 판정
      · 추세 주장('원화 약세'·'환율 하락') → 5·20거래일 변화율로 판정
    10/13 사례는 두 가지를 동시에 틀렸다(하단권인데 '고환율', 5거래일 -1.17%인데 '약세 지속').

    **비차단**이다. ok=False여도 발행을 막지 않고 경고만 남긴다. 사고#34·#35에서
    과한 게이트가 '맞는 기사'를 미발행시킨 전례가 있어, 여기서는 알리는 데까지만 한다.
    표현을 넓게 잡아 '약세 우려가 진정됐다' 같은 문장도 걸릴 수 있으나,
    경고일 뿐이므로 놓치는 것보다 낫다고 본다.
    """
    issues = []
    fxc = fx_context(items=items) if fxc is None else fxc
    if not fxc:
        return True, ["(경고) 환율 히스토리가 부족해 환율 서술 점검 생략"]
    txt = _fx_plain(htmlstr)
    facts = _fx_assertive(txt)
    rng = (f"{fxc['cur']:,.1f}원은 최근 {fxc['days']}거래일 범위 "
           f"{fxc['lo60']:,.1f}~{fxc['hi60']:,.1f}원의 하단 {fxc['pct60']:.1f}% 지점"
           f"({fxc['band']})")
    c5 = "—" if fxc.get("chg5") is None else f"{fxc['chg5']:+.2f}%"
    c20 = "—" if fxc.get("chg20") is None else f"{fxc['chg20']:+.2f}%"

    # ① 레벨 주장 ↔ 범위 내 위치 (하위/상위 10% 밖일 때만 — 절대 레벨로는 1,380원도
    #    '고환율'이라 부를 수 있으므로, 명백한 최저·최고권에서만 모순으로 본다)
    hi_w = sorted({w for c in facts for w in FX_LEVEL_HIGH if w in c})
    lo_w = sorted({w for c in facts for w in FX_LEVEL_LOW if w in c})
    if hi_w and fxc["pct60"] <= FX_LEVEL_STRICT:
        issues.append(f"레벨 서술 모순: 본문이 '{', '.join(hi_w)}'라고 썼으나 {rng}입니다")
    if lo_w and fxc["pct60"] >= 100.0 - FX_LEVEL_STRICT:
        issues.append(f"레벨 서술 모순: 본문이 '{', '.join(lo_w)}'라고 썼으나 {rng}입니다")

    # ② 추세 단정 ↔ 5·20거래일 변화율
    up_w = sorted({m.group(0).strip() for c in facts for m in re.finditer(FX_TREND_UP_PAT, c)})
    dn_w = sorted({m.group(0).strip() for c in facts for m in re.finditer(FX_TREND_DOWN_PAT, c)})
    if up_w and fxc.get("trend") == "원화 강세 방향":
        issues.append(f"추세 서술 모순: 본문이 '{', '.join(up_w)}'라고 단정했으나 "
                      f"5거래일 {c5}, 20거래일 {c20}로 원화 강세 방향입니다")
    if dn_w and fxc.get("trend") == "원화 약세 방향":
        issues.append(f"추세 서술 모순: 본문이 '{', '.join(dn_w)}'라고 단정했으나 "
                      f"5거래일 {c5}, 20거래일 {c20}로 원화 약세 방향입니다")

    # ③ 사실상 보합인데 방향을 단정 — 경고까지만
    it = (items or {}).get("USD/KRW") or {}
    dchg = _g_num(it.get("change"))
    if dchg is not None and fxc["cur"]:
        dpct = abs(dchg) / fxc["cur"] * 100.0
        if dpct < FX_FLAT_PCT and (up_w or dn_w):
            issues.append(f"(경고) 일간 변동 {dchg:+.1f}원({dpct:.3f}%)은 보합 수준인데 "
                          f"본문이 '{', '.join(up_w + dn_w)}'로 방향을 단정했습니다")
    return (not [i for i in issues if not i.startswith("(경고)")]), issues


def svg_line_kimchi(hist):
    """코인별 김치 프리미엄 추이 선 그래프(최근 90일). 데이터 2건 미만이면 None."""
    hist = [e for e in (hist or []) if e.get("prem")]
    if len(hist) < 2:
        return None
    import datetime as _d
    def _x_of(e):
        d = _d.datetime.strptime(e["date"], "%Y-%m-%d")
        return d.toordinal() + (0.38 if e.get("mode") == "open" else 0.65)
    xs = [_x_of(e) for e in hist]
    x0, x1 = min(xs), max(xs)
    if x1 - x0 < 1e-9:
        x1 = x0 + 1.0
    vals = [v for e in hist for v in e["prem"].values()]
    vmax = max(vals + [0.0]) + 0.4
    vmin = min(vals + [0.0]) - 0.4
    span = (vmax - vmin) or 1.0
    W, H = 660, 350
    padL, padR, padT, padB = 56, 24, 96, 46
    plotW, plotH = W - padL - padR, H - padT - padB
    def X(x): return padL + plotW * (x - x0) / (x1 - x0)
    def Y(v): return padT + plotH * (vmax - v) / span
    p = [f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" role="img" '
         f'style="width:100%;height:auto;max-width:{W}px;display:block;margin:0 auto;{_CH_FONT}">',
         f'<rect width="{W}" height="{H}" fill="#ffffff"/>',
         f'<text x="{padL-32}" y="30" font-size="19" font-weight="700" fill="#16335C">암호화폐 김치 프리미엄 추이</text>',
         f'<rect x="{padL-32}" y="39" width="160" height="3" fill="#C9A654"/>',
         f'<text x="{padL-32}" y="58" font-size="12" fill="#5b5b5b">자체 집계 · (\u2212)=역프리미엄 · 최근 90일 롤링</text>']
    # 범례(최신값 포함)
    last = hist[-1]["prem"]
    lx = padL - 32
    for sym, col in _KIMCHI_COLORS:
        if not any(sym in e["prem"] for e in hist):
            continue
        lv = last.get(sym)
        lab = f"{sym} {('+' if (lv or 0) > 0 else '')}{lv:.1f}%" if lv is not None else sym
        p.append(f'<rect x="{lx}" y="70" width="10" height="10" rx="2" fill="{col}"/>')
        p.append(f'<text x="{lx+15}" y="79" font-size="11.5" font-weight="700" fill="#333333">{lab}</text>')
        lx += 15 + 9 * len(lab) + 18
    # y 격자·라벨
    step = 1.0 if span > 2.4 else 0.5
    v = (int(vmin / step)) * step
    while v <= vmax:
        yy = Y(v)
        if padT - 4 <= yy <= H - padB + 4:
            if abs(v) > 1e-9:
                p.append(f'<line x1="{padL}" y1="{yy:.1f}" x2="{W-padR}" y2="{yy:.1f}" stroke="#ececec"/>')
            else:
                p.append(f'<line x1="{padL}" y1="{yy:.1f}" x2="{W-padR}" y2="{yy:.1f}" stroke="#999999" stroke-dasharray="5 4"/>')
            p.append(f'<text x="{padL-8}" y="{yy+4:.1f}" font-size="10.5" fill="#8a8a8a" text-anchor="end">{("+" if v>0 else "")}{v:.1f}%</text>')
        v += step
    # x 라벨(최대 6개 날짜)
    seen = []
    for e in hist:
        if e["date"] not in seen:
            seen.append(e["date"])
    stepn = max(1, (len(seen) + 5) // 6)
    _lab = seen[::stepn]
    if seen and seen[-1] not in _lab:
        _lab.append(seen[-1])
    _px = []
    for d in _lab:
        xx = X(_d.datetime.strptime(d, "%Y-%m-%d").toordinal() + 0.5)
        if d != seen[-1] and any(abs(xx - q) < 44 for q in _px):
            continue   # 사고#39: 라벨 겹침 방지(최신 날짜는 항상 표시)
        _px.append(xx)
        if padL <= xx <= W - padR + 12:
            p.append(f'<text x="{xx:.1f}" y="{H-padB+22:.1f}" font-size="10.5" fill="#666666" text-anchor="middle">{d[5:].replace("-","/")}</text>')
    # 코인별 선 — 사고#39: 7일 넘는 수집 공백은 선을 이어 그리지 않는다(가짜 추세 방지)
    gaps = []
    for a, b in zip(hist, hist[1:]):
        if _x_of(b) - _x_of(a) > 7:
            gaps.append((a["date"], b["date"]))
    for sym, col in _KIMCHI_COLORS:
        es = [e for e in hist if sym in e["prem"]]
        if not es:
            continue
        segs, cur = [], [es[0]]
        for a, b in zip(es, es[1:]):
            if _x_of(b) - _x_of(a) > 7:
                segs.append(cur); cur = [b]
            else:
                cur.append(b)
        segs.append(cur)
        for sg in segs:
            pts = [(X(_x_of(e)), Y(e["prem"][sym])) for e in sg]
            if len(pts) >= 2:
                path = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
                p.append(f'<polyline points="{path}" fill="none" stroke="{col}" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>')
        lx_, ly_ = X(_x_of(es[-1])), Y(es[-1]["prem"][sym])
        p.append(f'<circle cx="{lx_:.1f}" cy="{ly_:.1f}" r="3.2" fill="{col}"/>')
    if gaps:
        g0, g1 = gaps[-1]
        p.append(f'<text x="{W-padR}" y="58" font-size="11" fill="#8a8a8a" text-anchor="end">'
                 f'{g0[5:].replace("-","/")}~{g1[5:].replace("-","/")} 수집 누락 구간은 선을 끊어 표시</text>')
    p.append(f'<text x="{padL-32}" y="{H-10}" font-size="10" font-weight="700" fill="#C9A654">INVEST STORY</text>')
    p.append(f'<text x="{W-padR}" y="{H-10}" font-size="9.5" fill="#9a9a9a" text-anchor="end">출처: 업비트·바이낸스 자체 집계</text>')
    p.append('</svg>')
    return "".join(p)


def _chart_fig(svg, cap):
    return ('<figure style="margin:24px 0">' + svg +
            '<figcaption style="margin-top:8px;font-size:12.5px;color:#6b6b6b;'
            'text-align:center;line-height:1.5">' + _ch_esc(cap) + '</figcaption></figure>')

def inject_charts(body, mode, items, rank_up=None, rank_dn=None, vol=None, us_movers=None, crypto=None):
    """본문에 자동 막대 차트(주요 지수 등락률 + 종목/코인)를 삽입. 실패 시 원본 유지(비치명)."""
    try:
        top_figs, end_figs = [], []
        # 차트1: 주요 지수 등락률(세로)
        d1 = []
        for nm in ("KOSPI", "KOSDAQ", "S&P 500", "나스닥", "다우존스", "러셀 2000"):
            it = (items or {}).get(nm)
            if not it:
                continue
            pr = _parse_pct(it.get("change"))
            if pr:
                d1.append((nm, pr[0], pr[1]))
        if len(d1) >= 2:
            top_figs.append(_chart_fig(
                svg_bar_v("주요 지수 등락률", ("개장" if mode == "open" else "마감") + " 브리핑 · 전일 대비", d1, "출처: 지수 데이터"),
                "그림. 주요 지수 일간 등락률(막대) — 상승=빨강/하락=파랑."))
        # 차트2: 종목/코인(가로) — close: 등락상위 / open: 미국주목 / 폴백: 코인 김프
        d2 = []; t2 = ""; s2 = ""; dec = 1
        if mode == "close" and rank_up:
            for r in rank_up[:5]:
                pr = _parse_pct(r.get("ctrt")); nm = r.get("name", "")
                if nm and pr:
                    d2.append((nm[:12], pr[0], pr[1]))
            t2, s2, dec = "등락률 상위 종목", "당일 상승률 상위(시총 100위 이내)", 2
        if not d2 and us_movers:
            for r in us_movers[:5]:
                pr = _parse_pct(r.get("chg"))
                nm = (str(r.get("symbol", "")) + " " + str(r.get("name", ""))).strip()
                if nm and pr:
                    d2.append((nm[:16], pr[0], pr[1]))
            t2, s2, dec = "간밤 미국 주목 종목", "거래대금 상위 · 등락률", 2
        # (변경 2026-07-03) 김프는 일간 막대 대신 아래 '추이 선 그래프'로 상시 표시
        if len(d2) >= 2:
            end_figs.append(_chart_fig(svg_bar_h(t2, s2, d2, "출처: 거래소 데이터", decimals=dec), f"그림. {t2}(막대)."))
        if crypto and crypto.get("rows"):
            _ksvg = svg_line_kimchi(_load_kimchi_history())
            if _ksvg:
                end_figs.append(_chart_fig(_ksvg, "그림. 암호화폐 김치 프리미엄 추이(선) — 코인별 색상, 최근 90일 자체 집계."))
        if not top_figs and not end_figs:
            return body
        out = body
        if top_figs:
            m = re.search(r'(<p class="lead-para">.*?</p>)', out, re.S)
            if m:
                out = out[:m.end()] + "\n" + "".join(top_figs) + out[m.end():]
            else:
                out = "".join(top_figs) + out
        if end_figs:
            out = out + "\n" + "".join(end_figs)
        return out
    except Exception as e:
        sys.stderr.write(f"[charts] 자동 차트 삽입 경고(무시): {e}\n")
        return body



# ----------------------------- 섹션 요약 카드(인라인 SVG) -----------------------------
def _wrap_ko(text, maxchars):
    out, cur = [], ""
    for w in str(text).split(" "):
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= maxchars:
            cur += " " + w
        else:
            out.append(cur); cur = w
        while len(cur) > maxchars:
            out.append(cur[:maxchars]); cur = cur[maxchars:]
    if cur:
        out.append(cur)
    return out[:4]

def svg_summary_card(eyebrow, text, tone="neutral"):
    """섹션 핵심을 한눈에 보여주는 요약 카드(SVG). 글자는 브라우저 폰트로 렌더."""
    stripe = {"up": "#C0392B", "down": "#1B5E9B"}.get(tone, "#C9A654")
    W = 660; padX = 28; lineH = 24; maxchars = 33
    lines = _wrap_ko(text, maxchars) or [""]
    body_top = 50
    H = body_top + len(lines) * lineH + 18
    p = [f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" role="img" '
         f'aria-label="{_ch_esc(eyebrow)} 핵심 요약" '
         f'style="width:100%;height:auto;max-width:660px;display:block;margin:0 auto;{_CH_FONT}">']
    p.append(f'<rect x="1.5" y="1.5" width="{W-3}" height="{H-3}" rx="12" fill="#faf9f7" stroke="#ece7dc"/>')
    p.append(f'<rect x="1.5" y="1.5" width="6" height="{H-3}" rx="3" fill="{stripe}"/>')
    p.append(f'<text x="{padX}" y="31" font-size="12.5" font-weight="700" fill="{stripe}">{_ch_esc(eyebrow)} · 핵심 요약</text>')
    for i, ln in enumerate(lines):
        p.append(f'<text x="{padX}" y="{body_top+16+i*lineH}" font-size="15" fill="#1f2a44">{_ch_esc(ln)}</text>')
    p.append('</svg>')
    return "".join(p)

def inject_section_cards(body):
    """각 섹션의 마무리 문장(.takeaway)을 섹션별 '요약 카드' 이미지로 변환(섹션당 1장). 비치명."""
    try:
        def repl(m):
            text = re.sub(r'<[^>]+>', '', m.group(1)).strip()
            if not text:
                return m.group(0)
            pre = body[:m.start()]
            hm = re.findall(r'<h2[^>]*>(.*?)</h2>', pre, re.S)
            eyebrow = re.sub(r'<[^>]+>', '', hm[-1]).strip()[:22] if hm else "이 섹션"
            card = svg_summary_card(eyebrow, text)
            return f'<figure style="margin:18px 0">{card}</figure>'
        return re.sub(r'<p class="takeaway">(.*?)</p>', repl, body, flags=re.S)
    except Exception as e:
        sys.stderr.write(f"[cards] 섹션 요약 카드 경고(무시): {e}\n")
        return body


# ----------------------------- Claude API 작성 -----------------------------
ANTHROPIC_MODEL = "claude-sonnet-4-6"

AI_CLASSES = (
    "사용 가능한 HTML 클래스(이 클래스들만 사용):\n"
    " - <p class=\"lead-para\">…</p> : 첫 리드 문단\n"
    " - <section class=\"sec\"><div class=\"eyebrow\">SECTION</div><h2>제목</h2></section> : 섹션 헤더(섹션마다 본문 <p>가 뒤따름)\n"
    " - <div class=\"src-cat\">소제목</div> : 표/블록 위 작은 소제목\n"
    " - <table class=\"grid\"><thead><tr><th>…</th></tr></thead><tbody><tr><td>…</td></tr></tbody></table> : 데이터 표\n"
    " - 등락은 <span class=\"up\">+1.2%</span> / <span class=\"down\">-0.8%</span> (한국식: 상승=빨강 up, 하락=파랑 down)\n"
    " - <span class=\"key\">핵심 구절</span> : 꼭 읽혀야 할 핵심 키워드·사건명·핵심 수치 구절에 골드 밑줄 강조. 한 문단에 1~3개까지 적극적으로(단, 한 문단을 통째로 칠하는 남발은 금지).\n"
    " - <span class=\"num\">8,203.84</span> : 본문 속 중요한 '절대 수치'(지수 레벨·금액·종목수 등)를 세리프로 환기. 등락률(%)에는 쓰지 말 것 — 그건 up/down.\n"
    " - <p class=\"takeaway\">섹션 핵심 한 줄</p> : 섹션마다 가장 중요한 결론 1문장을 콜아웃 박스로(섹션당 최대 1개, 보통 섹션 끝에).\n"
    " - 현재·전망·트리거 박스(모든 섹션 필수, takeaway 바로 앞):\n"
    "   <div class=\"outlook\"><div class=\"ol-h\">현재 · 전망 · 트리거</div>"
    "<p class=\"ol-now\"><b>📍 현재</b> 지금 상태를 수치와 함께 1~2문장</p>"
    "<ul><li class=\"s1\"><b>① 상방</b> 전망 내용(가능하면 가격·레벨 범위)<span class=\"trg\">이 시나리오로 가고 있음을 알려줄 확인 신호(가격선·지표·일정 KST) — '트리거:'라는 말머리는 쓰지 말 것(화면에 자동 표시)</span></li>"
    "<li class=\"s2\"><b>② 기본</b> …<span class=\"trg\">…</span></li>"
    "<li class=\"s3\"><b>③ 하방</b> …<span class=\"trg\">…</span></li></ul></div>\n"
    " - <strong>…</strong> : 부차(약) 강조. key/num에 해당 안 되는 일반 강조용.\n"
    " - <p class=\"small\">…</p> : 작은 보조설명·출처\n"
    " - <hr class=\"rule\"> : 구분선\n"
    " - 출처 링크: <a href=\"URL\" target=\"_blank\" rel=\"noopener\">매체명</a>\n"
    "\n[강조 규칙 — 색=역할 1:1 고정 · 강조는 '필수']\n"
    " · 본문에 강조가 하나도 없으면 안 됩니다. 평문만 늘어놓지 말고 아래 4종을 기사 전체에 골고루 반드시 적용하세요.\n"
    " · 빨강(up)·파랑(down)은 오직 '일간 등락률 수치'에만 — 본문에 등장하는 모든 등락률(%)은 빠짐없이 .up/.down으로 감쌀 것(필수).\n"
    " · .key(골드밑줄): 각 섹션 본문에서 핵심 사건명·키워드·중요 구절에 밑줄을 적극적으로 표시(문단당 2~3개까지 권장, 한 문단 통째 남발만 금지).\n"
    " · .num(세리프): 지수 레벨·중요 금액·종목수 같은 핵심 '절대수치'가 본문에 나오면 반드시 .num으로 환기(등락률(%)엔 쓰지 말 것 — 그건 up/down).\n"
    " · .takeaway: 각 섹션은 가장 중요한 결론 1문장을 .takeaway 콜아웃으로 마무리(섹션당 1개 권장, 최대 1개).\n"
    " · 원칙은 '평문이 기본, 강조는 포인트'지만 포인트가 0개여서는 안 됩니다 — 색이 흔해지지 않게 절제하되, 각 종류가 최소 1회 이상은 쓰여야 합니다.\n"
)


def _ai_user_prompt(mode, date_kst, items, asof, vol, rank_up, rank_dn, flows, us_movers=None, crypto=None, correction_note=None):
    d = date_kst
    dstr = f'{d.year}년 {d.month}월 {d.day}일({WEEKDAY_KR[d.weekday()]})'
    lines = [f'[확정 데이터 — 아래 숫자는 그대로 사용, 추가 사실은 web_search로 확인]',
             f'작성시각(KST): {asof or dstr}', f'발행일: {dstr}', f'모드: {mode}']
    idx = []
    for nm in ["KOSPI", "KOSDAQ", "USD/KRW", "WTI", "S&P 500", "나스닥", "다우존스", "달러인덱스",
               "미국 10년물 금리", "미국 30년물 금리", "KRX 금", "국제 금"]:
        it = items.get(nm)
        if it:
            idx.append(f'{nm} {it.get("value","")}({it.get("change","")})')
    if idx:
        lines.append("지수/지표: " + ", ".join(idx))
    if items.get("KRX 금") or items.get("국제 금"):
        lines.append("(금 표기 규칙 — 'KRX 금'은 한국거래소 금시장 '금 99.99_1Kg' 기준 원/그램(원/g), "
                     "'국제 금'은 런던 현물 XAU/USD 기준 달러/트로이온스입니다. 본문에 쓸 때 단위를 반드시 "
                     "함께 표기하고, 단위·통화가 다르므로 두 값을 직접 비교하지 마세요. 국제 금은 선물이 "
                     "아니라 현물이므로 '금 선물'로 쓰지 마세요. 안전자산 선호·달러 흐름 맥락에서 한 문단 "
                     "이내로 다루면 충분합니다.)")
    _fxc = fx_context(items=items)
    if _fxc:
        lines.append("USD/KRW 레벨 맥락(고환율/저환율·원화 강세/약세는 반드시 이 범위 안에서 판단): "
                     + _fxc["line"])
    if vol:
        lines.append("거래대금 상위(한국): " + "; ".join(
            f'{x["name"]}({x.get("code","")}) 현재가 {x["price"]} 등락 {x["ctrt"]}% 거래대금 {x.get("val","—")}' for x in vol))
    if rank_up:
        lines.append("등락률 상위: " + ", ".join(f'{x["name"]}({x.get("code","")}) {x["ctrt"]}%' for x in rank_up))
    if rank_dn:
        lines.append("등락률 하위: " + ", ".join(f'{x["name"]}({x.get("code","")}) {x["ctrt"]}%' for x in rank_dn))
    if rank_up or rank_dn:
        lines.append("(위 등락률 상·하위 종목은 '시가총액 상위 100위 이내'로 이미 필터링된 목록입니다. 등락률 상·하위 섹션에는 제공된 이 종목들만 다루고, 100위권 밖 종목을 임의로 추가하지 마세요.)")
    if _FLOW_FACTS:
        lines.extend(_FLOW_FACTS)
        lines.append("(수급 규칙 — 위 '확정 수급'의 금액과 연속 일수만 쓰세요. 웹 검색에서 본 '오후 ○시 기준' 장중 집계는 확정치가 있으면 쓰지 말고, "
                     "써야 한다면 반드시 시각을 밝혀 그날 확정치와 구분하세요. '○거래일 연속'은 위 계산값과 반드시 같아야 합니다.)")
    elif flows:
        lines.append("수급(KIS 응답, 단위 불명 — 금액으로 인용 금지): " + "; ".join(
            f'{m} 외 {v.get("frgn")} 기 {v.get("orgn")} 개 {v.get("indv")}' for m, v in flows.items()))
    if _ECOS_FACTS:
        lines.extend(_ECOS_FACTS)
    if _OIL_SETTLE:
        lines.append("유가 간밤 정산가(NYMEX·ICE, 전 정산 대비): " + ", ".join(
            f"{k} ${v[0]:,.2f}({v[1]:+.2f}%)" for k, v in _OIL_SETTLE.items())
            + " — '간밤 유가가 올랐다/내렸다'는 이 값으로만 판단하세요. 지수·지표의 WTI 값은 작성 시각 시세(정산가 대비)이므로, 표에 쓸 때는 '작성 시각 시세'로 밝히세요.")
    if _IDX_WEEK:
        lines.append("미국 지수 등락(사고#43 — 일간 = 마지막 거래일 하루, 주간 = 직전 주 마지막 종가 대비 이번 주 누적): " + "; ".join(
            f"{k} {v[0]} 일간 {v[1]:+.2f}% · 주간 {v[2]:+.2f}%" for k, v in _IDX_WEEK.items())
            + " — 지수 등락을 쓸 때는 '하루(○일)'인지 '주간'인지 밝히고, '주간'은 이 주간 값만 쓰세요. 하루 등락을 '주간'이라 쓰지 마세요.")
    if us_movers:
        lines.append("미국 주목 5종목(거래대금 상위 4 + 뉴스·화제성 픽 1): " + "; ".join(
            f'{x["symbol"]} {x.get("name","")} {x.get("price","")} {x.get("chg","")}'
            + (f' 전일종가 {x["pc"]}' if x.get("pc") else "")
            + (f' 거래량 {x["vol"]}' if x.get("vol") else "")
            + (" (뉴스·화제성 픽)" if x.get("news") else "") for x in us_movers)
            + " — '뉴스·화제성 픽' 종목은 심층 분석에서 그 점을 명시하세요.")
    if crypto and crypto.get("rows"):
        segs = []
        for r in crypto["rows"]:
            seg = f'{r["sym"]} 업비트 {r.get("krw","—")} 24h {r.get("chg","—")}'
            if r.get("binance") and r["binance"] != "—":
                seg += f' 바이낸스 {r["binance"]}'
            if r.get("prem"):
                seg += f' 김프 {r["prem"]}'
            if r.get("val24h"):
                seg += f' 업비트24h거래대금 {r["val24h"]}'
            segs.append(seg)
        fx = crypto.get("usdkrw")
        lines.append("암호화폐(공개 시세·김치프리미엄, 아래 수치 그대로 사용): "
                     + ((f"기준환율 USD/KRW {fx:,.2f}; ") if fx else "")
                     + "; ".join(segs))

    if mode == "close":
        focus = (
            "이번은 '한국 증시 마감 시황'입니다. 한국 뉴스 위주로 구성하되, 밤사이/장중 한국 증시에 "
            "영향을 준 해외(특히 미국) 이슈가 있으면 반드시 포함하세요. 거래대금 상위 5종목(한국)은 각각 "
            "오늘 주가 흐름 + 관련 뉴스 + 수급(외국인·기관)을 엮어 분석하고, 근거를 댄 향후 주가 시나리오를 제시하세요.")
        sections = ("마감 요약(lead-para) → 지수 마감표(table.grid) → 오늘의 주요 뉴스(출처 명시) → "
                    "거래대금 상위 5종목 분석(종목별 흐름·뉴스·수급·향후 시나리오) → 외국인·기관 수급 분석 → "
                    "내일 관전 포인트·전망(근거 명시)")
    else:
        focus = (
            "이번은 '개장 브리핑'입니다. 간밤 미국 증시·주요 미국 뉴스 위주로 구성하되, 한국 장에 큰 영향을 "
            "줄 이슈가 있으면 포함하세요. 위 '미국 주목 종목'(제공된 간밤 거래활발 상위 미국 종목)을 중심으로 각 종목의 흐름·뉴스·향후 시나리오를 분석하되, 본문에 {{STOCK|us|티커|한글명}} 토큰을 넣어 표가 자동으로 채워지게 하고(최신 보조정보는 web_search로 보강), "
            "전망을 제시하세요. 한국 코스피·코스닥은 전 거래일 종가 기준으로 출발 환경을 짚어주세요. "
            "간밤 미국 지수표에는 S&P500·나스닥·다우존스를 모두 넣되, 종가(레벨) 칸을 비우거나 '—'로 두지 말고 "
            "확정 데이터에 없으면 web_search로 확인한 마감 지수를 채우세요.")
        sections = ("개장 요약(lead-para) → 간밤 미국 지수·지표표(table.grid) → 간밤 주요 뉴스(출처 명시) → "
                    "미국 주목 5종목 분석 → 오늘 한국 증시 관전 포인트·전망(근거 명시)")

    crypto_block = ""
    if crypto and crypto.get("rows"):
        sections = sections + " → 암호화폐 시황·수급·뉴스 분석"
        crypto_block = (
            "\n[암호화폐 섹션 — 필수: 당일 시황·수급·뉴스 분석]\n"
            " · 위 '암호화폐' 확정 수치를 토대로 당일 암호화폐 시장을 '수급'과 '뉴스' 중심으로 분석하는 섹션을 작성하세요(2~3문단). 단순 시세 나열이 아니라 '왜 이렇게 움직였는가'를 풀어야 합니다.\n"
            " · [수급] ① 비트코인·테더 김치 프리미엄의 부호·의미(+ = 국내 매수세 과열/역프 = 해외 대비 저평·차익 유인), ② 업비트 24h 거래대금으로 본 국내 거래 활발도, ③ web_search로 확인되는 글로벌 수급 — 미국 현물 비트코인·이더리움 ETF 순유입/유출, 기관·고래 동향, 스테이블코인 수급 흐름을 엮어 해석하세요.\n"
            " · [뉴스] 당일(또는 간밤) 암호화폐 시장을 움직인 주요 뉴스 — 규제·정책, 매크로(금리·달러), 거래소·온체인·주요 프로젝트 이슈 등을 web_search로 확인해 출처와 함께 1~3건 정리하세요(직접 인용 금지, 자신의 말로 요약).\n"
            " · 섹션 끝(takeaway 앞)에 '현재·전망·트리거' 박스(div.outlook)를 반드시 넣으세요 — 📍현재(비트코인·이더리움 가격, 김프, ETF 자금 흐름), ①상방·②기본·③하방 시나리오(비트코인 가격 범위), 각 시나리오의 트리거(가격선·ETF 순유입/유출·김프·예정 이벤트 KST). 단정적 매수·매도 권유는 금지.\n"
            " · 표는 직접 쓰지 말고, 섹션 본문 안 독립된 한 줄로 {{CRYPTO_TABLE}} 토큰을 넣으면 코드가 업비트·바이낸스·김프 표를 자동으로 채웁니다(절대 <p> 안에 넣지 말 것).\n"
            " · 확정 수치(가격·김프·거래대금)는 위 제공값만 사용하고 임의 생성 금지. ETF 자금·뉴스 등 web_search로 확인한 사실은 반드시 출처를 답니다. 김프/등락 부호 색상은 상승=빨강(up)/하락=파랑(down) 원칙.\n"
        )
    body = "\n".join(lines)
    return (
        f"{body}\n\n"
        f"[작성 지침]\n{focus}\n\n"
        f"구성 순서: {sections}\n\n"
        f"{crypto_block}"
        "요구사항:\n"
        "1) 모든 수치·뉴스·주장에 출처를 명시하세요(web_search로 확인한 매체명+가능하면 링크). 확인 안 된 사실은 쓰지 마세요.\n"
        "2) 전망/주가 예상은 반드시 '근거 → 결론' 순서로, 시나리오(상승/하락/횡보 등)와 트리거를 함께. 단정적 매수·매도 권유는 금지.\n"
        "2-2) [수치 일관성 · 사고#40] ① 종목의 종가·등락률·거래량은 위 '확정 데이터' 값만 씁니다. 장중 고점이나 시간 외 등락을 쓸 때는 '장중'·'시간 외'를 반드시 붙이고, 종가 등락률과 다른 숫자를 같은 의미로 섞지 마세요(예: 표 +2.87%인데 박스 +2.92% 금지). ② 한 기사 안에서 같은 수치(매출·성장률·가이던스·등락률)는 섹션이 달라도 하나의 값으로 통일합니다. ③ 달러 금액의 한국어 표기: $108B = 1,080억 달러, $3.66B = 36억 6,000만 달러. '$108억'처럼 달러 기호와 '억·조'를 섞어 쓰지 마세요. ④ '전년 동기 ○○ 달러'를 쓸 때는 성장률과 계산이 맞는지 확인하세요(예: 36억 6,000만 달러가 +168%면 전년 동기는 약 13억 6,500만 달러). ⑤ 종목의 전일 종가·종가·등락률·거래량은 본문에 직접 쓸 경우 위 '미국 주목 종목'에 준 값만 쓰고 웹 검색 값으로 바꾸지 마세요. ⑥ 웹 검색으로 얻은 실적·가이던스 숫자는 같은 기사 안에서 한 번 정한 값을 끝까지 같은 표기로 씁니다. 발행 전 별도 '숫자 교열'이 기사 전체를 대조합니다. ⑦ [사고#42] 실적 발표 시점과 주가 반응 세션을 구분하세요 — 장 마감 후 발표된 실적은 그날 정규장 등락의 원인이 될 수 없습니다. 발표 시각을 현지·한국시간으로 적고, 반응은 '시간 외' 또는 '다음 정규장'으로 씁니다. ⑧ 수급 금액·연속 일수는 '확정 수급'만, 유가 방향은 '간밤 정산가'만 기준으로 씁니다. ⑨ [사고#43] 지수·종목 등락률은 기간을 밝히세요 — '하루(○일)'와 '주간'을 섞지 말고, '주간'은 '미국 지수 등락'의 주간 값만 씁니다. ⑩ 가이던스가 '1,080억 달러(±2%)'처럼 범위로 주어지면 1,080억 달러는 중앙값입니다. '상단·하단'은 범위의 끝값(예: 약 1,102억·1,058억 달러)으로 쓰세요. ⑪ 날짜에 요일을 붙일 때(표의 '11/13(금)' 포함)는 '확정 수급'에 적힌 요일을 그대로 쓰고, '○거래일 연속'은 시장(코스피·코스닥)과 주체(외국인·기관)를 밝혀 그 계산값을 씁니다. 같은 사실은 본문·표·박스·관전 포인트에서 같은 값이어야 합니다.\n"
        "2-1) [필수 · 사고#39] 모든 섹션은 끝(takeaway 바로 앞)에 '현재·전망·트리거' 박스(div.outlook, 위 클래스 목록의 형식 그대로)를 1개 넣습니다. ① 📍현재: 그 섹션 주제의 지금 상태를 확정 수치와 함께. ② 전망: ①상방·②기본·③하방 3개 시나리오(가능하면 지수·가격 범위). ③ 트리거: 각 시나리오마다 '이런 신호가 나오면 그 시나리오'라는 확인 신호 — 가격선, 지표 결과, 수급 전환, 예정 일정(KST 병기). 종목 심층 분석 섹션은 종목마다 박스를 1개씩 넣습니다. 트리거의 일정·날짜는 web_search로 확인된 것만 쓰고, 가격선은 제공 수치 기준으로 편집부가 정한 확인선임을 전제로 씁니다.\n"
        "3) 뉴스는 직접 인용 대신 자신의 말로 요약(저작권). 출처만 표기.\n"
        "4) 분량은 충실하게(읽을거리 있는 데일리 뉴스레터 수준). 과장·미확인 추측 금지.\n"
        "5) 한국 증시 색상 관례: 상승=빨강(class=\"up\"), 하락=파랑(class=\"down\").\n"
        "6) 종목 심층 분석 — 데이터 표는 절대 직접 쓰지 마세요(숫자가 틀릴 수 있음). 분석할 종목마다 소제목 다음 줄에 "
        "아래 '종목 토큰'을 독립된 한 줄로(절대 <p> 안에 넣지 말 것) 넣으면, 코드가 그 자리에 "
        "전일 종가·금일 종가·거래량·시가총액 4줄 공식 표를 자동으로 채웁니다.\n"
        "   · 토큰 형식: {{STOCK|시장|식별자|종목명}}   (시장 = us 또는 kr)\n"
        "   · 미국: 식별자=티커(상장된 실제 종목만 — 비상장 기업은 토큰 쓰지 말 것)  예) {{STOCK|us|INTC|인텔}}\n"
        "   · 한국: 식별자=6자리 종목코드  예) {{STOCK|kr|005930|삼성전자}}  — 위 '확정 데이터'에 적힌 코드만 사용(모르면 토큰 없이 글로만 언급).\n"
        "   · '확인 중'이라고 절대 쓰지 마세요. 종가·거래량·시가총액 숫자를 본문에 직접 적지 말고 토큰에 맡기세요.\n\n"
        "7) 등락률 표기 통일: 전일 대비 '일간 등락률'에는 항상 +/− 부호를 붙입니다(예: <span class=\"up\">+1.2%</span>, <span class=\"down\">−9.99%</span>). 단, 기준금리·물가율·지수 레벨처럼 '변동이 아닌 값'에는 부호를 붙이지 마세요.\n"
        "8) 국가 병기 순서: 한국이 들어가는 국가 나열은 항상 한국을 맨 앞에 표기합니다(예: 한·일, 한·미, 한·중, 한·미·일). 일·한, 미·한 같은 표기는 금지합니다.\n"
        "9) 연휴·주말 후 첫 발행(월요일 개장 등): 섹션명은 '간밤'이 아니라 '주말간(또는 연휴간) 주요 뉴스'로 씁니다. 각 뉴스에 발생 날짜를 명시하고, 직전 호에서 이미 다룬 사건은 새 소식처럼 재보도하지 말고 '복습/요약'으로 구분해 표기합니다. 휴장으로 새 세션이 없으면 '간밤 마감'이라는 표현 자체를 금지합니다.\n"
        "10) 지수 종가·등락률(코스피·코스닥 등)은 반드시 본 프롬프트에 제공된 실데이터 값을 그대로 사용합니다. 웹 검색으로 찾은 지수 수치로 대체하는 것을 금지하며, 실데이터와 불일치하는 기사는 자동 검산에 걸려 발행이 차단됩니다.\n"
        "8) 쉬운 풀이: 중학생이 모를 만한 경제·금융 용어는 처음 나올 때 괄호로 짧게 뜻을 병기하세요(예: 서킷브레이커(주가가 급락하면 거래를 잠시 멈추는 제도), 밸류에이션(기업가치 대비 주가 수준)). 한 용어당 한 번만, 간결하게.\n"
        "9) 미국 지수·지표·기관 알파벳 병기: 처음 나올 때 알파벳/약어를 괄호로 함께 적습니다(예: 나스닥(NASDAQ), 연준(Fed), 연방공개시장위원회(FOMC), 소비자물가(CPI), 점도표(dot plot)).\n"
        "10) 실적 발표·경제지표 등 '시각이 정해진' 일정을 언급할 때는 항상 한국시간(KST)으로 환산해 원래 시간과 함께 병기합니다(예: '미 동부 오후 4시 30분(한국시간 익일 새벽 5시 30분)'). 미국은 서머타임 적용 여부에 따라 한국과의 시차가 13/14시간으로 달라지니, web_search로 해당 일정의 정확한 KST를 확인해 적습니다. 분 단위가 공시되지 않은 '장 마감 후(after market close)' 같은 표현은 그대로 옮기되, 콘퍼런스콜 등 구체 시각이 있으면 그 시각을 KST로 병기합니다.\n"
        "11) '역사적'이라는 표현은 해당 지표가 역사상 5위 이내임이 확인될 때만 사용하세요. 그 외에는 쓰지 말고 사실대로 순화합니다. '역대급'·'최근 수년간 손에 꼽히는'·'사상 최대' 같은 희소성·최상급 표현도 카운트나 공식 자료로 검증된 경우에만 쓰고, 아니면 쓰지 마세요. '어닝 쇼크'는 실적이 기대를 밑돈 경우에만 쓰고, 호실적 서프라이즈에는 쓰지 마세요(정반대 의미).\n"
        "12) 지수의 '급등/급락/약세/강세 출발(개장 기사)' 또는 '마감(마감 기사)'은 반드시 '금일 시초가' 또는 '금일 종가'의 실제 부호로만 판단해 적습니다. '전일 종가'의 등락률을 오늘의 개장/마감 등락률로 절대 재사용하지 마세요(예: 전일 종가 +5.42%를 '오늘 +5.42% 급등 출발'로 쓰면 안 됨). 표와 본문에서 '전일 종가'와 '금일 시초가/종가'를 항상 구분해 명시하고, 금일 시초가 데이터가 없으면 방향(급등/급락 등)을 단정하지 마세요.\n"
        "13) ===TITLE===(제목)과 ===SUBTITLE===(부제)에는 어떤 HTML 태그도 넣지 마세요. .up/.down/.key/.num 등 강조 span은 본문(===BODY===)에만 사용하고, 제목·부제는 순수 텍스트(숫자·기호는 그대로)로만 작성합니다.\n"
        "14) 기업·시장 이벤트 일정(실적발표·상장·공시·FOMC 등)의 '날짜'는 web_search로 교차 확인한 뒤에만 구체적으로 적습니다. ① 날짜에 요일을 병기할 때는 실제 달력과 일치하는지 반드시 확인하세요(날짜-요일 불일치는 자동 검산에 걸려 발행이 차단됩니다). ② 이벤트의 '성격'을 혼동하지 마세요 — 예: 상장일을 실적발표일로, 잠정실적 발표를 확정실적 발표로 쓰면 안 됩니다. ③ 날짜가 출처로 확인되지 않으면 구체 날짜·요일을 지어내지 말고 '이달 말 예정' 등으로 순화합니다.\n"
        "15) 미국 국채금리(10년물·30년물)가 실데이터로 제공되면 지수·지표표에 수록하고, 장기금리 레벨(예: 10년물 4.5%·30년물 5%)이 성장주·반도체 밸류에이션에 갖는 의미를 시황 분석에서 맥락화합니다. 금리 '레벨'에는 +/− 부호를 붙이지 않고, 일간 변동은 %p 또는 bp 단위로 표기합니다.\n"
        "16) [환율 서술 규칙] 원·달러 환율의 '고환율/저환율', '원화 약세/강세'를 그날의 전일 대비 부호 하나로 판단하지 마세요. 위에 'USD/KRW 레벨 맥락'이 제공됐다면 그 60거래일 범위 내 위치와 20거래일 변화율을 근거로 적고 본문에도 그 맥락을 함께 밝히세요(제공되지 않았다면 고/저·강세/약세 단정 자체를 피하고 수치만 적으세요)(예: '두 달래 최저권', '20거래일 1.6% 하락'). ① 일간 변동률이 ±0.1% 미만이면 '보합'으로 쓰고 방향을 단정하지 마세요. ② 레벨이 범위 하단권(하위 25% 이내)인데 '고환율 부담'·'원화 약세 지속'이라고 쓰면 안 되고, 상단권인데 '원화 강세'라고 쓰면 안 됩니다. ③ 환율을 증시 리스크 요인으로 올릴 때는 '레벨(비싼가)'과 '방향(오르는가)'을 구분해 적고, 하루 0.03% 같은 미세 변동을 리스크 요인으로 세우지 마세요.\n\n"
        + ("17) [개장호 편집 원칙] 개장 브리핑의 주인공은 간밤(주말·연휴 후엔 주말간) 미국 증시입니다. 제목·부제·요약·리드 문단은 모두 미국 지수(나스닥·S&P500·다우)·대장주(엔비디아 등) 등락이나 간밤 최대 이슈를 앞세우고, 전일 한국 증시 마감(코스피·코스닥 급등/급락 수치)을 앞머리 주어로 삼지 마세요. 전일 국내 마감은 오늘 국내 증시에 미칠 영향의 맥락으로만 뒤에서 짧게 다룹니다.\n\n" if mode == "open" else "")
        + f"{AI_CLASSES}\n"
        + (("[긴급 정정 지시 — 최우선 준수] " + correction_note + "\n\n") if correction_note else "")
        + "[발행 전 자가점검] 출력하기 전에 본문을 스스로 점검하세요: ⑴ 모든 등락률(%)이 .up/.down으로 감싸졌는가, ⑵ 핵심 키워드·사건명에 .key 밑줄이 (기사 전체 6개 이상) 충분히 들어갔는가, ⑶ 중요한 절대수치(지수레벨·금액)에 .num을 썼는가, ⑷ 각 섹션이 .takeaway로 마무리됐는가, ⑸ '역사적·역대급·사상 최대' 등 미검증 최상급을 쓰지 않았는가(규칙 11), ⑹ '급등/약세 출발' 등 방향을 '전일 종가'가 아닌 '금일 시초가/종가'의 실제 부호로 적었는가(규칙 12), ⑺ 제목·부제에 HTML 태그(<span> 등)를 넣지 않았는가(규칙 13), ⑻ 본문의 모든 '날짜(요일)' 병기가 실제 달력과 일치하고 이벤트 성격(실적발표/상장/공시 등)을 원 출처 그대로 적었는가(규칙 14), ⑼ 확정 데이터로 제공된 미국 국채금리(10년물·30년물)를 지수·지표표와 시황 분석에 반영했는가(규칙 15). ⑽ 환율의 고/저·강세/약세를 일간 부호가 아니라 제공된 60거래일 범위 위치와 20거래일 변화율로 판단했는가(규칙 16). ⑾ 모든 섹션 끝에 '현재·전망·트리거' 박스(div.outlook: 📍현재 + ①②③ 시나리오 + 시나리오별 트리거)가 있는가(규칙 2-1). 하나라도 어긋나면 고쳐 다시 작성한 뒤 출력하세요.\n\n"
        "[출력 형식] 아래 형식 '그대로' 출력하세요. 각 구분선(===...===)을 정확히 쓰고 그 사이에 내용만 넣으세요. "
        "마크다운 코드펜스(```)나 형식 밖의 다른 말은 절대 쓰지 마세요. body_html은 위 클래스만 쓴 순수 HTML입니다.\n"
        "===TITLE===\n"
        + ("(기사 제목 20~45자, 핵심 수치 포함. [개장호 필수] 간밤(주말·연휴 후엔 주말간) 미국 증시를 주인공으로 — 미국 지수(나스닥·S&P500·다우)·대장주(엔비디아 등) 등락이나 간밤 최대 이슈를 제목 앞머리에 두고, 전일 한국 증시 마감(코스피·코스닥 수치)을 제목 주어로 쓰지 말 것)\n" if mode == "open" else "(기사 제목 20~45자, 핵심 수치 포함)\n")
        + "===SUBTITLE===\n"
        "(부제 한 줄 60~110자)\n"
        "===SUMMARY===\n"
        "(홈 미리보기용 요약 120~180자)\n"
        "===BODY===\n"
        "(<p class=\"lead-para\">…</p> 이하 본문 HTML 전체)"
    )


_LAST_STOP = {"reason": None}   # 사고#40: 직전 호출의 stop_reason(max_tokens 잘림 감지용)


def _read_sse(req):
    """사고#44: Messages API 스트리밍(SSE) 응답을 읽어 (본문 텍스트, stop_reason) 반환.
    읽기 타임아웃은 '이벤트 사이 간격' 기준(서버가 ping을 주기적으로 보냄). 끝(message_stop)까지
    오지 않으면 ValueError → 재시도. 스트림 중 error 이벤트(과부하 등)도 재시도 대상."""
    texts, kinds, stop, done = {}, {}, None, False
    with urllib.request.urlopen(req, timeout=180) as r:
        for raw in r:
            line = raw.decode("utf-8", "ignore").rstrip("\r\n")
            if not line.startswith("data:"):
                continue
            try:
                d = json.loads(line[5:].strip())
            except Exception:
                continue
            t = d.get("type")
            if t == "content_block_start":
                i = d.get("index"); cb = d.get("content_block") or {}
                kinds[i] = cb.get("type")
                if cb.get("type") == "text":
                    texts[i] = cb.get("text", "") or ""
            elif t == "content_block_delta":
                dl = d.get("delta") or {}
                if dl.get("type") == "text_delta":
                    i = d.get("index"); texts[i] = texts.get(i, "") + (dl.get("text") or "")
            elif t == "message_delta":
                stop = (d.get("delta") or {}).get("stop_reason") or stop
            elif t == "message_stop":
                done = True
            elif t == "error":
                er = d.get("error") or {}
                raise ValueError(f"스트림 오류 {er.get('type')}: {str(er.get('message'))[:200]}")
    if not done:
        raise ValueError("스트림이 끝나기 전에 연결 종료")
    out = "\n".join(texts[i] for i in sorted(texts) if kinds.get(i) == "text" and texts[i]).strip()
    return out, stop


def call_anthropic(api_key, system, user, max_tokens=24000, max_searches=7, max_attempts=4, use_search=True):
    # 재시도 정책(사고#8 대응): 과부하·타임아웃·5xx·429 등 '일시적' 오류는 백오프 후 재시도.
    # 단 400(잔액부족 등)·401·403은 재시도해도 동일하므로 즉시 실패시켜 폴백 판단으로 넘긴다.
    body = {
        "model": ANTHROPIC_MODEL,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": user}],
        "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": max_searches}],
    }
    if not use_search:
        body.pop("tools", None)
    payload = json.dumps(body).encode("utf-8")
    payload_stream = json.dumps(dict(body, stream=True)).encode("utf-8")   # 사고#44
    last_err = None
    for attempt in range(1, max_attempts + 1):
        req = urllib.request.Request("https://api.anthropic.com/v1/messages",
                                     data=payload,
                                     headers={"content-type": "application/json",
                                              "x-api-key": api_key,
                                              "anthropic-version": "2023-06-01",
                                              "User-Agent": UA}, method="POST")
        try:
            # 사고#44: 비스트리밍은 생성 4분+ 시 유휴 연결이 끊김(RemoteDisconnected) → 스트리밍 기본.
            # 마지막 시도만 비스트리밍(스트리밍 경로 자체 문제 대비).
            _stream = os.environ.get("AI_STREAM", "1").strip() != "0" and attempt < max_attempts
            if _stream:
                req = urllib.request.Request("https://api.anthropic.com/v1/messages",
                                             data=payload_stream, headers=req.headers, method="POST")
                out, stop = _read_sse(req)
                _LAST_STOP["reason"] = stop
            else:
                with urllib.request.urlopen(req, timeout=900) as r:
                    data = json.load(r)
                _LAST_STOP["reason"] = data.get("stop_reason")
                texts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
                out = "\n".join(t for t in texts if t).strip()
            if not out:
                raise ValueError("빈 응답(텍스트 블록 없음)")
            return out
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403):  # 잔액/인증/요청오류 → 재시도 무의미
                try:
                    detail = e.read().decode("utf-8", "ignore")[:300]
                except Exception:
                    detail = ""
                raise RuntimeError(f"Anthropic {e.code} 비재시도 오류(잔액/인증 점검): {detail}") from e
            last_err = f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException) as e:
            last_err = repr(e)
        if attempt < max_attempts:
            wait = min(45, 6 * (2 ** (attempt - 1)))  # 6 → 12 → 24 → (45)
            sys.stderr.write(f"[ai] Claude 호출 실패(시도 {attempt}/{max_attempts}: {last_err}) — {wait}s 후 재시도\n")
            time.sleep(wait)
    raise RuntimeError(f"Anthropic 호출 {max_attempts}회 연속 실패: {last_err}")


_VOID = {"br", "hr", "img", "meta", "link", "input", "wbr", "source", "col", "area", "base", "embed", "param", "track"}

def close_dangling_tags(body):
    """사고#40: 잘린 본문 끝의 열린 태그를 닫는다. 정상 본문은 그대로 반환."""
    try:
        stack = []
        for m in re.finditer(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)\b[^>]*?(/?)>", body or ""):
            close, tag, selfc = m.group(1), m.group(2).lower(), m.group(3)
            if tag in _VOID or selfc:
                continue
            if not close:
                stack.append(tag)
            elif tag in stack:
                while stack and stack.pop() != tag:
                    pass
        if not stack:
            return body
        tail = body.rstrip()
        if not re.search(r"[.!?。)\]>]$", tail):
            tail += "…(이하 생략)"
        print(f"[repair] 열린 태그 {len(stack)}개 자동 닫음: {', '.join(stack)}")
        return tail + "".join(f"</{t}>" for t in reversed(stack)) + "\n"
    except Exception as e:
        sys.stderr.write(f"[repair] 태그 닫기 경고(무시): {e}\n")
        return body


def parse_article(txt):
    """구분자(===TITLE=== 등) 기반 파서. HTML 따옴표와 충돌하지 않아 견고하다."""
    t = txt or ""
    M = ["===TITLE===", "===SUBTITLE===", "===SUMMARY===", "===BODY==="]
    pos = {m: t.find(m) for m in M}
    if any(v < 0 for v in pos.values()):
        raise ValueError("출력 구분자 누락(===TITLE/SUBTITLE/SUMMARY/BODY===)")

    def sect(m, nxt):
        s = pos[m] + len(m)
        e = pos[nxt] if nxt else len(t)
        return t[s:e].strip()

    title = re.sub(r'<[^>]+>', '', sect("===TITLE===", "===SUBTITLE===")).strip()
    subtitle = re.sub(r'<[^>]+>', '', sect("===SUBTITLE===", "===SUMMARY===")).strip()
    summary = sect("===SUMMARY===", "===BODY===")
    body = sect("===BODY===", None)
    # 혹시 코드펜스가 섞이면 제거
    if body.startswith("```"):
        body = body.lstrip("`")
        if body[:4].lower() == "html":
            body = body[4:]
        body = body.rstrip("`").strip()
    if not title or not body:
        raise ValueError("title/body 비어있음")
    return {"title": title, "subtitle": subtitle, "summary": summary, "body_html": body}


def compose_with_claude(api_key, mode, date_kst, items, asof, vol, rank_up, rank_dn, flows, us_movers=None, crypto=None, correction_note=None):
    system = (
        "당신은 한국의 데일리 투자 뉴스레터 '투자이야기(INVEST STORY)'의 증시 전문 기자입니다. "
        "기사는 '박철웅 기자' 명의로 공개 발행됩니다. 정확성과 출처 표기를 최우선으로 하며, 확인되지 않은 "
        "사실이나 과장된 추측은 쓰지 않습니다. 제공된 확정 수치는 그대로 쓰고, 그 외 사실·뉴스·종목 동향은 "
        "web_search로 직접 확인해 출처를 답니다. 한국 증시 색상 관례(상승=빨강, 하락=파랑)를 따릅니다. "
        "반드시 지정된 구분자 형식으로만 출력합니다."
    )
    user = _ai_user_prompt(mode, date_kst, items, asof, vol, rank_up, rank_dn, flows, us_movers, crypto, correction_note=correction_note)
    last_err = None
    for attempt in range(1, 3):  # 파싱 실패(형식 깨짐) 시 1회 더 재생성
        raw = call_anthropic(api_key, system, user)
        if _LAST_STOP.get("reason") == "max_tokens":
            # 사고#40: 길이 한도에서 잘림 → 같은 내용을 더 간결하게 1회 재작성
            print("::warning title=본문 잘림::출력 길이 한도에서 잘림 — 간결 모드로 1회 재작성(사고#40)")
            raw2 = call_anthropic(api_key, system, user + (
                "\n\n[길이 지시 — 최우선] 직전 작성본이 출력 길이 한도에서 잘렸습니다. 구성·섹션·박스는 모두 유지하되 "
                "각 문단을 2~3문장으로 줄이고 반복 설명을 빼서 전체 분량을 25% 줄이세요. 반드시 마지막 섹션의 "
                "현재·전망·트리거 박스까지 완결해 출력하세요."))
            if _LAST_STOP.get("reason") != "max_tokens" or len(raw2 or "") > len(raw or "") * 0.6:
                raw = raw2
            if _LAST_STOP.get("reason") == "max_tokens":
                print("::warning title=본문 잘림::재작성도 길이 한도에 걸림 — 열린 태그를 자동으로 닫아 발행(사고#40)")
        try:
            meta = parse_article(raw)
            meta["body_html"] = close_dangling_tags(meta["body_html"])
            return meta
        except Exception as e:
            last_err = e
            sys.stderr.write(f"[ai] 응답 파싱 실패(시도 {attempt}/2): {e}. 원문 앞 400자:\n"
                             + (raw[:400] if raw else "(빈 응답)") + "\n")
    raise last_err





# ----------------------------- 데이터 -----------------------------
def load_ticker():
    try:
        with open(TICKER, encoding="utf-8") as f:
            tk = json.load(f)
        by = {it["name"]: it for it in tk.get("items", [])}
        return by, tk.get("asof", "")
    except Exception:
        return {}, ""


def dirword(d):
    return "상승" if d == "up" else ("하락" if d == "down" else "보합")


def cls(d):
    return "up" if d == "up" else ("down" if d == "down" else "")


# ----------------------------- HTML -----------------------------
ART_CSS = """<style>
 :root{--navy:#1B3C6E;--navy-bar:#2E4B77;--gold:#C9A654;--gold-d:#a98731;--ink:#1F2933;--mute:#6B7785;--line:#E2E6EC;
  --up:#C0392B;--down:#1B5E9B;
  --serif:'Noto Serif KR',serif;--latin:'Playfair Display',serif;
  --sans:'Pretendard','Pretendard Variable',system-ui,-apple-system,'Apple SD Gothic Neo','Malgun Gothic',sans-serif;}
 *{box-sizing:border-box}
 body{margin:0;background:#F7F8FA;color:var(--ink);font-family:var(--sans);font-size:16px;line-height:1.72;-webkit-font-smoothing:antialiased}
 a{color:#1B5588}
 .topbar{background:#fff;border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
 .topbar-in{max-width:820px;margin:0 auto;padding:12px 22px;display:flex;align-items:center;justify-content:space-between}
 .home{font-family:var(--latin);font-weight:800;color:var(--navy);letter-spacing:.1em;text-decoration:none;font-size:16px}
 .home:before{content:"\\2190 ";color:var(--gold-d);font-family:var(--sans)}
 .topbar .tag{font-size:11.5px;font-weight:700;color:#fff;background:var(--navy);padding:3px 10px;border-radius:2px}
 main{max-width:820px;margin:0 auto;padding:6px 22px 60px}
 .art-hero{background:var(--navy);color:#fff;border-radius:4px;padding:26px 26px 28px;margin:18px 0 22px}
 .art-hero .ah-k{color:var(--gold);font-weight:800;font-size:12px;letter-spacing:.12em;margin-bottom:8px}
 .art-hero .ah-t{font-family:var(--serif);font-weight:900;font-size:clamp(22px,4.2vw,30px);line-height:1.32}
 .art-hero .ah-s{color:#cdd9ea;font-size:13px;margin-top:10px;line-height:1.6}
 .sec{margin:34px 0 14px;border-top:2px solid var(--navy);padding-top:14px}
 .sec .eyebrow{color:var(--gold-d);font-weight:800;font-size:11.5px;letter-spacing:.1em;margin-bottom:4px}
 .sec h2{font-family:var(--serif);color:var(--navy);font-weight:900;font-size:clamp(19px,3.6vw,24px);margin:0;line-height:1.35}
 p{margin:0 0 13px}
 .lead-para{font-size:17px;line-height:1.85}
 .small{font-size:12.5px;color:var(--mute);line-height:1.6}
 .disc{font-size:11.5px;color:var(--mute);line-height:1.65}
 .up{color:var(--up);font-weight:700}
 .down{color:var(--down);font-weight:700}
 /* ===== 본문 강조 키트(색=역할 1:1) · 2026-06-23 추가 ===== */
 main .key{font-weight:700;color:var(--ink);background:linear-gradient(transparent 60%,rgba(201,166,84,.32) 60%);padding:0 1px;border-radius:1px}
 main .num{font-family:var(--serif);font-weight:700;color:var(--navy);font-variant-numeric:tabular-nums}
 main strong{font-weight:700;color:var(--ink);letter-spacing:-.01em}
 .outlook{margin:16px 0 10px;border:1px solid var(--line);border-top:3px solid var(--navy);border-radius:6px;background:#fff;padding:12px 14px 6px}
 .outlook .ol-h{font-size:11.5px;font-weight:800;color:var(--gold-d);letter-spacing:.08em;margin-bottom:6px}
 .outlook .ol-now{margin:0 0 8px;font-size:14.5px;line-height:1.65}
 .outlook ul{list-style:none;margin:0;padding:0}
 .outlook li{margin:0 0 8px;padding:7px 10px;border-left:3px solid var(--line);background:#F8F9FB;border-radius:0 5px 5px 0;font-size:14.5px;line-height:1.65;word-break:keep-all}
 .outlook li.s1{border-left-color:#2E7D5B} .outlook li.s2{border-left-color:var(--navy)} .outlook li.s3{border-left-color:#B5462F}
 .outlook li b{margin-right:4px}
 .outlook .trg{display:block;font-size:13px;color:#4a5562;margin-top:3px}
 .outlook .trg:before{content:"🎯 트리거 · ";font-weight:700;color:var(--ink)}
 p.takeaway{margin:16px 0 6px;padding:12px 15px;background:#FBF7EE;border-left:4px solid var(--gold);border-radius:0 7px 7px 0;font-family:var(--serif);font-weight:700;color:var(--navy);font-size:15px;line-height:1.62}
 table.grid{width:100%;border-collapse:collapse;margin:6px 0 18px;font-size:13.5px;border:1px solid var(--line);table-layout:fixed}
 table.grid th{background:var(--navy-bar);color:#fff;font-weight:700;text-align:left;padding:9px 10px;font-size:12.5px;vertical-align:top}
 table.grid td{padding:9px 10px;border-top:1px solid var(--line);vertical-align:top;word-break:keep-all}
 table.grid tbody tr:nth-child(even){background:#F4F6F8}
 table.kv{width:100%;border-collapse:collapse;margin:4px 0 16px;font-size:13.5px;border:1px solid var(--line)}
 table.kv th{width:34%;text-align:left;background:#F2F4F6;color:var(--ink);font-weight:700;padding:8px 10px;border-top:1px solid var(--line);border-right:1px solid var(--line);vertical-align:top;word-break:keep-all}
 table.kv td{padding:8px 10px;border-top:1px solid var(--line);vertical-align:top}
 hr.rule{border:none;border-top:1px solid var(--line);margin:24px 0}
 .artfoot{max-width:820px;margin:0 auto;padding:22px;border-top:2px solid var(--navy);text-align:center}
 .artfoot a.kk{display:inline-block;background:#FEE500;color:#191600;font-weight:700;font-size:13.5px;padding:9px 16px;border-radius:3px;text-decoration:none;margin:6px 0 12px}
 .artfoot .back{display:inline-block;color:var(--navy);font-weight:700;text-decoration:none;font-size:13.5px}
 .artfoot .dom{color:var(--gold-d);font-weight:700;font-size:12px;letter-spacing:.06em;margin-top:10px}
 a:focus-visible{outline:3px solid var(--gold);outline-offset:2px}
 /* ===== 기사 요약 라벨(시안 C) + 모바일 표 호환 · 2026-06-22 추가 ===== */
 .art-hero + .lead-para{font-size:16px;line-height:1.78;border:1px solid #E2E6EC;border-radius:4px;background:#fff;padding:15px 18px 16px;margin:18px 0 24px;position:relative}
 .art-hero + .lead-para::before{content:"기사 요약";display:block;background:var(--navy-bar);color:#fff;font-weight:700;font-size:12px;letter-spacing:.12em;padding:9px 18px;margin:-15px -18px 13px;border-left:4px solid #C9A654;border-radius:4px 4px 0 0}
 table.grid td,table.grid th,table.kv td,table.kv th{overflow-wrap:anywhere}
 table.kv{table-layout:fixed}
 @media (max-width:560px){
  main{padding-left:14px;padding-right:14px}
  .art-hero{padding:20px 18px 22px}
  .art-hero + .lead-para{font-size:15px;padding:13px 14px 14px}
  .art-hero + .lead-para::before{padding:8px 14px;margin:-13px -14px 11px}
  table.grid,table.kv{font-size:12px}
  table.grid th,table.grid td,table.kv th,table.kv td{padding:7px 6px;line-height:1.5}
 }
 /* ===== 상세 목차(TOC) + 가독성 · 2026-06-22 ===== */
 .sec{scroll-margin-top:74px;margin-top:42px}
 #toc{margin:6px 0 22px;border:1px solid #E2E6EC;border-radius:6px;background:#fff;overflow:hidden}
 #toc .toc-h{display:flex;align-items:center;justify-content:space-between;cursor:pointer;padding:11px 15px;font-size:13px;font-weight:700;color:#1B3C6E;background:#F4F6F8;user-select:none}
 #toc .toc-h .tg{color:#a98731;font-size:12px}
 #toc ol{list-style:none;margin:0;padding:6px 6px 8px;counter-reset:toc}
 #toc li{counter-increment:toc}
 #toc a{display:flex;gap:9px;padding:7px 10px;border-radius:4px;font-size:13px;color:#34404e;line-height:1.4;text-decoration:none}
 #toc a:before{content:counter(toc,decimal-leading-zero);color:#C9A654;font-weight:700;font-variant-numeric:tabular-nums}
 #toc a:hover{background:#F4F6F8;color:#1B3C6E}
 #toc.collapsed ol{display:none}
 .toTop{position:fixed;right:18px;bottom:18px;width:42px;height:42px;border-radius:50%;background:#1B3C6E;color:#fff;border:none;cursor:pointer;font-size:18px;line-height:42px;box-shadow:0 3px 12px rgba(20,41,74,.3);opacity:0;pointer-events:none;transition:opacity .2s;z-index:30}
 .toTop.on{opacity:1;pointer-events:auto}
 @media (min-width:1280px){
  #toc{position:fixed;top:88px;left:max(16px,calc((100vw - 820px)/2 - 206px));width:190px;max-height:72vh;overflow:auto;margin:0;z-index:10}
  #toc .toc-h{cursor:default} #toc .toc-h .tg{display:none} #toc.collapsed ol{display:block}
 }
 @media (max-width:560px){ .toTop{width:38px;height:38px;line-height:38px;font-size:16px} }
</style>"""

HEAD_A = ('<!doctype html><html lang="ko"><head>\n'
          '<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">\n'
          '<title>')
HEAD_B = (' · INVEST STORY</title>\n'
          '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>\n'
          '<link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@700;800&family=Noto+Serif+KR:wght@600;700;900&display=swap" rel="stylesheet">\n'
          '<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/static/pretendard.min.css">\n'
          + ART_CSS + '\n</head><body>\n')


def head_html(title_esc, og_block=""):
    return HEAD_A + title_esc + HEAD_B.replace('</title>\n', '</title>\n' + og_block, 1)

TOC_JS = r"""<script>
(function(){
 var main=document.querySelector('main'); if(!main) return;
 var secs=main.querySelectorAll('section.sec'); if(secs.length<2) return;
 var ol=document.createElement('ol');
 secs.forEach(function(s,i){ var h=s.querySelector('h2'); if(!h) return;
  var id=s.id||('sec-'+(i+1)); s.id=id;
  var li=document.createElement('li'); var a=document.createElement('a');
  a.href='#'+id; a.textContent=h.textContent.trim();
  a.addEventListener('click',function(e){ e.preventDefault();
   document.getElementById(id).scrollIntoView({behavior:'smooth',block:'start'});
   history.replaceState(null,'','#'+id); });
  li.appendChild(a); ol.appendChild(li); });
 if(!ol.children.length) return;
 var toc=document.createElement('nav'); toc.id='toc';
 var hd=document.createElement('div'); hd.className='toc-h';
 hd.innerHTML='<span>목차</span><span class="tg">\u25BE</span>';
 var tg=hd.querySelector('.tg');
 toc.appendChild(hd); toc.appendChild(ol);
 var anchor=main.querySelector('.lead-para')||main.querySelector('.art-hero');
 if(anchor&&anchor.parentNode){ anchor.parentNode.insertBefore(toc,anchor.nextSibling); }
 else { main.insertBefore(toc,main.firstChild); }
 var narrow=window.matchMedia('(max-width:1279px)');
 tg.textContent='\u25BE';
 hd.addEventListener('click',function(){ if(!narrow.matches) return; toc.classList.toggle('collapsed'); tg.textContent=toc.classList.contains('collapsed')?'\u25B8':'\u25BE'; });
 var top=document.createElement('button'); top.className='toTop'; top.setAttribute('aria-label','맨 위로'); top.textContent='\u2191';
 top.addEventListener('click',function(){ window.scrollTo({top:0,behavior:'smooth'}); });
 document.body.appendChild(top);
 window.addEventListener('scroll',function(){ top.classList.toggle('on', window.scrollY>600); },{passive:true});
})();
</script>
"""

FOOT = ('<footer class="artfoot">\n'
        ' <a class="back" href="/">\u2190 다른 리포트 보러가기</a>\n'
        ' <div class="dom">investstory.co.kr</div>\n'
        '</footer>\n' + TOC_JS + '</body></html>')


# 표에 쓸 표시 라벨(단위 병기). ticker.json의 name은 짧게 유지하고 표기만 여기서 늘린다.
INDEX_LABEL = {
    "KRX 금": "KRX 금 (원/g)",
    "국제 금": "국제 금 (현물, $/oz)",
}


def index_table(items, header):
    # 2026-08-24: 금 2종(KRX 금현물·국제 현물) 상시 수록.
    order = ["KOSPI", "KOSDAQ", "USD/KRW", "WTI", "S&P 500", "나스닥", "달러인덱스",
             "KRX 금", "국제 금"]
    rows = []
    for nm in order:
        it = items.get(nm)
        if not it:
            continue
        c = cls(it.get("dir", ""))
        rows.append(f'<tr><td>{esc(INDEX_LABEL.get(nm, nm))}</td><td>{esc(it.get("value","—"))}</td>'
                    f'<td class="{c}">{esc(it.get("change","—"))}</td></tr>')
    if not rows:
        return ""
    note = ""
    if items.get("KRX 금") or items.get("국제 금"):
        note = ('<p class="small">금 시세는 한국거래소 금시장 \'금 99.99_1Kg\'(원/그램)와 '
                '런던 현물 XAU/USD(달러/트로이온스) 기준입니다. 단위와 통화가 서로 다르므로 '
                '두 수치를 직접 비교할 수 없습니다.</p>')
    return (f'<table class="grid"><colgroup><col style="width:40%"><col style="width:32%"><col style="width:28%"></colgroup>'
            f'<thead><tr><th>{esc(header)}</th><th>지수/가격</th><th>등락</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>' + note)


def rank_table(rows, title):
    if not rows:
        return ""
    trs = []
    for r in rows:
        up = str(r.get("sign", "3")) in ("1", "2")
        c = "up" if up else "down"
        trs.append(f'<tr><td>{esc(r["name"])}</td><td>{esc(r["price"])}</td>'
                   f'<td class="{c}">{esc(r["ctrt"])}%</td></tr>')
    return (f'<div class="src-cat">{esc(title)}</div>'
            f'<table class="grid"><colgroup><col style="width:46%"><col style="width:30%"><col style="width:24%"></colgroup>'
            f'<thead><tr><th>종목</th><th>현재가</th><th>등락률</th></tr></thead>'
            f'<tbody>{"".join(trs)}</tbody></table>')


def flow_table(flows):
    if not flows:
        return ""
    trs = []
    for mkt, v in flows.items():
        trs.append(f'<tr><td>{esc(mkt)}</td><td>{esc(v.get("frgn","—"))}</td>'
                   f'<td>{esc(v.get("orgn","—"))}</td><td>{esc(v.get("indv","—"))}</td></tr>')
    return ('<table class="grid"><thead><tr><th>시장</th><th>외국인</th><th>기관</th><th>개인</th></tr></thead>'
            f'<tbody>{"".join(trs)}</tbody></table>'
            '<p class="small">순매수 기준(단위는 KIS 응답 기준). 잠정치이며 장 마감 후 확정치와 다를 수 있습니다.</p>')


def lead_sentence_close(items):
    parts = []
    for nm in ("KOSPI", "KOSDAQ"):
        it = items.get(nm)
        if it:
            parts.append(f'{nm.replace("KOSPI","코스피").replace("KOSDAQ","코스닥")}는 '
                         f'전 거래일 대비 {esc(it.get("change",""))} {dirword(it.get("dir"))}한 '
                         f'{esc(it.get("value",""))}로 마감했습니다.')
    fx = items.get("USD/KRW")
    if fx:
        parts.append(f'원/달러 환율은 {esc(fx.get("value",""))}원({esc(fx.get("change",""))})을 기록했습니다.')
    return " ".join(parts) or "주요 지수 마감 데이터를 집계했습니다."


def lead_sentence_open(items):
    parts = ["간밤 미국 증시와 환율·유가 흐름을 정리한 개장 브리핑입니다."]
    us = []
    for nm in ("S&P 500", "나스닥"):
        it = items.get(nm)
        if it:
            us.append(f'{nm} {esc(it.get("value",""))}({esc(it.get("change",""))})')
    if us:
        parts.append("간밤 " + ", ".join(us) + ".")
    wti = items.get("WTI"); fx = items.get("USD/KRW")
    tail = []
    if wti: tail.append(f'WTI {esc(wti.get("value",""))}({esc(wti.get("change",""))})')
    if fx:  tail.append(f'원/달러 {esc(fx.get("value",""))}원({esc(fx.get("change",""))})')
    if tail:
        parts.append(" · ".join(tail) + ".")
    return " ".join(parts)


def complete_summary(value, limit=180):
    """Keep short summaries intact and avoid clipping a sentence or a decimal."""
    value = str(value or "").strip()
    if len(value) <= limit:
        return value
    ends = list(re.finditer(r'[.!?。！？](?:["”’)]*)?(?=\s|$)', value))
    usable = [m.end() for m in ends if m.end() <= limit]
    if usable:
        return value[:usable[-1]]
    return value[:ends[0].end()] if ends else value


def build_html(mode, date_kst, items, asof, rank_up, rank_dn, flows):
    d = date_kst
    dstr = f'{d.year}년 {d.month}월 {d.day}일({WEEKDAY_KR[d.weekday()]})'
    kospi = items.get("KOSPI", {})
    if mode == "close":
        eyebrow = "JOSH PARK INVEST · 데일리 마감 시황"
        title = f'{d.month}월 {d.day}일 마감 — 코스피 {esc(kospi.get("value","—"))} ({esc(kospi.get("change","—"))})'
        hero_sub = lead_sentence_close(items)
        lead = lead_sentence_close(items)
        body = [f'<p class="lead-para">{lead}</p>']
        body.append('<section class="sec"><div class="eyebrow">CLOSING · 지수 마감</div><h2>지수 마감 현황</h2></section>')
        body.append(index_table(items, "지수 (종가/현재)"))
        if rank_up or rank_dn:
            body.append('<section class="sec"><div class="eyebrow">MOVERS · 등락 상위</div><h2>오늘의 등락 상위 종목</h2></section>')
            body.append(rank_table(rank_up, "상승률 상위"))
            body.append(rank_table(rank_dn, "하락률 상위"))
        if flows:
            body.append('<section class="sec"><div class="eyebrow">FLOW · 투자자 수급</div><h2>외국인·기관 수급</h2></section>')
            body.append(flow_table(flows))
        disc = (f'본 리포트는 시장 정보 제공 목적이며 특정 종목의 매수·매도 권유가 아닙니다. '
                f'수치는 작성 시점({esc(asof) or dstr} 기준) 데이터로, 장 마감 직후 잠정치가 포함될 수 있어 '
                f'한국거래소 확정치와 차이가 있을 수 있습니다. 모든 투자 결정은 투자자 본인의 판단과 책임 하에 '
                f'이루어져야 하며, Josh Park Invest는 본 자료를 활용한 투자 결과에 어떠한 책임도 지지 않습니다.')
        tag = "마감"
    else:
        eyebrow = "JOSH PARK INVEST · 데일리 개장 브리핑"
        title = f'{d.month}월 {d.day}일 개장 브리핑 — 간밤 미국증시·환율 점검'
        hero_sub = lead_sentence_open(items)
        lead = lead_sentence_open(items)
        body = [f'<p class="lead-para">{lead}</p>']
        body.append('<section class="sec"><div class="eyebrow">PRE-MARKET · 간밤 글로벌</div><h2>간밤 미국증시·환율·유가</h2></section>')
        body.append(index_table(items, "지표 (직전 확인값)"))
        body.append('<p class="small">위 미국 지수·환율·유가는 한국 개장 직전 확인값 기준입니다. 코스피·코스닥은 전 거래일 종가입니다.</p>')
        disc = (f'본 리포트는 개장 전 참고용 정보 제공 목적이며 매수·매도 권유가 아닙니다. 수치는 작성 시점 '
                f'직전 확인값으로 실시간과 차이가 있을 수 있습니다. 모든 투자 결정은 투자자 본인의 판단과 책임 '
                f'하에 이루어져야 하며, Josh Park Invest는 본 자료를 활용한 투자 결과에 책임을 지지 않습니다.')
        tag = "개장"

    parts = [head_html(esc(title))]
    parts.append(f'<div class="topbar"><div class="topbar-in"><a class="home" href="/">INVEST STORY</a>'
                 f'<span class="tag">데일리 · {tag} · {d.strftime("%Y-%m-%d")}</span></div></div>\n')
    parts.append('<main>\n')
    parts.append(f'<header class="art-hero"><div class="ah-k">{esc(eyebrow)}</div>'
                 f'<div class="ah-t">{esc(title)}</div><div class="ah-s">{esc(dstr)} · {esc(hero_sub)}</div></header>\n')
    parts.extend(body)
    parts.append(f'<hr class="rule"><p class="disc">{disc}</p>')
    parts.append('<p class="byline" style="margin:30px 0 4px;padding-top:16px;border-top:1px solid var(--line);'
                 'font-weight:700;color:var(--ink);font-size:14px">박철웅 기자 '
                 '<a href="mailto:joshpark.korea@gmail.com" style="font-weight:600">joshpark.korea@gmail.com</a></p>\n')
    parts.append('</main>\n')
    parts.append(FOOT)
    summary = complete_summary(hero_sub)
    return "".join(parts), title, summary


def enrich_highlights(body_html):
    """강조 누락 안전망: 본문 산문에 들어간 '맨몸 등락률(±%)'을 자동으로 .up/.down 으로 감싼다.
    - SVG(<svg>…</svg>)·표(<table>…</table>)·기존 <span>…</span> 안은 절대 건드리지 않는다(차트 파손·중복 래핑·표 훼손 방지).
    - 부호 없는 값(기준금리·물가율·지수 레벨 등)은 손대지 않는다(부호 있는 일간 등락률만 대상)."""
    if not body_html:
        return body_html
    protect = re.compile(r'(<svg\b.*?</svg>|<table\b.*?</table>|<span\b.*?</span>)', re.S | re.I)
    # 부호(+/-/−)로 시작하는 퍼센트 토큰. 앞이 단어문자면(범위 '15%' 등) 제외.
    pct = re.compile(r'(?<![\w.])([+\-−]\d[\d,]*(?:\.\d+)?\s?%)')

    def wrap(seg):
        def repl(m):
            tok = m.group(1)
            cls = "down" if tok.lstrip()[0] in "-−" else "up"
            return f'<span class="{cls}">{tok}</span>'
        return pct.sub(repl, seg)

    parts = protect.split(body_html)        # [free, protected, free, protected, ...]
    for i in range(0, len(parts), 2):       # 보호 블록(홀수 인덱스)은 건너뜀
        parts[i] = wrap(parts[i])
    return "".join(parts)


def render_ai(mode, date_kst, meta):
    """Claude가 쓴 {title, subtitle, summary, body_html}을 기존 디자인에 입힌다."""
    d = date_kst
    dstr = f'{d.year}년 {d.month}월 {d.day}일({WEEKDAY_KR[d.weekday()]})'
    if mode == "breaking":
        tag = "특보"
        eyebrow = "JOSH PARK INVEST · 특보"
        toplabel = "특보"
    else:
        tag = "마감" if mode == "close" else "개장"
        eyebrow = "JOSH PARK INVEST · 데일리 " + ("마감 시황" if mode == "close" else "개장 브리핑")
        toplabel = "데일리 · " + tag
    title = re.sub(r'<[^>]+>', '', str(meta["title"])).strip()
    subtitle = re.sub(r'<[^>]+>', '', str(meta.get("subtitle", ""))).strip()
    body_html = enrich_highlights(str(meta["body_html"]))
    disc = ('본 리포트는 시장 정보 제공 및 분석 목적이며 특정 종목의 매수·매도 권유가 아닙니다. 본문의 뉴스·수치는 '
            '작성 시점 web 검색 및 공개 데이터를 근거로 하며 출처를 표기했으나, 속보성 사안은 이후 정정될 수 있습니다. '
            '전망·시나리오는 작성 시점 판단으로 실제와 다를 수 있습니다. 모든 투자 결정은 투자자 본인의 판단과 책임 '
            '하에 이루어져야 하며, Josh Park Invest는 본 자료를 활용한 투자 결과에 어떠한 책임도 지지 않습니다.')
    og_desc = esc(complete_summary(meta.get("summary") or subtitle or title))
    og_url = f"https://investstory.co.kr/newsletters/{d.strftime('%Y-%m-%d')}-{mode}.html"
    og_block = ('<meta property="og:type" content="article">\n'
                '<meta property="og:site_name" content="INVEST STORY">\n'
                f'<meta property="og:title" content="{esc(title)}">\n'
                f'<meta property="og:description" content="{og_desc}">\n'
                f'<meta property="og:url" content="{og_url}">\n'
                '<meta property="og:image" content="https://investstory.co.kr/assets/og-default.png">\n'
                '<meta property="og:image:width" content="1200">\n'
                '<meta property="og:image:height" content="630">\n'
                '<meta name="twitter:card" content="summary_large_image">\n'
                '<meta name="twitter:image" content="https://investstory.co.kr/assets/og-default.png">\n')
    parts = [head_html(esc(title), og_block)]
    parts.append(f'<div class="topbar"><div class="topbar-in"><a class="home" href="/">INVEST STORY</a>'
                 f'<span class="tag">{toplabel} · {d.strftime("%Y-%m-%d")}</span></div></div>\n')
    parts.append('<main>\n')
    parts.append(f'<header class="art-hero"><div class="ah-k">{esc(eyebrow)}</div>'
                 f'<div class="ah-t">{esc(title)}</div>'
                 f'<div class="ah-s">{esc(dstr)}{(" · " + esc(subtitle)) if subtitle else ""}</div></header>\n')
    parts.append(body_html)
    parts.append(f'<hr class="rule"><p class="disc">{disc}</p>')
    parts.append('<p class="byline" style="margin:30px 0 4px;padding-top:16px;border-top:1px solid var(--line);'
                 'font-weight:700;color:var(--ink);font-size:14px">박철웅 기자 '
                 '<a href="mailto:joshpark.korea@gmail.com" style="font-weight:600">joshpark.korea@gmail.com</a></p>\n')
    parts.append('</main>\n')
    parts.append(FOOT)
    summary = complete_summary(meta.get("summary") or subtitle)
    return "".join(parts), title, summary



# ----------------------------- 지수 검산 가드(사고#12 재발 방지) -----------------------------
def _g_num(s):
    try:
        return float(str(s).replace(",", "").replace("\u2212", "-").replace("%", "").replace("$", "").strip())
    except Exception:
        return None

# 실데이터 종가와 본문 수치의 허용 편차. 잠정↔확정 종가 괴리(통상 0.01% 미만)는
# 흡수하되, 전혀 다른 지수 수치(오보)는 걸러내는 폭으로 잡는다.
# 장중 고·저가처럼 '종가가 아닌' 수치를 가리키는 수식어(사고#35, 2026-09-23 신설).
# 이 표현이 수치 주변에 있으면 종가 화이트리스트와 달라도 정상 서술로 본다.
# 배경: 9/23 마감호가 리드의 '장중 7,153.99'(종가 7,080.92 대비 +1.03%) 때문에
#       근접 검사에 걸려 미발행됐다. 기사 자체는 정확했고 검산기가 맥락을 몰랐다.
INTRADAY_MARKERS = (
    "장중", "고가", "저가", "최고", "최저", "고점", "저점", "터치", "찍", "돌파",
    "한때", "장 초반", "장초반", "장 막판", "개장", "오전", "오후", "상단", "하단",
    "연고점", "연저점", "52주", "까지", "치솟", "웃돌", "밑돌", "상회", "하회", "되돌",
)
# 장중 수치라도 종가에서 이만큼 넘게 벗어나면 오기로 보고 그대로 차단한다.
INTRADAY_TOL = 0.05   # 5%

IDX_TOL = 0.003    # 0.30%  (코스피 6,900 기준 약 21포인트)


def verify_index_figures(htmlstr, items, asof):
    """마감 기사 본문의 KOSPI/KOSDAQ 수치를 ticker(KIS) 실데이터와 검산.
    (A) 실데이터 종가가 본문에 존재하는지(전체), (B) 리드 문단의 지수 인근 수치가
    실데이터(종가·전일종가·등락포인트) 화이트리스트와 일치하는지 검사.
    반환: (ok, issues). ticker가 오늘자가 아니면 검산 생략(경고만)."""
    issues = []
    today = datetime.now(KST).strftime("%Y-%m-%d")
    if today not in str(asof):
        return True, [f"(경고) ticker asof({asof})가 오늘자가 아니라 검산을 건너뜀"]
    # 화이트리스트: 각 지수의 종가·(역산)전일종가·등락포인트
    white = []
    auth = {}
    for name in ("KOSPI", "KOSDAQ"):
        it = items.get(name) or {}
        ap = _g_num(it.get("value")); ac = _g_num(it.get("change"))
        if ap is None:
            continue
        auth[name] = (ap, ac)
        white.append(ap)
        if ac is not None and abs(1 + ac / 100) > 1e-6:
            prev = ap / (1 + ac / 100)
            white.append(prev); white.append(abs(ap - prev))
    if not auth:
        return True, ["(경고) ticker에 KOSPI/KOSDAQ 실데이터가 없어 검산 생략"]
    # (A) 존재 검사 — 실데이터 종가와 '충분히 가까운' 수치가 본문에 있으면 통과.
    # 사고#34(2026-08-27) 대응: 마감 발행(15:35)은 KRX 종가 확정 직후라, KIS가 아직
    # 잠정 종가를 주는 순간이 있다(8/27 KOSPI 잠정 6,911.70 → 확정 6,912.37, 편차 0.0097%).
    # AI는 웹에서 확인한 '확정' 종가를 쓰므로, 정확한 문자열 일치를 요구하면
    # 오히려 더 정확한 기사가 차단된다. 편차 IDX_TOL 이내면 확정 종가 반영으로 보고 통과시킨다.
    # 완화한 만큼 (C) 방향 검사로 사고#12(코스닥 방향 오류) 차단력을 보강한다.
    body_nums = [_g_num(x) for x in re.findall(r"\d{1,3}(?:,\d{3})*\.\d{2}", htmlstr)]
    body_nums = [v for v in body_nums if v is not None and v >= 50]
    for name, (ap, ac) in auth.items():
        pstr = f"{ap:,.2f}"
        if pstr in htmlstr:
            continue
        near = [v for v in body_nums if abs(v - ap) / max(ap, 1e-9) <= IDX_TOL]
        if near:
            best = min(near, key=lambda v: abs(v - ap))
            issues.append(f"(경고) {name}: 실데이터 {pstr} 대신 {best:,.2f} 표기 — "
                          f"편차 {abs(best - ap) / ap * 100:.3f}%, 확정 종가 반영으로 보고 통과")
            continue
        issues.append(f"{name}: 본문에 실데이터 종가 {pstr}에 근접한 수치가 없음"
                      f"(허용오차 {IDX_TOL * 100:.2f}%) — 웹 검색 수치로 대체됐을 가능성")
    # (B) 근접 검사 — 리드 문단 한정
    mlead = re.search(r'<p class="lead-para">(.*?)</p>', htmlstr, re.S)
    if mlead:
        lead = re.sub(r"<[^>]+>", " ", mlead.group(1))
        for name, kws in (("KOSPI", ("코스피", "KOSPI")), ("KOSDAQ", ("코스닥", "KOSDAQ"))):
            if name not in auth:
                continue
            # 주의: 아래 장중 예외 판정에 쓰는 종가(ap)는 반드시 '이 지수'의 값이어야 한다.
            # (A) 검사 루프의 ap를 그대로 쓰면 마지막 지수(KOSDAQ) 값이 새어 들어온다.
            ap = auth[name][0]
            # 사고#45(2026-12-04): 장중 허용 범위를 종가 ±5%가 아니라 '전일 종가~종가 구간 ±5%'로 본다.
            # 개장가 5,619.51(+1.83%)→종가 5,241.55(−5.01%)처럼 하루 중 크게 뒤집힌 날은
            # 개장가가 종가에서 7%나 벗어나지만 정상 서술이다.
            _ac = auth[name][1]
            _prev = (ap / (1 + _ac / 100)) if (_ac is not None and abs(1 + _ac / 100) > 1e-6) else ap
            _lo, _hi = min(ap, _prev) * (1 - INTRADAY_TOL), max(ap, _prev) * (1 + INTRADAY_TOL)
            for kw in kws:
                for m in re.finditer(re.escape(kw), lead):
                    seg = lead[m.end(): m.end() + 90]
                    # 사고#45: 다음 지수 키워드부터는 다른 지수의 서술이므로 이 지수의 인근 수치에서 제외
                    # (예: "코스피·코스닥은 … 코스피는 5,619.51로 개장" 에서 5,619.51이 코스닥 수치로 오인됨)
                    _nx = re.search(r"코스피|코스닥|KOSPI|KOSDAQ", seg)
                    if _nx:
                        seg = seg[:_nx.start()]
                    for cm in re.finditer(r"(\d{1,3}(?:,\d{3})*\.\d{2})", seg):
                        tail = seg[cm.end(): cm.end() + 1]
                        if tail in ("원", "%", "달", "p", "P"):
                            continue  # 종목가·퍼센트·포인트 표기 등 지수 레벨이 아닌 수치
                        cv = _g_num(cm.group(1))
                        if cv is None or cv < 50:
                            continue
                        if not any(abs(cv - w) / max(w, 1e-9) <= 0.005 for w in white):
                            # 장중 고·저가 서술이면 종가와 달라도 정상이다(사고#35).
                            # 수치 앞뒤(지수 키워드 이전 포함)를 넓게 보고 수식어를 찾는다.
                            _abs = m.end() + cm.start()
                            _ctx = lead[max(0, _abs - 40): _abs + len(cm.group(1)) + 20]
                            if (any(_k in _ctx for _k in INTRADAY_MARKERS)
                                    and _lo <= cv <= _hi):
                                issues.append(
                                    f"(경고) {name}: 리드의 '{kw}' 인근 수치 {cm.group(1)} — "
                                    f"장중 고·저가 표현으로 판단해 검산 제외"
                                    f"(종가 대비 {abs(cv - ap) / ap * 100:.2f}%)")
                                continue
                            issues.append(f"{name}: 리드의 '{kw}' 인근 수치 {cm.group(1)} — 실데이터와 불일치")
    # (C) 방향 검사 — 리드의 지수 등락률 부호가 실데이터와 반대면 차단(사고#12).
    # 등락 크기가 실데이터와 사실상 같은데 방향만 뒤집힌 경우만 잡는다.
    if mlead:
        for name, kws in (("KOSPI", ("코스피", "KOSPI")), ("KOSDAQ", ("코스닥", "KOSDAQ"))):
            if name not in auth:
                continue
            ap, ac = auth[name]
            if ac is None or abs(ac) < 0.01:
                continue
            for kw in kws:
                for m in re.finditer(re.escape(kw), lead):
                    seg = lead[m.end(): m.end() + 80]
                    pm = re.search(r"([+\-\u2212]?)\s*(\d+\.\d{1,2})\s*%", seg)
                    if not pm:
                        continue
                    mag = _g_num(pm.group(2))
                    if mag is None or abs(mag - abs(ac)) > 0.05:
                        continue          # 지수 등락률이 아닌 다른 수치 — 건너뜀
                    sign = pm.group(1)
                    if sign in ("-", "\u2212"):
                        body_dir = -1
                    elif sign == "+":
                        body_dir = 1
                    else:
                        # 부호가 없으면 '그 수치 바로 옆'의 서술어로만 방향을 판정한다.
                        # 문장 전체를 훑으면 뒤에 붙은 다른 지수의 서술어를 잘못 집는다
                        # (예: "코스피는 1.53% 상승한 …, 코스닥도 1.24% 하락해").
                        DOWN = r"(하락|내린|내려|밀린|밀려|급락|약세|떨어|하회|후퇴)"
                        UP = r"(상승|오른|올라|뛴|뛰어|급등|강세|상회|반등)"
                        after = seg[pm.end(): pm.end() + 12]
                        before = seg[max(0, pm.start() - 12): pm.start()]
                        body_dir = 0
                        for win in (after, before):
                            dn_ = re.search(DOWN, win)
                            up_ = re.search(UP, win)
                            if dn_ and (not up_ or dn_.start() < up_.start()):
                                body_dir = -1; break
                            if up_:
                                body_dir = 1; break
                        if body_dir == 0:
                            continue
                    if body_dir * ac < 0:
                        issues.append(
                            f"{name}: 리드 등락률 {sign}{mag}% 방향이 실데이터 {ac:+.2f}%와 반대 — 방향 오기")
                    break

    hard = [x for x in issues if not x.startswith("(경고)")]
    return (len(hard) == 0), issues


_SLASH_WD = re.compile(r"(?<![\d/.])(\d{1,2})/(\d{1,2})\s*\(([월화수목금토일])\)")

def _near_date(mo, dd, base_date, span=200):
    best = None
    for cy in (base_date.year - 1, base_date.year, base_date.year + 1):
        try:
            dt = datetime(cy, mo, dd)
        except ValueError:
            continue
        gap = abs((dt.date() - base_date.date()).days)
        if gap <= span and (best is None or gap < best[0]):
            best = (gap, dt)
    return best[1] if best else None

def fix_slash_weekdays(htmlstr, base_date):
    """사고#43: 표·본문의 'M/D(요일)' 요일을 달력 계산값으로 결정적 교정(날짜는 불변). 반환 (html, 교정목록)."""
    fixes = []
    def _sub(m):
        mo, dd, wk = int(m.group(1)), int(m.group(2)), m.group(3)
        if not (1 <= mo <= 12):
            return m.group(0)
        dt = _near_date(mo, dd, base_date)
        if dt is None or WEEKDAY_KR[dt.weekday()] == wk:
            return m.group(0)
        c = WEEKDAY_KR[dt.weekday()]
        fixes.append(f"'{m.group(0)}' → '({c})'로 요일 자동 정정({dt:%Y-%m-%d})")
        return m.group(0).replace(f"({wk})", f"({c})")
    parts = re.split(r"(<svg.*?</svg>)", htmlstr, flags=re.S)
    return "".join(p if p.startswith("<svg") else _SLASH_WD.sub(_sub, p) for p in parts), fixes

def fix_weekday_mismatches(htmlstr, base_date):
    """요일'만' 틀린 날짜 병기를 실제 달력 요일로 결정적 교정(2026-07-08 신설).
    재생성 피드백으로도 AI의 요일 계산 오류가 반복(두더지 게임)돼, 마지막 단계에서
    괄호 속 요일 글자만 계산값으로 치환한다. 날짜 자체·이벤트 서술은 건드리지 않으며,
    존재하지 않는 날짜는 교정하지 않는다(검산이 그대로 차단). 반환: (html, 교정목록)."""
    fixes = []
    pat = re.compile(
        r"(?:(\d{4})년\s*)?(\d{1,2})월\s*(\d{1,2})일\s*"
        r"(?:\(([월화수목금토일])\)|([월화수목금토일])요일)")

    def _actual(y, mo, dd):
        cand_years = [int(y)] if y else [base_date.year - 1, base_date.year, base_date.year + 1]
        best = None
        for cy in cand_years:
            try:
                dt = datetime(cy, mo, dd)
            except ValueError:
                continue
            gap = abs((dt.date() - base_date.date()).days)
            if (y or gap <= 200) and (best is None or gap < best[0]):
                best = (gap, dt)
        return best[1] if best else None

    def _sub(m):
        y, mo, dd = m.group(1), int(m.group(2)), int(m.group(3))
        stated = m.group(4) or m.group(5)
        # 후보 연도 중 하나라도 표기 요일과 일치하면 정상 → 유지(검산과 동일한 관용)
        cand_years = [int(y)] if y else [base_date.year - 1, base_date.year, base_date.year + 1]
        for cy in cand_years:
            try:
                dt = datetime(cy, mo, dd)
            except ValueError:
                continue
            if (y or abs((dt.date() - base_date.date()).days) <= 200) and WEEKDAY_KR[dt.weekday()] == stated:
                return m.group(0)
        dt = _actual(y, mo, dd)
        if dt is None:
            return m.group(0)  # 존재하지 않는 날짜 등 — 교정 불가(검산이 차단)
        correct = WEEKDAY_KR[dt.weekday()]
        fixes.append(f"'{m.group(0).strip()}' → 요일 '{stated}'을 '{correct}'로 자동 정정({dt.year}-{mo:02d}-{dd:02d})")
        if m.group(4):
            return m.group(0).replace(f"({stated})", f"({correct})")
        return m.group(0).replace(f"{stated}요일", f"{correct}요일")

    htmlstr = pat.sub(_sub, htmlstr)
    htmlstr, _sf = fix_slash_weekdays(htmlstr, base_date)   # 사고#43
    return htmlstr, fixes + _sf


def _valid_date(y, mo, dd):
    try:
        datetime(y, mo, dd); return True
    except ValueError:
        return False


def verify_event_weekdays(htmlstr, base_date):
    """본문의 'M월 D일(요일)' / 'M월 D일 요일' 병기가 실제 달력과 일치하는지 검산.
    (사고#14: SK하이닉스 '7월 10일 목요일 실적발표' 오보 — 실제 10일은 금요일이며
    해당일은 나스닥 ADR 상장일. 요일 불일치는 AI가 일정을 지어냈다는 강한 신호다.)
    연도 미표기 시 발행일 연도를 쓰되, 연말·연초 경계는 ±6개월 근접 연도로 해석.
    반환: (ok, issues)."""
    issues = []
    text = re.sub(r"<[^>]+>", " ", htmlstr)
    pat = re.compile(
        r"(?:(\d{4})년\s*)?(\d{1,2})월\s*(\d{1,2})일\s*"
        r"(?:\(([월화수목금토일])\)|([월화수목금토일])요일)")
    for m in pat.finditer(text):
        y, mo, dd = m.group(1), int(m.group(2)), int(m.group(3))
        wk = m.group(4) or m.group(5)
        cand_years = [int(y)] if y else [base_date.year - 1, base_date.year, base_date.year + 1]
        dts = []
        for cy in cand_years:
            try:
                dt = datetime(cy, mo, dd)
            except ValueError:
                continue
            gap = abs((dt.date() - base_date.date()).days)
            if y or gap <= 200:  # 연도 명시 시 그대로, 미표기 시 근접 후보만(반년 경계 ±약 3주 관용)
                dts.append((gap, dt))
        if not dts:
            if y:  # 연도까지 명시했는데 달력에 없는 날짜
                issues.append(f"존재하지 않는 날짜: '{m.group(0).strip()}'")
            elif not any(True for cy in cand_years
                         for _ in [0] if _valid_date(cy, mo, dd)):
                issues.append(f"존재하지 않는 날짜: '{m.group(0).strip()}'")
            continue  # 원거리 날짜는 연도 추정이 불확실해 판정 보류
        # 연도 미표기 시 후보 중 '하나라도' 요일이 맞으면 통과(모호성은 관용)
        if any(WEEKDAY_KR[dt.weekday()] == wk for _, dt in dts):
            continue
        dts.sort()
        dt = dts[0][1]
        issues.append(
            f"날짜-요일 불일치: '{m.group(0).strip()}' — {dt.year}년 {mo}월 {dd}일의 실제 요일은 "
            f"'{WEEKDAY_KR[dt.weekday()]}'. 일정 자체가 잘못됐을 가능성(웹 검색 재확인 필요)")
    for m in _SLASH_WD.finditer(text):   # 사고#43: 'M/D(요일)' 형식(수급표 등)
        mo, dd, wk = int(m.group(1)), int(m.group(2)), m.group(3)
        dt = _near_date(mo, dd, base_date) if 1 <= mo <= 12 else None
        if dt is not None and WEEKDAY_KR[dt.weekday()] != wk:
            issues.append(f"날짜-요일 불일치: '{m.group(0)}' — {dt:%Y-%m-%d}의 실제 요일은 '{WEEKDAY_KR[dt.weekday()]}'")
    return (len(issues) == 0), issues

# ----------------------------- manifest / build -----------------------------
def update_manifest(date_str, time_str, mode, title, summary, relfile, tag="데일리"):
    with open(MANIFEST, encoding="utf-8") as f:
        man = json.load(f)
    issues = man.setdefault("issues", [])
    # 같은 파일(=같은 날짜·모드)이면 갱신
    existing = next((it for it in issues if it.get("file") == relfile), None)
    if existing:
        existing.update({"date": date_str, "time": time_str, "tag": tag,
                         "title": title, "summary": summary})
        no = existing.get("no")
    else:
        no = max([it.get("no", 0) for it in issues] + [0]) + 1
        issues.append({"no": no, "date": date_str, "time": time_str, "tag": tag,
                       "title": title, "summary": summary, "file": relfile})
    with open(MANIFEST, "w", encoding="utf-8") as f:
        json.dump(man, f, ensure_ascii=False, indent=2)
    return no


def rebuild_site():
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "build_site.py")],
                       cwd=ROOT, capture_output=True, text=True)
    sys.stdout.write(r.stdout)
    if r.returncode != 0:
        sys.stderr.write(r.stderr)
    return r.returncode == 0


# ----------------------------- selftest -----------------------------
def selftest(token, key, sec):
    print("=== daily_news 자가진단 ===")
    print("KIS 키:", "있음" if (key and sec) else "없음")
    print("ANTHROPIC_API_KEY:", "있음" if os.environ.get("ANTHROPIC_API_KEY", "").strip() else "없음(→템플릿 모드)")
    print("토큰:", "발급 성공" if token else "발급 실패/없음")
    print("ECOS_API_KEY:", "있음" if os.environ.get("ECOS_API_KEY", "").strip() else "없음(→한은 공식 통계 생략)")
    items, asof = load_ticker()
    print("ticker.json:", f"{len(items)}종 수신" if items else "없음/실패", "| asof:", asof)
    if token:
        now = datetime.now(KST)
        print("오늘 거래일?:", trading_day(now, token, key, sec))
        up = fetch_fluctuation(token, key, sec, "0", 3)
        print("등락률 상위:", "OK " + ", ".join(x["name"] for x in up) if up else "실패(섹션 생략됨)")
        dn = fetch_fluctuation(token, key, sec, "1", 3)
        print("등락률 하위:", "OK" if dn else "실패(섹션 생략됨)")
        vol = fetch_value_rank(token, key, sec, 3)
        print("거래대금 상위:", "OK " + ", ".join(x["name"] for x in vol) if vol else "실패(섹션 생략됨)")
        fl = fetch_investors(token, key, sec)
        print("수급(외국인/기관):", "OK" if fl else "실패(섹션 생략됨)")
    print("=== 끝 (파일은 만들지 않았습니다) ===")


# ----------------------------- main -----------------------------
def main():
    args = [a for a in sys.argv[1:]]
    mode = "close"
    for a in args:
        if a in ("open", "close"):
            mode = a
    force = "--force" in args
    do_selftest = "--selftest" in args

    key = os.environ.get("KIS_APP_KEY", "").strip()
    sec = os.environ.get("KIS_APP_SECRET", "").strip()
    token = None
    if key and sec:
        try:
            token = kis_token(key, sec)
        except Exception as e:
            sys.stderr.write(f"[kis] 토큰 발급 실패: {e}\n")

    if do_selftest:
        selftest(token, key, sec)
        return 0

    now = datetime.now(KST)
    # 발행 시간 가드: '마감'은 15:00 이후에만(13:17 같은 조기 마감 방지). 예약 15:35은 정상 통과.
    # 개장 브리핑은 당일 재실행 허용(데이터 보정 목적). --force로 우회 가능.
    if not force and mode == "close" and now.hour < 15:
        print(f"[daily_news] 마감 기사는 15:00 KST 이후에만 발행합니다(현재 {now:%H:%M}). 발행하지 않고 종료. (--force로 강제 가능)")
        return 0
    ok, why = (True, "강제") if force else trading_day(now, token, key, sec)
    print(f"[daily_news] {now:%Y-%m-%d %H:%M KST} · mode={mode} · 거래일판정={ok}({why})")
    if not ok:
        print("[daily_news] 휴장일 — 생성하지 않고 종료")
        return 0

    # ── 조기 중복 가드(2026-09-14 신설) ──────────────────────────────────
    # 같은 날짜·모드 기사가 이미 있으면 '여기서' 끝낸다.
    # 기존에는 이 판정이 AI 생성 '뒤'에 있어서, 재실행할 때마다 기사를 다 만들어
    # 놓고 버렸다(2026-09-08 10:28 런: 5분 22초를 쓰고 폐기). Anthropic 크레딧과
    # KIS 일일 호출량이 그대로 새던 지점이라 생성 앞으로 끌어올린다.
    # 뒤쪽 가드는 FORCE_REGEN=1 일 때의 '폴백 보호'만 남긴다.
    _fname_early = f'{now:%Y-%m-%d}-{mode}.html'
    _abs_early = os.path.join(NEWS_DIR, _fname_early)
    if os.path.exists(_abs_early):
        try:
            with open(_abs_early, encoding="utf-8") as _ef:
                _prev_early = _ef.read()
        except Exception:
            _prev_early = ""
        if "INVEST_STORY_LOCKED" in _prev_early:
            print(f"[lock] newsletters/{_fname_early} 잠금(LOCKED) — 생성 전에 종료합니다"
                  f"(수동 확정본 보호 · AI 호출 없음).")
            return 0
        if os.environ.get("FORCE_REGEN", "").strip() != "1":
            print(f"[guard] newsletters/{_fname_early} 이미 존재 — 중복/지연 재실행으로 판단해 "
                  f"생성 전에 종료합니다(AI 호출·KIS 조회 없음). "
                  f"강제로 덮어쓰려면 FORCE_REGEN=1 환경변수를 주세요.")
            return 0
        print(f"[guard] newsletters/{_fname_early} 존재하나 FORCE_REGEN=1 — 재생성을 진행합니다.")

    items, asof = load_ticker()
    if not items:
        sys.stderr.write("[daily_news] ticker.json 비어있음 — update_ticker.py를 먼저 실행하세요\n")
        return 1
    try:  # 미국 국채금리 상시 수록(독자 피드백 반영, 2026-07-07) — 실패해도 발행 영향 없음
        items.update(fetch_us_yields())
    except Exception as _e:
        sys.stderr.write(f"[yh] 국채금리 수집 실패(계속 진행): {_e}\n")
    try:   # 사고#42: 유가 간밤 정산가 · 확정 수급 이력
        fetch_oil_settle()
    except Exception as _e:
        sys.stderr.write(f"[oil] 정산가 경고(무시): {_e}\n")
    try:
        build_flow_facts(now, mode)
    except Exception as _e:
        sys.stderr.write(f"[flow-hist] 확정 수급 경고(무시): {_e}\n")
    try:   # 한국은행 ECOS 공식 통계(기준금리·국고채·환율·물가)
        build_ecos_facts(now)
    except Exception as _e:
        sys.stderr.write(f"[ecos] 경고(무시): {str(_e).replace(os.environ.get('ECOS_API_KEY','~~none~~'), '***')}\n")
    try:   # 사고#43: 미 지수 일간·주간 등락(‘주간’ 혼용 방지)
        fetch_us_index_week()
    except Exception as _e:
        sys.stderr.write(f"[idx-week] 경고(무시): {_e}\n")

    if mode == "open":
        dji = fmp_index("^DJI", os.environ.get("FMP_API_KEY", "").strip()) or yahoo_index("^DJI")
        if dji:
            items["다우존스"] = dji
            print(f"[daily_news] 다우존스 종가 확보: {dji['value']}({dji['change']})")
        else:
            print("[daily_news] 다우존스 종가 미확보(FMP·야후) — AI가 web_search로 채움")

    rank_up = rank_dn = flows = vol = us_movers = crypto = None
    if mode == "open":
        _fk = os.environ.get("FMP_API_KEY", "").strip()
        _base = fetch_us_movers(_fk, 6) or fetch_us_movers_free(6)   # FMP 실패 시 무료(야후) 경로
        _news = fetch_most_mentioned_us(_fk) or fetch_trending_us()   # FMP 뉴스 실패 시 야후 트렌딩
        us_movers = combine_us_focus(_base, _news, 5)   # 거래대금4 + 픽1(겹치면 거래대금5위)
        # 사고#40: 목록의 등락률(+2.92%)과 종목 표의 등락률(+2.87%)이 달랐던 건 — 표와 같은 시세로 정합화
        try:
            if us_movers:
                _q = fmp_quotes([m["symbol"] for m in us_movers], _fk)
                _USQ.update(_q)
                for _m in us_movers:
                    _d = _q.get(str(_m.get("symbol", "")).upper())
                    if _d and _d.get("chg"):
                        if _d["chg"] != _m.get("chg"):
                            print(f"[us_movers] {_m['symbol']} 등락률 정합화 {_m.get('chg')} → {_d['chg']} (종목 표와 같은 공식 시세)")
                        _m["chg"] = _d["chg"]
                        if _d.get("c") and _d["c"] != "—":
                            _m["price"] = _d["c"]
                        if _d.get("vol") and _d["vol"] != "—":
                            _m["vol"] = _d["vol"]
                        if _d.get("pc") and _d["pc"] != "—":
                            _m["pc"] = _d["pc"]
        except Exception as _e:
            sys.stderr.write(f"[us_movers] 시세 정합화 경고(무시): {_e}\n")
        print(f"[daily_news] 미국주목종목={'O' if us_movers else 'X'} "
              f"(거래대금4+픽1, 픽={_news.get('symbol') if _news else '-'})")
    crypto = fetch_crypto_movers(os.environ.get("TWELVEDATA_API_KEY", "").strip(),
                                 fx_fallback=(items.get("USD/KRW") or {}).get("value"))
    print(f"[daily_news] 암호화폐={'O' if crypto else 'X'}")
    update_kimchi_history(crypto, mode)
    update_fx_history(items, mode)   # 사고#37: 레벨 판단 재료 축적
    if token:
        if mode == "close":
            topcap = fetch_topcap_codes(token, key, sec, 100)   # 시총 상위 100위 집합
            rank_up = fetch_fluctuation(token, key, sec, "0", 5, allow=topcap)
            rank_dn = fetch_fluctuation(token, key, sec, "1", 5, allow=topcap)
            vol = fetch_value_rank(token, key, sec, 5)
            flows = fetch_investors(token, key, sec)
            print(f"[daily_news] 시총상위100={'O' if topcap else 'X'} 거래대금상위={'O' if vol else 'X'} 등락상위={'O' if rank_up else 'X'} "
                  f"등락하위={'O' if rank_dn else 'X'} 수급={'O' if flows else 'X'}")

    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    htmlstr = title = summary = None
    if api_key:
        try:
            meta = compose_with_claude(api_key, mode, now, items, asof, vol, rank_up, rank_dn, flows, us_movers, crypto)
            try:
                meta["body_html"] = inject_stock_tables(meta["body_html"], token, key, sec)
            except Exception as e:
                sys.stderr.write(f"[stock] 종목표 삽입 경고: {e}\n")
            try:
                meta["body_html"] = inject_crypto_table(meta["body_html"], crypto)
            except Exception as e:
                sys.stderr.write(f"[crypto] 코인표 삽입 경고: {e}\n")
            try:
                meta["body_html"] = inject_charts(meta["body_html"], mode, items, rank_up, rank_dn, vol, us_movers, crypto)
            except Exception as e:
                sys.stderr.write(f"[charts] 자동 차트 삽입 경고: {e}\n")
            try:
                meta["body_html"] = inject_section_cards(meta["body_html"])
            except Exception as e:
                sys.stderr.write(f"[cards] 섹션 요약 카드 삽입 경고: {e}\n")
            htmlstr, title, summary = render_ai(mode, now, meta)
            print(f"[daily_news] Claude API 작성 완료 · 제목: {title}")
        except Exception as e:
            sys.stderr.write(f"[ai] Claude 작성 실패 — 템플릿으로 폴백: {e}\n")
    else:
        print("[daily_news] ANTHROPIC_API_KEY 없음 — 템플릿 모드(숫자 위주)")

    used_ai = htmlstr is not None
    # ── 현재·전망·트리거 박스 점검(사고#39, 2026-11-09) ─────────────────
    # 운영자 지시: "앞으로 항상 현재 상태와 전망, 전망에 대한 트리거도 함께".
    # 빠진 섹션이 있으면 그 목록을 정정 지시로 되먹여 1회만 재작성한다.
    # 재작성으로도 못 채우면 발행은 하되 ::warning::으로 남긴다(과한 게이트로 미발행된 사고#34·#35 교훈).
    if used_ai and os.environ.get("SKIP_OUTLOOK_CHECK", "").strip() != "1":
        try:
            _olok, _oliss = verify_outlook_blocks(htmlstr)
            for _m in _oliss:
                print(f"[verify] {_m}")
            if not _olok:
                print("[verify] 현재·전망·트리거 박스 누락 — 1회 자동 재생성 시도(사고#39)")
                _note_o = ("직전 초안에서 다음 섹션에 '현재·전망·트리거' 박스(div.outlook)가 빠졌거나 불완전했습니다: "
                           + " / ".join(_oliss)
                           + " — 모든 섹션 끝(takeaway 바로 앞)에 규칙 2-1 형식의 박스를 넣으세요. "
                             "그 외 본문 구성·수치·품질은 그대로 유지합니다.")
                _mo = compose_with_claude(api_key, mode, now, items, asof, vol, rank_up, rank_dn,
                                          flows, us_movers, crypto, correction_note=_note_o)
                for _fn, _args in ((inject_stock_tables, (token, key, sec)),
                                   (inject_crypto_table, (crypto,)),
                                   (inject_charts, (mode, items, rank_up, rank_dn, vol, us_movers, crypto)),
                                   (inject_section_cards, ())):
                    try:
                        _mo["body_html"] = _fn(_mo["body_html"], *_args)
                    except Exception as _e:
                        sys.stderr.write(f"[regen-outlook] {_fn.__name__} 경고: {_e}\n")
                _ho, _to, _so = render_ai(mode, now, _mo)
                _olok2, _oliss2 = verify_outlook_blocks(_ho)
                for _m in _oliss2:
                    print(f"[verify] (재생성) {_m}")
                if len(_oliss2) < len(_oliss):
                    htmlstr, title, summary = _ho, _to, _so
                    print(f"[verify] 재생성본 채택(누락 {len(_oliss)}→{len(_oliss2)})")
                if _oliss2:
                    print("::warning title=현재·전망·트리거 박스 누락::" + " / ".join(_oliss2 if len(_oliss2) < len(_oliss) else _oliss))
        except Exception as _e:
            sys.stderr.write(f"[outlook] 점검/재생성 경고(무시): {_e}\n")
    # ── 수치 일관성 점검(사고#40) — 교정 가능한 것은 교정, 나머지는 경고 ─────────
    if used_ai:
        try:
            htmlstr, _nmsgs = fix_stock_pct_consistency(htmlstr)
            # 박스 트리거 줄의 '트리거:' 중복 제거(CSS가 '🎯 트리거 ·'를 이미 붙임)
            htmlstr = re.sub(r'(<span class="trg">)\s*(?:🎯\s*)?트리거\s*[:：]\s*', r'\1', htmlstr)
            for _m in _nmsgs:
                print(f"[verify] {_m}")
            _warns = [m for m in _nmsgs if m.startswith("(경고) 달러")]
            if _warns:
                print("[verify] 단위 혼용 발견 — 바로 아래 숫자 교열 단계에서 자동 환산(사고#41)")
        except Exception as _e:
            sys.stderr.write(f"[num] 수치 일관성 점검 경고(무시): {_e}\n")
        # ── 사고#42: 연속 일수 결정적 교정 · 유가 기준 안내 ──
        try:
            htmlstr, _fmsgs = fix_flow_streaks(htmlstr)
            for _m in _fmsgs:
                print(f"[flow-fix] {_m}")
            # 사고#43: 'M/D(요일)' 요일 · 일간/주간 혼용 · 가이던스 상·하단
            htmlstr, _wmsgs = fix_slash_weekdays(htmlstr, now)
            htmlstr, _dmsgs = fix_daily_weekly_mixups(htmlstr)
            htmlstr, _gmsgs = fix_guidance_bounds(htmlstr)
            for _m in _wmsgs + _dmsgs + _gmsgs:
                print(f"[fix43] {_m}")
            htmlstr = add_oil_note(htmlstr)
        except Exception as _e:
            sys.stderr.write(f"[flow-fix] 경고(무시): {_e}\n")
        # ── 숫자 교열(사고#41) — '$N억' 결정적 환산 → AI 교열(웹검색 없음) → 문맥 일치 자리만 교체 ──
        try:
            htmlstr, _umsgs = fix_usd_eok_notation(htmlstr)
            for _m in _umsgs:
                print(f"[num-fix] {_m}")
            if api_key and os.environ.get("NUM_AUDIT", "1").strip() != "0":
                _facts = _ai_user_prompt(mode, now, items, asof, vol, rank_up, rank_dn, flows,
                                         us_movers, crypto).split("[작성 지침]")[0]
                _fixes, _notes = numeric_audit_fixes(api_key, _facts, htmlstr)
                htmlstr, _done, _skip = apply_numeric_fixes(htmlstr, _fixes)
                if summary:
                    for _f in _fixes:
                        _w, _r = str(_f.get("wrong", "")), str(_f.get("right", ""))
                        if _w and _r and _w in summary and re.search(r"\d", _w):
                            summary = summary.replace(_w, _r)
                for _m in _done:
                    print(f"[num-audit] 교정 {_m}")
                for _m in _skip + _notes:
                    print(f"[num-audit] 보류 {_m}")
                if _done:
                    print("::notice title=숫자 교열 교정::" + " / ".join(_done)[:900])
                if _skip or _notes:
                    print("::warning title=숫자 교열 확인 필요::" + " / ".join(_skip + _notes)[:900])
                htmlstr, _n2 = fix_stock_pct_consistency(htmlstr)   # 교정 후 재확인
                for _m in _n2:
                    print(f"[verify] (교열 후) {_m}")
        except Exception as _e:
            sys.stderr.write(f"[num-audit] 숫자 교열 경고(무시): {_e}\n")
    if htmlstr is None:
        htmlstr, title, summary = build_html(mode, now, items, asof, rank_up, rank_dn, flows)

    os.makedirs(NEWS_DIR, exist_ok=True)
    fname = f'{now:%Y-%m-%d}-{mode}.html'
    relfile = f'newsletters/{fname}'
    abspath = os.path.join(NEWS_DIR, fname)

    # ── 수동 확정 기사 보호 (재발 방지) ───────────────────────────────
    # 증상: 지연·중복 크론으로 같은 날 close가 한 번 더 돌면, 손본 긴 기사를
    #       짧은 자동본으로 덮어써 버린다(예: 23:45 재실행).
    prev = None
    if os.path.exists(abspath):
        try:
            with open(abspath, encoding="utf-8") as _pf:
                prev = _pf.read()
        except Exception:
            prev = None
    if prev is not None:
        # (1)(2) 잠금·멱등성 판정은 위쪽 '조기 중복 가드'로 이동했다(2026-09-14).
        #        생성 전에 끊어야 AI 크레딧이 새지 않는다. 여기까지 왔다는 건
        #        파일이 없었거나 FORCE_REGEN=1 이라는 뜻이다.
        # (3) 폴백 보호: 강제 재생성이어도 AI 실패(짧은 템플릿)면 더 긴 기존 파일을 보존
        if (not used_ai) and len(htmlstr) < len(prev):
            print(f"[guard] 강제 재생성이나 AI 작성 실패(템플릿) — 더 긴 기존 파일을 보존합니다: {relfile}")
            return 0

    # ── 품질 게이트(사고#8 재발 방지) ──────────────────────────────
    # 개장/마감은 '분석 본문'이 핵심이라, 재시도로도 AI가 못 살아난 경우(주로 ANTHROPIC 잔액 소진)
    # 짧은 템플릿(숫자만)을 그대로 자동발행하지 않는다. 런을 실패(비0)시켜 운영자에게 알리고,
    # 수동 상세본(인수인계서 12.3)으로 가게 한다. 의도된 템플릿 발행/테스트는 ALLOW_TEMPLATE=1.
    allow_template = os.environ.get("ALLOW_TEMPLATE", "").strip() == "1"
    if (not used_ai) and mode in ("open", "close") and not allow_template:
        sys.stderr.write(
            f"[ALERT] AI 작성 실패 → {mode} 템플릿(간단본) 자동발행 중단({now:%Y-%m-%d}). "
            "수동 상세본 발행 필요(인수인계서 12.3). "
            "원인 점검: ANTHROPIC_API_KEY 잔액/일시오류. "
            "의도된 템플릿 발행이면 ALLOW_TEMPLATE=1 로 재실행.\n")
        return 2

    # ── 지수 검산 게이트(사고#12: 42호 코스닥 방향 오류 재발 방지) ─────────
    # 마감 기사는 KOSPI/KOSDAQ 수치가 ticker(KIS) 실데이터와 일치해야 발행된다.
    # 불일치 시 발행을 중단(비0)하고 로그로 상세를 남긴다. 우회: ALLOW_UNVERIFIED=1
    if used_ai and mode == "close" and os.environ.get("ALLOW_UNVERIFIED", "").strip() != "1":
        _ok, _issues = verify_index_figures(htmlstr, items, asof)
        for _msg in _issues:
            print(f"[verify] {_msg}")
        if not _ok:
            sys.stderr.write(
                f"[ALERT] 지수 검산 실패 → {mode} 발행 중단({now:%Y-%m-%d}). "
                "본문 KOSPI/KOSDAQ 수치가 KIS/ticker 실데이터와 불일치. "
                "확인 후 재실행하거나, 의도된 경우 ALLOW_UNVERIFIED=1 로 우회.\n")
            return 2

    # ── 환율 서술 점검(사고#37, 2026-10-13) — 경고만, 발행은 막지 않는다 ─────
    # 10/13 개장호가 두 달래 최저권(1,334.5원)을 "고환율 부담·원화 약세 지속"으로 적고
    # 증시 리스크 요인으로 올린 건에 대한 2차 방어. 1차 방어는 프롬프트에 넘기는
    # 'USD/KRW 레벨 맥락'이다. 여기서 발행을 중단시키지 않는 이유는 사고#34·#35에서
    # 과한 게이트가 '맞는 기사'를 미발행시킨 전례가 있기 때문이다.
    if used_ai:
        try:
            _fxok, _fxiss = verify_fx_narrative(htmlstr, items)
            for _msg in _fxiss:
                print(f"[verify] {_msg}")
            if not _fxok:
                print("::warning title=환율 서술 점검::"
                      + " / ".join(m for m in _fxiss if not m.startswith("(경고)")))
                sys.stderr.write("[WARN-FX] 환율 서술이 레벨·추세와 어긋납니다 — "
                                 "발행은 진행하되 본문 확인 필요(사고#37).\n")
        except Exception as _e:
            sys.stderr.write(f"[fx] 환율 서술 점검 경고(무시): {_e}\n")

    # ── 날짜-요일 검산 게이트(사고#14: SK하이닉스 일정 오보 재발 방지) ─────────
    # 본문의 '날짜(요일)' 병기가 실제 달력과 불일치하면 일정 자체를 지어냈을
    # 가능성이 높으므로 발행을 중단한다(개장·마감 공통). 우회: ALLOW_UNVERIFIED=1
    if used_ai and os.environ.get("ALLOW_UNVERIFIED", "").strip() != "1":
        _ok2, _issues2 = verify_event_weekdays(htmlstr, now)
        for _msg in _issues2:
            print(f"[verify] {_msg}")
        if not _ok2:
            # ── 자동 재생성 1회(사고#14 만성화 대응, 2026-07-08) ─────────────
            # 같은 요일 오류가 3일 연속 반복 → 규칙만으로는 부족. 검산이 잡아낸
            # 오류 내용을 '정정 지시'로 프롬프트에 되먹여 1회 재작성한다.
            print("[verify] 날짜-요일 검산 실패 — 오류 피드백을 포함해 1회 자동 재생성 시도")
            _note = ("직전 초안에서 다음 날짜-요일 오류가 확인되었습니다: " + " / ".join(_issues2)
                     + " — 해당 일정의 실제 날짜·요일과 이벤트 성격(실적발표/상장/공시 등)을 web_search로 "
                       "재확인해 바로잡고, 확인되지 않으면 구체 날짜·요일 표기를 제거하세요. "
                       "그 외 본문 구성과 품질은 그대로 유지합니다.")
            try:
                _meta2 = compose_with_claude(api_key, mode, now, items, asof, vol, rank_up,
                                             rank_dn, flows, us_movers, crypto, correction_note=_note)
                try:
                    _meta2["body_html"] = inject_stock_tables(_meta2["body_html"], token, key, sec)
                except Exception as _e:
                    sys.stderr.write(f"[regen] 종목표 경고: {_e}\n")
                try:
                    _meta2["body_html"] = inject_crypto_table(_meta2["body_html"], crypto)
                except Exception as _e:
                    sys.stderr.write(f"[regen] 코인표 경고: {_e}\n")
                try:
                    _meta2["body_html"] = inject_charts(_meta2["body_html"], mode, items, rank_up, rank_dn, vol, us_movers, crypto)
                except Exception as _e:
                    sys.stderr.write(f"[regen] 차트 경고: {_e}\n")
                try:
                    _meta2["body_html"] = inject_section_cards(_meta2["body_html"])
                except Exception as _e:
                    sys.stderr.write(f"[regen] 카드 경고: {_e}\n")
                _h2, _t2, _s2 = render_ai(mode, now, _meta2)
                _rok, _riss = verify_event_weekdays(_h2, now)
                for _msg in _riss:
                    print(f"[verify] (재생성) {_msg}")
                if _rok and mode == "close":
                    _rok, _riss_i = verify_index_figures(_h2, items, asof)
                    for _msg in _riss_i:
                        print(f"[verify] (재생성) {_msg}")
                if not _rok:
                    # ── 최후 교정: 요일 글자만 결정적으로 정정(날짜·서술 불변) ──
                    _fixed, _fixes = fix_weekday_mismatches(_h2, now)
                    if _fixes:
                        for _f in _fixes:
                            print(f"[verify-fix] {_f}")
                        _rok, _riss3 = verify_event_weekdays(_fixed, now)
                        for _msg in _riss3:
                            print(f"[verify] (교정 후) {_msg}")
                        if _rok and mode == "close":
                            _rok, _riss3i = verify_index_figures(_fixed, items, asof)
                            for _msg in _riss3i:
                                print(f"[verify] (교정 후) {_msg}")
                        if _rok:
                            _h2 = _fixed
                            print("[daily_news] 요일 자동 정정 후 검산 통과")
                if _rok:
                    htmlstr, title, summary = _h2, _t2, _s2
                    _ok2 = True
                    print(f"[daily_news] 재생성 성공 · 제목: {title}")
            except Exception as _e:
                sys.stderr.write(f"[regen] 재생성 실패: {_e}\n")
            # 재생성 자체가 예외로 죽은 경우: 원본에라도 요일 교정을 시도
            if not _ok2:
                _fixed0, _fixes0 = fix_weekday_mismatches(htmlstr, now)
                if _fixes0:
                    for _f in _fixes0:
                        print(f"[verify-fix] (원본) {_f}")
                    _rok0, _riss0 = verify_event_weekdays(_fixed0, now)
                    if _rok0 and mode == "close":
                        _rok0, _ = verify_index_figures(_fixed0, items, asof)
                    if _rok0:
                        htmlstr = _fixed0
                        _ok2 = True
                        print("[daily_news] (원본) 요일 자동 정정 후 검산 통과")
        if not _ok2:
            sys.stderr.write(
                f"[ALERT] 날짜-요일 검산 실패(재생성 포함) → {mode} 발행 중단({now:%Y-%m-%d}). "
                "본문에 실제 달력과 다른 요일 병기가 있음(일정 오보 가능성). "
                "확인 후 재실행하거나, 의도된 경우 ALLOW_UNVERIFIED=1 로 우회.\n")
            return 2

    with open(abspath, "w", encoding="utf-8") as f:
        f.write(htmlstr)
    print(f"[daily_news] 기사 작성: {relfile}")

    no = update_manifest(now.strftime("%Y-%m-%d"), now.strftime("%H:%M"), mode, title, summary, relfile)
    print(f"[daily_news] manifest 등록: 제{no}호 (데일리)")

    if rebuild_site():
        print("[daily_news] index.html 재생성 완료")
    else:
        sys.stderr.write("[daily_news] build_site 실패\n"); return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
