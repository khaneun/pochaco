"""잔여 코인(먼지) 일회성 정리 — 최소주문 미만 잔여분을 보충매수 후 전량 매도 (v6.0)

구 5분봉 엔진의 분할매도 잔여가 최소주문금액(5,000원) 미만으로 남아
매도 불가 상태로 방치되던 코인을 정리한다.
  - 평가액 ≥ 최소주문: 그대로 전량 매도
  - MIN_VALUE ≤ 평가액 < 최소주문: 5,100원 보충 매수 → 합산 전량 매도
  - 평가액 < MIN_VALUE 또는 시세 없음(상폐 등): 스킵

추세추종 대상 코인(TREND_SYMBOLS)은 건드리지 않는다.

사용 (서버, 서비스와 동일 환경변수 필요):
    .venv/bin/python -m ops.sweep_dust            # 계획만 출력 (dry-run)
    .venv/bin/python -m ops.sweep_dust --execute  # 실제 주문
"""
from __future__ import annotations

import argparse
import logging
import math
import time

from config import settings
from core import get_exchange_client

logger = logging.getLogger(__name__)

# ── 상수 ─────────────────────────────────────────────────────────────────── #
_MIN_ORDER_KRW = 5_100
_MIN_VALUE_KRW = 500        # 이보다 작은 잔여는 정리 비용 대비 무의미
_WAIT_SEC = 2.0


def _available(client, symbol: str) -> float:
    data = client.get_balance("ALL")["data"]
    return float(data.get(f"available_{symbol.lower()}", 0))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true", help="실제 주문 실행")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    client = get_exchange_client()
    keep = {s.strip().upper() for s in settings.TREND_SYMBOLS.split(",")}
    data = client.get_balance("ALL")["data"]
    krw_before = float(data.get("available_krw", 0))
    plan: list[tuple[str, float, float]] = []
    for key, val in data.items():
        if not key.startswith("available_") or key == "available_krw":
            continue
        sym = key[len("available_"):].upper()
        units = float(val)
        if sym in keep or units <= 0:
            continue
        try:
            price = client.get_current_price(sym)
        except Exception:
            print(f"  스킵 {sym:8} 시세 없음 (상폐/거래정지)")
            continue
        value = units * price
        if value < _MIN_VALUE_KRW:
            continue
        plan.append((sym, units, value))

    print(f"[{settings.APP_NAME}] KRW {krw_before:,.0f} / 정리 대상 {len(plan)}종 "
          f"합계 {sum(v for _, _, v in plan):,.0f}원")
    for sym, units, value in plan:
        mode = "직접매도" if value >= _MIN_ORDER_KRW else "보충매수→매도"
        print(f"  {sym:8} {units:.8g}개 ≈ {value:,.0f}원  [{mode}]")
    if not args.execute:
        print("dry-run — 실행하려면 --execute")
        return

    for sym, _, value in plan:
        try:
            if value < _MIN_ORDER_KRW:
                r = client.market_buy(sym, _MIN_ORDER_KRW)
                if r.get("status") != "0000":
                    print(f"  ❌ {sym} 보충매수 실패: {r.get('message')}")
                    continue
                time.sleep(_WAIT_SEC)
            units = math.floor(_available(client, sym) * 1e8) / 1e8
            r = client.market_sell(sym, units)
            ok = r.get("status") == "0000"
            print(f"  {'✅' if ok else '❌'} {sym} 매도 {units}개 {'' if ok else r.get('message')}")
            time.sleep(0.5)
        except Exception as e:
            print(f"  ❌ {sym} 오류: {e}")

    time.sleep(_WAIT_SEC)
    krw_after = float(client.get_balance("ALL")["data"].get("available_krw", 0))
    print(f"완료: KRW {krw_before:,.0f} → {krw_after:,.0f} ({krw_after - krw_before:+,.0f})")


if __name__ == "__main__":
    main()
