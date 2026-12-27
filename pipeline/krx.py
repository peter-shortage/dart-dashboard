"""일별 시세 수집: 공공데이터포털(우선) → KRX Open API(보조, 2027-01 종료 예정).

공공데이터포털 키(DATA_GO_KR_API_KEY)가 있으면 종목별로 그쪽에서 먼저 받고,
실패하거나 아직 안 올라온 날짜는 KRX Open API가 살아 있는 동안 KRX에서 채운다.

[KRX 방식]

KRX API는 '날짜 하루치 시장 전체'를 돌려주는 방식이라, 하루에 한 번 요청해서
관심 종목 줄만 골라 종목별 CSV(data/prices/종목코드.csv)에 이어 붙인다.
같은 시장 종목이 여러 개여도 날짜당 요청은 한 번.
"""
import csv
import os
from datetime import date, timedelta

import requests

from . import datagokr
from .common import DATA, env, http_get, now_kst, to_num

HOST = "data-dbg.krx.co.kr/svc/apis/sto/"
ENDPOINT = {"KOSPI": "stk_bydd_trd", "KOSDAQ": "ksq_bydd_trd"}
COLUMNS = ["date", "open", "high", "low", "close", "volume", "value", "mktcap", "shares"]
_scheme = "https"
# 한 번 실행에서 받을 최대 거래일 수. 처음 몇 년치를 받을 때 실행 시간 제한에 걸려
# 통째로 날아가지 않게, 나눠 받고 그때마다 저장(커밋)한다. 0이면 제한 없음.
MAX_DAYS = int(os.getenv("KRX_MAX_DAYS", "300"))
CATCHUP_DAYS = 120  # 마지막 주가가 이 기간 안이면 '최근분'으로 먼저 받음


def fetch_day(market, basdd):
    global _scheme
    headers = {"AUTH_KEY": env("KRX_API_KEY")}
    try:
        r = http_get(f"{_scheme}://{HOST}{ENDPOINT[market]}",
                     params={"basDd": basdd}, headers=headers)
    except requests.exceptions.SSLError:
        _scheme = "http"
        r = http_get(f"http://{HOST}{ENDPOINT[market]}",
                     params={"basDd": basdd}, headers=headers)
    if r.status_code != 200:
        raise RuntimeError(f"KRX 오류 HTTP {r.status_code}: {r.text[:200]}")
    return r.json().get("OutBlock_1", []) or []


def prices_path(code):
    return DATA / "prices" / f"{code}.csv"


def load_prices(code):
    path = prices_path(code)
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k in COLUMNS[1:]:
            r[k] = to_num(r[k])
    return rows


def save_prices(code, rows):
    path = prices_path(code)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted({r["date"]: r for r in rows}.values(), key=lambda r: r["date"])
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow({k: (int(r[k]) if isinstance(r[k], float) else r[k]) for k in COLUMNS})


def _row_from_krx(basdd, x):
    return {
        "date": f"{basdd[:4]}-{basdd[4:6]}-{basdd[6:]}",
        "open": to_num(x.get("TDD_OPNPRC")),
        "high": to_num(x.get("TDD_HGPRC")),
        "low": to_num(x.get("TDD_LWPRC")),
        "close": to_num(x.get("TDD_CLSPRC")),
        "volume": to_num(x.get("ACC_TRDVOL")),
        "value": to_num(x.get("ACC_TRDVAL")),
        "mktcap": to_num(x.get("MKTCAP")),
        "shares": to_num(x.get("LIST_SHRS")),
    }


