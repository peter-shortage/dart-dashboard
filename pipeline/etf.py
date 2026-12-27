"""ETF · 수급 수집: 어떤 ETF가 종목을 담고 있는지, ETF 설정·환매로 생긴 매매, 투자자별 순매수.

데이터 출처
- ETF 일별 상장좌수·NAV·순자산: KRX Open API (etp/etf_bydd_trd, .env 의 KRX_API_KEY)
  → KRX Open API 사이트에서 '증권상품 > ETF 일별매매정보' 서비스 이용 신청이 돼 있어야 함
- ETF 구성종목(PDF), 투자자별 순매수: pykrx (KRX 정보데이터시스템, .env 의 KRX_ID·KRX_PW 로그인)

계산
- 1주당 보유 = PDF 계약수(1CU당 주식 수) × NAV ÷ PDF 금액 합계(1CU 평가액)
- ETF 보유 주식 = 상장좌수 × 1주당 보유
- 설정·환매 영향 = 상장좌수 변화 × 전날 1주당 보유
- 리밸런싱 = 보유 주식 변화 − 설정·환매 영향 (액티브 ETF의 종목 교체, 지수 정기변경 등)

결과: docs/data/etf/종목코드.json, 보유 ETF 목록 캐시: data/raw/etf/holders_종목코드.json
"""
import os
import time
from datetime import date, datetime, timedelta

import requests

from .common import RAW, SITE, env, http_get, now_kst, read_json, write_json
from .krx import load_prices

HOST = "data-dbg.krx.co.kr/svc/apis/etp/etf_bydd_trd"
CACHE = RAW / "etf"
RESCAN_DAYS = 7  # 보유 ETF 목록은 이 기간이 지나면 다시 훑음
# 한 번 실행에서 새로 조회할 ETF 구성종목(PDF) 최대 횟수. 처음 60일치를 채울 때
# 실행 시간 제한에 걸리지 않게 나눠 받는다. 받은 결과는 data/raw/etf/pdf_종목코드.json 에 저장.
PDF_BUDGET = int(os.getenv("ETF_PDF_BUDGET", "2500"))
_pdf_calls = 0
# GitHub Actions 제한 시간(120분)에 걸리면 저장 단계까지 취소돼 받은 데이터가 전부 사라진다.
# 그래서 실행 시작 후 이 시간(분)이 지나면 ETF 조회를 멈추고, 받은 만큼 저장하고 끝낸다.
DEADLINE_MIN = float(os.getenv("ETF_DEADLINE_MIN", "95"))
_T0 = time.monotonic()


def late():
    return (time.monotonic() - _T0) / 60 > DEADLINE_MIN


class OutOfTime(Exception):
    """시간이 모자라 이번 실행에서는 건너뜀 (실패 아님, 다음 실행에서 이어서)."""
_DAY_MEMO = {}  # 같은 실행 안에서 날짜별 ETF 전체 데이터 재사용 (종목이 여러 개라서)
_PDF_MEMO = {}  # 같은 실행 안에서 (ETF, 날짜) 구성종목 재사용

# 국내 주식을 담지 않는 ETF는 구성종목 조회를 건너뜀 (이름 기준)
SKIP_WORDS = [
    "미국", "나스닥", "S&P", "다우", "필라델피아", "차이나", "중국", "항셍", "일본", "니케이", "인도",
    "베트남", "유로", "유럽", "독일", "대만", "글로벌", "선진국", "신흥국", "채권", "국고채", "국채",
    "회사채", "크레딧", "금리", "CD", "KOFR", "SOFR", "머니마켓", "단기자금", "단기통안", "통안채",
    "달러", "엔화", "골드", "금현물", "금선물", "은선물", "원유", "WTI", "구리", "농산물", "원자재",
    "리츠", "부동산", "인프라", "TDF", "TRF", "혼합", "커버드콜", "전단채", "MMF",
]
_scheme = "https"


