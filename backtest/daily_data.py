"""일봉 데이터 수집기 — 업비트 KRW 마켓 일봉 전체 이력 (v6 일봉 추세추종 백테스트용)

빗썸 공개 API는 일봉 약 200일치만 제공하므로, 수년치 이력은 업비트 일봉을
페이지네이션으로 받아 `data/daily/upbit_<SYM>.json`에 캐시한다.
(KRW 현물 가격은 거래소 간 차익거래로 사실상 동일 — 비용만 거래소별 적용)

사용:
    .venv/bin/python -m backtest.daily_data BTC ETH XRP
"""
from __future__ import annotations

import json
import logging
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

# ── 상수 ─────────────────────────────────────────────────────────────────── #
_CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "daily"
_UPBIT_URL = "https://api.upbit.com/v1/candles/days"
_PAGE = 200          # 업비트 1회 최대 봉 수
_SLEEP_SEC = 0.15    # 초당 요청 제한 회피


def _fetch_upbit_all(symbol: str) -> list[dict]:
    """업비트 KRW-<symbol> 일봉 전체 이력을 과거로 거슬러 수집한다.

    Args:
        symbol: 코인 심볼 (예: "BTC")

    Returns:
        오래된 순 정렬된 봉 목록 [{date, open, high, low, close, value}]
    """
    rows: dict[str, dict] = {}
    to: str | None = None
    while True:
        params = {"market": f"KRW-{symbol}", "count": _PAGE}
        if to:
            params["to"] = to
        resp = requests.get(_UPBIT_URL, params=params, timeout=10)
        if resp.status_code == 429:
            time.sleep(1.0)
            continue
        resp.raise_for_status()
        page = resp.json()
        if not page:
            break
        for c in page:
            d = c["candle_date_time_utc"][:10]
            rows[d] = {
                "date": d,
                "open": float(c["opening_price"]),
                "high": float(c["high_price"]),
                "low": float(c["low_price"]),
                "close": float(c["trade_price"]),
                "value": float(c["candle_acc_trade_price"]),
            }
        oldest = page[-1]["candle_date_time_utc"]
        to = (datetime.fromisoformat(oldest) - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")
        if len(page) < _PAGE:
            break
        time.sleep(_SLEEP_SEC)
    return [rows[k] for k in sorted(rows)]


def load_daily(symbol: str, refresh: bool = False) -> list[dict]:
    """캐시된 일봉을 읽고, 없거나 refresh면 새로 수집한다.

    Args:
        symbol: 코인 심볼
        refresh: True면 캐시 무시하고 재수집

    Returns:
        오래된 순 일봉 목록 (상장 안 됐으면 빈 목록)
    """
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = _CACHE_DIR / f"upbit_{symbol}.json"
    if path.exists() and not refresh:
        return json.loads(path.read_text())
    try:
        bars = _fetch_upbit_all(symbol)
    except Exception as e:
        logger.warning(f"[일봉 수집] {symbol} 실패: {e}")
        return []
    path.write_text(json.dumps(bars))
    return bars


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for sym in sys.argv[1:]:
        b = load_daily(sym, refresh=True)
        span = f"{b[0]['date']} ~ {b[-1]['date']}" if b else "없음"
        print(f"{sym:6} {len(b):5}봉  {span}")
