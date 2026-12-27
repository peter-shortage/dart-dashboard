"""대시보드 데이터 수집 실행 파일.

사용법 (저장소 폴더에서):
    python collect.py              전체 수집 + 가공 (stocks.json 에 "etf": true 인 종목은 ETF·수급까지)
    python collect.py --no-prices  주가는 건너뛰고 DART만
    python collect.py --build-only 수집 없이 가공만 다시
    python collect.py --no-etf     ETF·수급은 건너뜀
    python collect.py --etf-only   ETF·수급만 다시 (주가·공시는 그대로)
    python collect.py --etf-scan   보유 ETF 목록을 강제로 다시 훑음 (보통 7일마다 자동)
    python collect.py --etf-days 40  ETF·수급 기간(거래일, 기본 60)
"""
import argparse
import os
import sys

from pipeline import build, dart, etf, krx
from pipeline.common import ROOT, now_kst, read_json

# 윈도우 콘솔에서 한글이 깨지지 않게
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


FAILURES = []


def warn(msg):
    """실패를 기록하고 계속 진행. GitHub Actions 화면에는 노란 경고로 보임."""
    FAILURES.append(msg)
    print(f"  [경고] {msg}")
    if os.getenv("GITHUB_ACTIONS"):
        print(f"::warning::{msg}")


def run_etf(stocks, args):
    for s in stocks:
        if s.get("etf"):
            if etf.late():
                print(f"\n== {s['name']} ETF · 수급 == 시간이 모자라 다음 실행에서 할게요 (받은 데이터는 저장)")
                continue
            try:
                etf.update_etf(s, days=args.etf_days, force_scan=args.etf_scan)
            except etf.OutOfTime as e:
                print(f"  {e}")
            except (Exception, SystemExit) as e:
                # ETF·수급이 막혀도 다른 종목·데이터는 계속 진행
                warn(f"{s['name']} ETF·수급 수집 실패: {type(e).__name__} {e}")


def finish():
    if FAILURES:
        print(f"\n완료(일부 실패 {len(FAILURES)}건). 위 요약을 Claude에게 보여주세요.")
        sys.exit(1)  # 받은 데이터는 이미 저장됨. 실패 사실만 알림
    print("\n완료. 위 요약을 Claude에게 보여주세요.")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--no-prices", action="store_true")
    p.add_argument("--build-only", action="store_true")
    p.add_argument("--no-etf", action="store_true")
    p.add_argument("--etf-only", action="store_true")
    p.add_argument("--etf-scan", action="store_true")
    p.add_argument("--etf-days", type=int, default=60)
    args = p.parse_args()

    stocks = read_json(ROOT / "stocks.json")["stocks"]

    if args.etf_only:
        run_etf(stocks, args)
        finish()
        return

    if not args.build_only:
        if not args.no_prices:
            print("== 주가 (KRX) ==")
            try:
                krx.update_prices(stocks)
            except Exception as e:
                # 주가가 막혀도 공시·재무 업데이트는 계속 진행
                warn(f"KRX 주가 수집 실패: {type(e).__name__} {e}")

        for s in stocks:
            print(f"\n== {s['name']} 공시 (DART) ==")
            try:
                corp = dart.corp_code(s["code"])
                first = int(s.get("fin_start") or now_kst().year - 10)
                dart.update_company(s["code"], corp)
                dart.update_financials(s["code"], corp, first)
                dart.update_dividends(s["code"], corp, first)
                dart.update_disclosures(s["code"], corp, first)
            except Exception as e:
                # 한 종목이 실패해도 나머지 종목은 계속 진행
                warn(f"{s['name']} DART 수집 실패: {type(e).__name__} {e}")

    print("\n== 대시보드 데이터 만들기 ==")
    build.build_all(stocks)

    if not args.build_only and not args.no_etf:
        run_etf(stocks, args)

    finish()


if __name__ == "__main__":
    main()