# ------------------------------------------------------------------ KRX Open API
def fetch_etf_day(basdd):
    """하루치 ETF 전체: {ETF코드: {...}}"""
    global _scheme
    headers = {"AUTH_KEY": env("KRX_API_KEY")}
    try:
        r = http_get(f"{_scheme}://{HOST}", params={"basDd": basdd}, headers=headers)
    except requests.exceptions.SSLError:
        _scheme = "http"
        r = http_get(f"http://{HOST}", params={"basDd": basdd}, headers=headers)
    if r.status_code in (401, 403):
        raise SystemExit("KRX Open API에서 ETF 일별매매정보 권한이 없어요. openapi.krx.co.kr 에서 "
                         "'증권상품 > ETF 일별매매정보' 서비스 이용 신청 후 승인되면 다시 실행해 주세요.")
    if r.status_code != 200:
        raise RuntimeError(f"KRX ETF 오류 HTTP {r.status_code}: {r.text[:200]}")
    out = {}
    for x in r.json().get("OutBlock_1", []) or []:
        code = x.get("ISU_CD")
        out[code] = {
            "name": x.get("ISU_NM", ""),
            "close": _num(x.get("TDD_CLSPRC")),
            "nav": _num(x.get("NAV")),
            "units": _num(x.get("LIST_SHRS")),
            "net_asset": _num(x.get("INVSTASST_NETASST_TOTAMT")),
            "index": x.get("IDX_IND_NM", ""),
        }
    return out


def _num(v):
    try:
        s = str(v).replace(",", "").strip()
        return float(s) if s not in ("", "-") else None
    except (TypeError, ValueError):
        return None


def recent_etf_days(n, end=None):
    """직전 거래일부터 거꾸로 ETF 데이터가 있는 날 n+1개 (변화량 계산용 하루 더)."""
    d = end or (now_kst().date() - timedelta(days=1))
    days, tried = [], 0
    while len(days) < n + 1 and tried < n * 3 + 15:
        if d.weekday() < 5:
            basdd = d.strftime("%Y%m%d")
            if basdd not in _DAY_MEMO:
                _DAY_MEMO[basdd] = fetch_etf_day(basdd)
            rows = _DAY_MEMO[basdd]
            if rows:
                days.append((basdd, rows))
        d -= timedelta(days=1)
        tried += 1
    days.reverse()
    return days


# ------------------------------------------------------------------ pykrx (KRX 정보데이터시스템)
def _pykrx():
    # 2026-12-25부터 KRX Data Marketplace 통계 조회에 로그인이 필요 없어졌다.
    # KRX_ID·KRX_PW가 있으면 pykrx가 로그인하고, 없으면 로그인 없이 조회한다.
    import os
    if not (os.getenv("KRX_ID") and os.getenv("KRX_PW")):
        print("  KRX 로그인 없이 조회 (2026-12-25 로그인 폐지)")
    from pykrx import stock
    return stock


def _pdf(stock, etf_code, basdd, tries=3):
    """ETF 구성종목. 실패하면 None. 같은 실행 안에서는 한 번만 조회."""
    global _pdf_calls
    key = (etf_code, basdd)
    if key in _PDF_MEMO:
        return _PDF_MEMO[key]
    _pdf_calls += 1
    for i in range(tries):
        try:
            df = stock.get_etf_portfolio_deposit_file(etf_code, basdd)
            time.sleep(0.15)
            _PDF_MEMO[key] = df
            return df
        except Exception:  # pykrx 내부 오류는 종류가 다양해 한꺼번에 처리
            time.sleep(1.5 * (i + 1))
    return None


def _pick_row(df, code):
    """PDF 표에서 종목 줄 찾기. 티커가 단축코드 또는 ISIN(KR7xxxxxx00x)으로 섞여 옴."""
    if df is None or df.empty:
        return None
    ticks = df["티커"].tolist() if "티커" in df.columns else df.index.tolist()
    for i, t in enumerate(str(x) for x in ticks):
        if t == code or t.startswith("KR7" + code):
            return df.iloc[i]
    return None