def update_prices(stocks):
    today = now_kst().date()
    end = today - timedelta(days=1)  # 당일 데이터는 다음 날 공개되므로 어제까지

    if datagokr.available():
        _update_from_datagokr(stocks, today, end)
    if not os.getenv("KRX_API_KEY", "").strip():
        if not datagokr.available():
            env("KRX_API_KEY")  # 둘 다 없으면 안내 메시지와 함께 중단
        return
    # 공공데이터포털에서 못 채운 부분(키 없음·오류·아직 안 올라온 전날)만 KRX로 보충
    try:
        _update_from_krx(stocks, today, end)
    except Exception as e:
        if datagokr.available():
            print(f"  KRX 보충 생략: {type(e).__name__} {e}")
        else:
            raise


def _update_from_datagokr(stocks, today, end):
    print("  [공공데이터포털]")
    for s in stocks:
        rows = load_prices(s["code"])
        if rows:
            start = date.fromisoformat(rows[-1]["date"]) + timedelta(days=1)
        else:
            start = date.fromisoformat(s.get("price_start") or str(today - timedelta(days=3653)))
        if start > end:
            print(f"  {s['name']}: 이미 최신이에요.")
            continue
        try:
            new = datagokr.fetch_range(s["code"], start, end)
        except Exception as e:
            print(f"  {s['name']}: 공공데이터포털 실패 → KRX로 보충 ({e})")
            continue
        if new:
            save_prices(s["code"], rows + new)
            print(f"  {s['name']}: {start} ~ {end} 요청 → {len(new)}일 추가 (마지막 {max(r['date'] for r in new)})")
        else:
            print(f"  {s['name']}: {start} ~ {end} 새 자료 없음 (휴장일이거나 아직 안 올라옴)")


def _update_from_krx(stocks, today, end):
    print("  [KRX Open API]")

    by_market = {}
    for s in stocks:
        rows = load_prices(s["code"])
        if rows:
            start = date.fromisoformat(rows[-1]["date"]) + timedelta(days=1)
        else:
            start = date.fromisoformat(s.get("price_start") or str(today - timedelta(days=3653)))
        by_market.setdefault(s["market"], {})[s["code"]] = {"rows": rows, "start": start, "name": s["name"]}

    for market, all_targets in by_market.items():
        # 최근 몇 달만 비어 있는 종목(매일 업데이트)은 먼저, 몇 년치를 새로 받는 종목은 나중에.
        # 그래야 새 종목 과거 데이터를 받는 동안에도 기존 종목 주가가 밀리지 않는다.
        cutoff = end - timedelta(days=CATCHUP_DAYS)
        recent = {c: t for c, t in all_targets.items() if t["start"] >= cutoff}
        backfill = {c: t for c, t in all_targets.items() if t["start"] < cutoff}
        for label, targets in (("최근분", recent), ("과거분", backfill)):
            if targets:
                _fetch_range(market, label, targets, end)


def _fetch_range(market, label, targets, end):
    names = ", ".join(t["name"] for t in targets.values())
    first = min(t["start"] for t in targets.values())
    days = [first + timedelta(days=i) for i in range((end - first).days + 1)]
    days = [d for d in days if d.weekday() < 5]
    if MAX_DAYS and len(days) > MAX_DAYS:
        print(f"  {market} {label}({names}): 남은 {len(days)}일 중 앞쪽 {MAX_DAYS}일만 이번에 받음 (나머지는 다음 실행)")
        days = days[:MAX_DAYS]
    if not days:
        print(f"  {market} {label}({names}): 이미 최신이에요.")
        return
    print(f"  {market} {label}({names}): {days[0]} ~ {days[-1]} ({len(days)}일) 요청")

    added = 0
    for i, d in enumerate(days, 1):
        need = {c for c, t in targets.items() if t["start"] <= d}
        basdd = d.strftime("%Y%m%d")
        for x in fetch_day(market, basdd):
            code = x.get("ISU_CD")
            if code in need:
                targets[code]["rows"].append(_row_from_krx(basdd, x))
                added += 1
        if i % 50 == 0 or i == len(days):
            print(f"    {i}/{len(days)}일 처리")
            for c, t in targets.items():
                save_prices(c, t["rows"])
    print(f"  {market} {label}: {added}건 추가")
