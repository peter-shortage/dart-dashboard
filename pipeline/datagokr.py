"""공공데이터포털(금융위원회_주식시세정보) 일별 시세 수집.

KRX Open API가 2027년 1월 말 종료되므로 주가는 이쪽에서 받는다.
- 인증키: .env / GitHub Secrets 의 DATA_GO_KR_API_KEY (마이페이지의 Decoding 키)
- KRX와 달리 '종목 하나, 기간 전체'를 한 번에 받을 수 있어 요청 수가 훨씬 적다.
- 전 거래일 자료는 다음 영업일 오후(13시 이후)에 올라온다. 아침 실행에서는 하루 늦을 수 있음.
"""
import os
from datetime import date, timedelta

from .common import http_get, to_num

BASE = "https://apis.data.go.kr/1160100"
# 금융위원회가 주소를 V2, V3로 바꿔 왔고, 활용신청 시점에 따라 승인된 버전이 다르다.
# 최신부터 차례로 시도해서 응답하는 주소를 쓴다.
CANDIDATES = [
    "GetStockSecuritiesInfoService_V3/getStockPriceInfo_V3",
    "GetStockSecuritiesInfoService_V2/getStockPriceInfo_V2",
    "service/GetStockSecuritiesInfoService/getStockPriceInfo",
]
_working = None
_down = None  # 서버에 접속 자체가 안 되면 이번 실행에서는 더 시도하지 않음(시간 낭비 방지)


def available():
    return bool(os.getenv("DATA_GO_KR_API_KEY", "").strip())


def _call(path, params):
    # (접속 10초, 응답 60초): 접속이 안 되는 날 한 번에 몇 분씩 기다리지 않게 접속 대기를 짧게
    r = http_get(f"{BASE}/{path}", params=params, timeout=(10, 60), tries=3)
    text = r.text.strip()
    if r.status_code != 200 or not text.startswith("{"):
        # 키 오류는 HTTP 200 + XML 로 오는 경우가 많음. 키 값은 남기지 않고 사유만.
        reason = ""
        for tag in ("returnAuthMsg", "errMsg", "resultMsg"):
            if f"<{tag}>" in text:
                reason = text.split(f"<{tag}>")[1].split("<")[0]
                break
        raise RuntimeError(f"공공데이터포털 오류 HTTP {r.status_code} {reason or text[:120]}")
    data = r.json()
    header = data.get("response", {}).get("header", {})
    if header.get("resultCode") not in (None, "00"):
        raise RuntimeError(f"공공데이터포털 오류 {header.get('resultCode')} {header.get('resultMsg')}")
    body = data.get("response", {}).get("body", {}) or {}
    items = (body.get("items") or {})
    items = items.get("item", []) if isinstance(items, dict) else []
    if isinstance(items, dict):
        items = [items]
    return items, int(body.get("totalCount") or 0)


def fetch_range(code, start, end):
    """code 의 start~end(포함) 일별 시세 행 목록."""
    global _working, _down
    if _down:
        raise RuntimeError(f"이번 실행에서는 접속 불가로 건너뜀 ({_down})")
    params = {
        "serviceKey": os.environ["DATA_GO_KR_API_KEY"].strip(),
        "resultType": "json",
        "likeSrtnCd": code,
        "beginBasDt": start.strftime("%Y%m%d"),
        "endBasDt": (end + timedelta(days=1)).strftime("%Y%m%d"),  # endBasDt 는 '미만' 조건
        "numOfRows": 1000,
        "pageNo": 1,
    }
    paths = [_working] if _working else CANDIDATES
    errors = []
    for path in paths:
        try:
            out, page = [], 1
            while True:
                params["pageNo"] = page
                items, total = _call(path, params)
                out += items
                if not items or len(out) >= total:
                    break
                page += 1
            _working = path
            # likeSrtnCd 는 '포함' 검색이라 정확히 같은 코드만 남김
            return [_row(x) for x in out if str(x.get("srtnCd", "")).zfill(6) == code]
        except RuntimeError as e:
            errors.append(f"{path.split('/')[0]}: {e}")
    msg = " / ".join(errors)
    # 모든 주소가 '접속 자체' 실패면 서버 쪽 문제(점검·차단)로 보고 남은 종목은 바로 KRX로 넘김
    if errors and all(("ConnectTimeout" in e or "ConnectionError" in e) for e in errors):
        _down = "ConnectTimeout"
    raise RuntimeError(msg)


def _row(x):
    d = str(x.get("basDt"))
    return {
        "date": f"{d[:4]}-{d[4:6]}-{d[6:]}",
        "open": to_num(x.get("mkp")),
        "high": to_num(x.get("hipr")),
        "low": to_num(x.get("lopr")),
        "close": to_num(x.get("clpr")),
        "volume": to_num(x.get("trqu")),
        "value": to_num(x.get("trPrc")),
        "mktcap": to_num(x.get("mrktTotAmt")),
        "shares": to_num(x.get("lstgStCnt")),
    }