def _cu_value(df):
    col = "금액" if "금액" in df.columns else None
    if col is None:
        return None
    total = sum(_num(v) or 0 for v in df[col].tolist())
    return total or None


def holding_from_pdf(df, code, nav):
    """(1주당 보유 주식, PDF 비중%) 또는 None."""
    row = _pick_row(df, code)
    if row is None:
        return None
    qty = _num(row.get("계약수"))
    cu_val = _cu_value(df)
    if not qty or not cu_val or not nav:
        return None
    return qty * nav / cu_val, _num(row.get("비중"))


# ------------------------------------------------------------------ 보유 ETF 찾기
def kind_of(name):
    if "인버스" in name:
        return "인버스"
    if "레버리지" in name or "2X" in name.upper():
        return "레버리지"
    if "액티브" in name:
        return "바이오 액티브" if any(w in name for w in ("바이오", "헬스", "제약")) else "액티브"
    if any(w in name for w in ("바이오", "헬스", "제약", "의료")):
        return "바이오·헬스 테마"
    if "150" in name or "코스닥" in name:
        return "코스닥 지수"
    if "200" in name or "코스피" in name or "MSCI" in name.upper():
        return "시장 대표 지수"
    return "기타 테마"


def find_holders(stock, code, basdd, etf_rows, force=False):
    path = CACHE / f"holders_{code}.json"
    cached = read_json(path)
    if cached and not force:
        age = (datetime.strptime(basdd, "%Y%m%d") - datetime.strptime(cached["scanned"], "%Y%m%d")).days
        if age < RESCAN_DAYS:
            print(f"  보유 ETF 목록: {cached['scanned']} 조회분 사용 ({len(cached['holders'])}개)")
            return cached["holders"]

    cands = [c for c, r in etf_rows.items() if not any(w in r["name"] for w in SKIP_WORDS)]
    print(f"  보유 ETF 찾는 중: 국내주식형 후보 {len(cands)}개의 구성종목 확인 (몇 분 걸려요)")
    holders = []
    for i, c in enumerate(cands, 1):
        if late():
            raise OutOfTime("보유 ETF 찾는 중 시간이 모자라 다음 실행에서 이어서 할게요")
        df = _pdf(stock, c, basdd)
        if _pick_row(df, code) is not None:
            holders.append(c)
        if i % 100 == 0:
            print(f"    {i}/{len(cands)} 확인, 지금까지 {len(holders)}개")
    write_json(path, {"scanned": basdd, "holders": holders})
    print(f"  보유 ETF {len(holders)}개 찾음")
    return holders


# ------------------------------------------------------------------ 투자자별 순매수
INVESTORS = ["금융투자", "보험", "투신", "사모", "은행", "기타금융", "연기금", "기타법인", "개인", "외국인", "기타외국인"]
INST = ["금융투자", "보험", "투신", "사모", "은행", "기타금융", "연기금"]


def investor_flows(stock, code, start, end):
    """{YYYY-MM-DD: {투자자: 순매수 주식수, ...}} + 금액(원)은 *_val"""
    out = {}
    for kind, fn in (("vol", stock.get_market_trading_volume_by_date),
                     ("val", stock.get_market_trading_value_by_date)):
        try:
            df = fn(start, end, code, detail=True)
        except Exception as e:  # 로그인 실패 등
            print(f"  [경고] 투자자별 매매 조회 실패({type(e).__name__}). 이 부분은 비워 둘게요.")
            return {}
        for idx, row in df.iterrows():
            d = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
            rec = out.setdefault(d, {})
            for k in INVESTORS:
                if k in row:
                    rec[k if kind == "vol" else k + "_val"] = float(row[k])
            inst = sum(float(row[k]) for k in INST if k in row)
            rec["기관합계" if kind == "vol" else "기관합계_val"] = inst
            # 외국인 = 외국인 + 기타외국인 (네이버·HTS 표기와 맞춤)
            f = float(row.get("외국인", 0)) + float(row.get("기타외국인", 0))
            rec["외국인합계" if kind == "vol" else "외국인합계_val"] = f
        time.sleep(0.3)
    return out


# ------------------------------------------------------------------ 메인
def update_etf(stock_info, days=20, force_scan=False):
    code, name = stock_info["code"], stock_info["name"]
    print(f"\n== {name} ETF · 수급 ==")
    stock = _pykrx()
    print("  ETF 일별 데이터 받는 중...")

    etf_days = recent_etf_days(days)
    if len(etf_days) < 2:
        raise RuntimeError("ETF 일별 데이터를 받지 못했어요.")
    print(f"  ETF 일별 데이터 {etf_days[1][0]} ~ {etf_days[-1][0]} ({len(etf_days) - 1}거래일)")
    base_dd, base_rows = etf_days[-1]
    holders = find_holders(stock, code, base_dd, base_rows, force=force_scan)

    # ETF × 날짜별 1주당 보유. 한 번 계산한 날짜는 저장해 두고 새 날짜만 조회.
    cache_path = CACHE / f"pdf_{code}.json"
    pdf_cache = read_json(cache_path) or {}
    keep_from = etf_days[0][0]
    pdf_cache = {k: v for k, v in pdf_cache.items() if k.split("|")[1] >= keep_from}
    per = {}  # (etf, basdd) -> (spu, weight)
    skipped = new = 0
    for basdd, rows in reversed(etf_days):  # 최근 날짜부터 채움 (5일·20일 그래프가 먼저 완성되게)
        for h in holders:
            r = rows.get(h)
            if not r:
                continue
            key = f"{h}|{basdd}"
            if key in pdf_cache:
                got = pdf_cache[key]
            elif (h, basdd) in _PDF_MEMO or (_pdf_calls < PDF_BUDGET and not late()):
                df = _pdf(stock, h, basdd)
                if df is None:
                    continue  # 조회 실패: 저장하지 않고 다음 실행에서 다시
                got = holding_from_pdf(df, code, r["nav"])
                got = list(got) if got else None
                pdf_cache[key] = got
                new += 1
                if new % 200 == 0:
                    print(f"    구성종목 {new}건 계산 (이번 실행 누적 조회 {_pdf_calls}/{PDF_BUDGET})")
            else:
                skipped += 1
                continue
            if got:
                per[(h, basdd)] = tuple(got)
    write_json(cache_path, pdf_cache)
    msg = f"  구성종목: 새로 {new}건 계산, 저장분 {len(pdf_cache) - new}건 사용"
    if skipped:
        msg += f", 이번 한도·시간 초과로 {skipped}건은 다음 실행에서 (오래된 날짜부터 비어 있음)"
    print(msg)

    prices = {p["date"]: p for p in load_prices(code)}
    listed = next((p["shares"] for p in reversed(list(prices.values())) if p.get("shares")), None)

    def hold(h, i):
        basdd, rows = etf_days[i]
        r, got = rows.get(h), per.get((h, basdd))
        if not r or not got or r["units"] is None:
            return None
        return r["units"] * got[0]

    # 날짜별 합계
    daily = []
    for i in range(1, len(etf_days)):
        basdd, rows = etf_days[i]
        prev_dd, prev_rows = etf_days[i - 1]
        creation = rebal = 0.0
        for h in holders:
            now_h, prev_h = hold(h, i), hold(h, i - 1)
            pg = per.get((h, prev_dd))
            if now_h is None or prev_h is None or not pg:
                continue
            c = (rows[h]["units"] - prev_rows[h]["units"]) * pg[0]
            creation += c
            rebal += (now_h - prev_h) - c
        d = f"{basdd[:4]}-{basdd[4:6]}-{basdd[6:]}"
        daily.append({"date": d, "close": (prices.get(d) or {}).get("close"),
                      "etf_creation": round(creation), "etf_rebal": round(rebal),
                      "etf_net": round(creation + rebal)})

    flows = investor_flows(stock, code, etf_days[1][0], etf_days[-1][0])
    for r in daily:
        r["investors"] = flows.get(r["date"], {})

    # ETF별 현황
    first_i, last_i = 0, len(etf_days) - 1
    hl = []
    for h in holders:
        r = base_rows.get(h, {})
        got = per.get((h, base_dd))
        now_h, old_h = hold(h, last_i), hold(h, first_i)
        creation_n = 0.0
        for i in range(1, len(etf_days)):
            a, b = etf_days[i - 1], etf_days[i]
            pg = per.get((h, a[0]))
            if pg and h in a[1] and h in b[1] and a[1][h]["units"] is not None and b[1][h]["units"] is not None:
                creation_n += (b[1][h]["units"] - a[1][h]["units"]) * pg[0]
        price = r.get("close")
        hl.append({
            "etf_code": h, "etf_name": r.get("name", h), "kind": kind_of(r.get("name", "")),
            "index": r.get("index"), "weight": round(got[1], 2) if got and got[1] is not None else None,
            "shares_per_unit": round(got[0], 6) if got else None,
            "units": r.get("units"), "nav": r.get("nav"), "net_asset": r.get("net_asset"),
            "etf_close": price,
            "hold_shares": round(now_h) if now_h is not None else None,
            "pct_of_listed": round(now_h / listed * 100, 3) if now_h and listed else None,
            "change_shares": round(now_h - old_h) if now_h is not None and old_h is not None else None,
            "creation_shares": round(creation_n),
            # 날짜별 보유 주식 (series_dates 와 같은 순서). 5·20·60일 변화 그래프용
            "series": [round(v) if (v := hold(h, i)) is not None else None for i in range(len(etf_days))],
        })
    hl.sort(key=lambda x: x["hold_shares"] or 0, reverse=True)

    last_close = daily[-1]["close"] if daily else None
    total = sum(x["hold_shares"] or 0 for x in hl)
    out = {
        "code": code, "name": name,
        "updated_at": now_kst().strftime("%Y-%m-%d %H:%M"),
        "basis_date": f"{base_dd[:4]}-{base_dd[4:6]}-{base_dd[6:]}",
        "days": len(daily),
        "listed_shares": listed,
        "totals": {
            "etf_count": len(hl),
            "hold_shares": total,
            "hold_value": total * last_close if last_close else None,
            "pct_of_listed": round(total / listed * 100, 2) if listed else None,
        },
        "holders": hl,
        "series_dates": [f"{d[:4]}-{d[4:6]}-{d[6:]}" for d, _ in etf_days],
        "daily": daily,
    }
    write_json(SITE / "etf" / f"{code}.json", out)
    print_summary(out)
    return out


def print_summary(o):
    t = o["totals"]
    print(f"\n  ■ {o['name']} ETF·수급 ({o['basis_date']} 기준, 최근 {o['days']}거래일)")
    print(f"    보유 ETF {t['etf_count']}개, 합계 {t['hold_shares']:,.0f}주 (상장주식의 {t['pct_of_listed']}%)")
    for x in o["holders"][:8]:
        print(f"      {x['etf_name']}: {x['hold_shares'] or 0:,.0f}주, 비중 {x['weight']}%, "
              f"기간 설정·환매 {x['creation_shares']:+,.0f}주")
    s_etf = sum(r["etf_net"] for r in o["daily"])
    s_inst = sum(r["investors"].get("기관합계", 0) for r in o["daily"])
    s_for = sum(r["investors"].get("외국인합계", 0) for r in o["daily"])
    print(f"    기간 합계: ETF 경유 {s_etf:+,.0f}주 / 기관 {s_inst:+,.0f}주 / 외국인 {s_for:+,.0f}주")
