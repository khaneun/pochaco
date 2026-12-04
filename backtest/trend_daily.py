"""일봉 추세추종 백테스트 — 보유기간 연장으로 수수료 벽 돌파 검증 (v6)

5분봉 단타 엣지는 왕복수수료(0.08%)보다 작아 전부 실행불가로 종결됐다.
보유기간을 며칠~몇 주로 늘리면 움직임 폭 대비 비용이 무의미해지므로
메이저 코인 일봉 추세추종이 EV>0인지 측정한다.

규칙:
  - 신호는 t일 종가로 계산, 체결은 t+1일 시가 (look-ahead 차단)
  - 수익률은 시가→시가 기준, 비중 변화량 × 편도비용 차감
  - 코인별 슬롯 = 1/유니버스크기 (신호 없으면 현금)

전략:
  - bh        : 동일비중 매수보유 (벤치마크)
  - sma{N}    : 종가 > N일 이동평균이면 보유
  - don{E}_{X}: E일 고점 돌파 진입, X일 저점 이탈 청산 (터틀형)
  - xs{L}k{K} : L일 수익률 상위 K개 중 SMA50 위인 것만 보유 (주 1회 리밸런싱)

사용:
    .venv/bin/python -m backtest.trend_daily [--cost 0.001]
"""
from __future__ import annotations

import argparse
import math
from dataclasses import dataclass, field

from backtest.daily_data import load_daily

# ── 상수 ─────────────────────────────────────────────────────────────────── #
_IS_END = "2021-12-31"   # 이 날짜까지 in-sample, 이후 out-of-sample
_UNIVERSES: dict[str, list[str]] = {
    "BTC": ["BTC"],
    "BTC+ETH": ["BTC", "ETH"],
    "MAJ6": ["BTC", "ETH", "XRP", "ADA", "BCH", "ETC"],   # 2017부터 이력 있는 구 메이저
    "ALL": ["BTC", "ETH", "XRP", "ADA", "SOL", "DOGE", "TRX", "LINK", "BCH", "ETC",
            "XLM", "QTUM", "NEO", "DOT", "AVAX", "BSV", "ATOM", "SAND", "POL"],
}


@dataclass
class Result:
    """전략 성과 요약."""
    name: str
    universe: str
    equity: list[tuple[str, float]] = field(default_factory=list)
    turnover: float = 0.0
    exposure: float = 0.0


# ────────────────────────────────────────────────────────────────────────── #
#  데이터 정렬
# ────────────────────────────────────────────────────────────────────────── #
def _align(symbols: list[str]) -> tuple[list[str], dict[str, dict[str, dict]]]:
    """심볼별 일봉을 날짜 인덱스로 정렬한다 (가장 이른 상장일부터).

    Returns:
        (날짜 목록, {심볼: {날짜: 봉}})
    """
    data = {s: {b["date"]: b for b in load_daily(s)} for s in symbols}
    data = {s: d for s, d in data.items() if d}
    dates = sorted(set().union(*[d.keys() for d in data.values()]))
    return dates, data


# ────────────────────────────────────────────────────────────────────────── #
#  신호 함수 — 각 날짜 종가 기준 목표 비중(0/1) 반환
# ────────────────────────────────────────────────────────────────────────── #
def _sig_bh(closes: list[float], highs: list[float], lows: list[float], state: dict) -> int:
    return 1


def _make_sma(n: int):
    def f(closes, highs, lows, state):
        if len(closes) < n:
            return 0
        return 1 if closes[-1] > sum(closes[-n:]) / n else 0
    return f


def _make_donchian(entry: int, exit_: int):
    def f(closes, highs, lows, state):
        if len(closes) <= entry:
            return 0
        held = state.get("held", 0)
        if not held and closes[-1] > max(highs[-entry - 1:-1]):
            held = 1
        elif held and closes[-1] < min(lows[-exit_ - 1:-1]):
            held = 0
        state["held"] = held
        return held
    return f


# ────────────────────────────────────────────────────────────────────────── #
#  시뮬레이션
# ────────────────────────────────────────────────────────────────────────── #
def run_per_coin(name: str, universe: str, sig_fn_factory, cost: float) -> Result:
    """코인별 독립 신호 전략 시뮬레이션 (슬롯 = 1/유니버스크기).

    Args:
        name: 전략 이름
        universe: 유니버스 키
        sig_fn_factory: 코인마다 새 신호 함수를 만드는 팩토리
        cost: 편도 비용 (수수료+슬리피지, 비율)

    Returns:
        Result
    """
    symbols = _UNIVERSES[universe]
    dates, data = _align(symbols)
    slot = 1.0 / len(data)
    hist = {s: ([], [], []) for s in data}
    state = {s: {} for s in data}
    sig_fn = {s: sig_fn_factory() for s in data}
    w = {s: 0.0 for s in data}          # 현재 보유 비중 (전일 종가 신호 → 금일 시가 체결)
    eq = 1.0
    res = Result(name, universe)
    expo_days = 0.0

    for i, d in enumerate(dates[:-1]):
        nd = dates[i + 1]
        # 1) 오늘 시가→내일 시가 수익 반영 (현재 비중 기준)
        day_ret = 0.0
        for s, wt in w.items():
            if wt and d in data[s] and nd in data[s]:
                day_ret += wt * (data[s][nd]["open"] / data[s][d]["open"] - 1)
        eq *= 1 + day_ret
        expo_days += sum(w.values())
        # 2) 오늘 종가로 신호 → 내일 시가 체결 비중
        target = {}
        for s in data:
            bar = data[s].get(d)
            if not bar:
                target[s] = 0.0
                continue
            c, h, l = hist[s]
            c.append(bar["close"]); h.append(bar["high"]); l.append(bar["low"])
            target[s] = slot * sig_fn[s](c, h, l, state[s]) if nd in data[s] else 0.0
        # 3) 비용 (내일 시가 체결분)
        turn = sum(abs(target[s] - w[s]) for s in data)
        eq *= 1 - turn * cost
        res.turnover += turn
        w = target
        res.equity.append((nd, eq))

    res.exposure = expo_days / max(len(dates) - 1, 1)
    return res


def run_xs(name: str, universe: str, lookback: int, k: int, cost: float, rebal_days: int = 7) -> Result:
    """횡단면 모멘텀: L일 수익률 상위 K개 중 SMA50 위인 코인만 동일비중(1/K) 보유.

    Args:
        name: 전략 이름
        universe: 유니버스 키
        lookback: 모멘텀 산정 기간(일)
        k: 보유 코인 수
        cost: 편도 비용
        rebal_days: 리밸런싱 주기(일)

    Returns:
        Result
    """
    dates, data = _align(_UNIVERSES[universe])
    closes = {s: [] for s in data}
    w = {s: 0.0 for s in data}
    eq = 1.0
    res = Result(name, universe)
    expo_days = 0.0

    for i, d in enumerate(dates[:-1]):
        nd = dates[i + 1]
        day_ret = 0.0
        for s, wt in w.items():
            if wt and d in data[s] and nd in data[s]:
                day_ret += wt * (data[s][nd]["open"] / data[s][d]["open"] - 1)
        eq *= 1 + day_ret
        expo_days += sum(w.values())
        for s in data:
            if d in data[s]:
                closes[s].append(data[s][d]["close"])
        target = dict(w)
        if i % rebal_days == 0:
            scored = []
            for s, c in closes.items():
                if d not in data[s] or nd not in data[s] or len(c) < max(lookback, 50) + 1:
                    continue
                if c[-1] <= sum(c[-50:]) / 50:
                    continue
                scored.append((c[-1] / c[-lookback - 1] - 1, s))
            scored.sort(reverse=True)
            picks = {s for r, s in scored[:k] if r > 0}
            target = {s: (1.0 / k if s in picks else 0.0) for s in data}
        # 상장폐지/데이터 공백 코인은 강제 현금화
        for s in data:
            if target[s] and nd not in data[s]:
                target[s] = 0.0
        turn = sum(abs(target[s] - w[s]) for s in data)
        eq *= 1 - turn * cost
        res.turnover += turn
        w = target
        res.equity.append((nd, eq))

    res.exposure = expo_days / max(len(dates) - 1, 1)
    return res


# ────────────────────────────────────────────────────────────────────────── #
#  지표
# ────────────────────────────────────────────────────────────────────────── #
def _stats(eq: list[tuple[str, float]], start: str = "", end: str = "9999") -> dict:
    """구간 성과 지표 (CAGR·MDD·Sharpe·Calmar).

    Args:
        eq: [(날짜, 누적자산)]
        start: 구간 시작일(포함 초과)
        end: 구간 종료일(포함)

    Returns:
        {cagr, mdd, sharpe, calmar, total}
    """
    seg = [(d, v) for d, v in eq if start < d <= end]
    if len(seg) < 30:
        return {}
    vals = [v for _, v in seg]
    rets = [vals[i] / vals[i - 1] - 1 for i in range(1, len(vals))]
    years = len(vals) / 365
    total = vals[-1] / vals[0] - 1
    cagr = (vals[-1] / vals[0]) ** (1 / years) - 1 if vals[-1] > 0 else -1
    peak, mdd = vals[0], 0.0
    for v in vals:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    mu = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / len(rets)) or 1e-12
    return {
        "total": total, "cagr": cagr, "mdd": mdd,
        "sharpe": mu / sd * math.sqrt(365),
        "calmar": cagr / abs(mdd) if mdd else 0.0,
    }


def _yearly(eq: list[tuple[str, float]]) -> dict[str, float]:
    """연도별 수익률."""
    out, prev, cur_y, last = {}, eq[0][1], eq[0][0][:4], eq[0][1]
    for d, v in eq:
        y = d[:4]
        if y != cur_y:
            out[cur_y] = last / prev - 1
            prev, cur_y = last, y
        last = v
    out[cur_y] = last / prev - 1
    return out


# ────────────────────────────────────────────────────────────────────────── #
#  실행
# ────────────────────────────────────────────────────────────────────────── #
def build_all(cost: float) -> list[Result]:
    """전 전략 × 유니버스 결과 생성."""
    results: list[Result] = []
    for uni in _UNIVERSES:
        results.append(run_per_coin("bh", uni, lambda: _sig_bh, cost))
        for n in (20, 50, 100, 200):
            results.append(run_per_coin(f"sma{n}", uni, lambda n=n: _make_sma(n), cost))
        for e, x in ((20, 10), (55, 20)):
            results.append(run_per_coin(f"don{e}_{x}", uni, lambda e=e, x=x: _make_donchian(e, x), cost))
        if len(_UNIVERSES[uni]) >= 6:
            for lb, k in ((30, 3), (60, 3), (30, 5)):
                results.append(run_xs(f"xs{lb}k{k}", uni, lb, k, cost))
    return results


def _fmt(s: dict) -> str:
    if not s:
        return f"{'-':>32}"
    return f"{s['cagr']*100:+7.1f}% {s['mdd']*100:6.1f}% {s['sharpe']:5.2f} {s['calmar']:5.2f}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cost", type=float, default=0.001, help="편도 비용(수수료+슬리피지), 기본 0.1%%")
    args = ap.parse_args()

    results = build_all(args.cost)
    hdr = f"{'CAGR':>8} {'MDD':>6} {'Shrp':>5} {'Calm':>5}"
    print(f"편도비용 {args.cost*100:.2f}% | IS ≤{_IS_END} < OOS | 최근1년 = 2025-12-04~")
    print(f"{'전략':10} {'유니버스':8} {'노출':>4} {'회전/년':>6} | 전체 {hdr} | IS {hdr} | OOS {hdr} | 최근1년")
    for r in results:
        full, is_, oos = _stats(r.equity), _stats(r.equity, end=_IS_END), _stats(r.equity, start=_IS_END)
        last1 = _stats(r.equity, start="2025-12-04")
        yrs = len(r.equity) / 365
        print(f"{r.name:10} {r.universe:8} {r.exposure*100:3.0f}% {r.turnover/yrs:6.1f} | "
              f"{_fmt(full)} | {_fmt(is_)} | {_fmt(oos)} | {last1.get('total', 0)*100:+6.1f}%")

    print("\n연도별 수익률 (BTC+ETH)")
    sel = [r for r in results if r.universe == "BTC+ETH"]
    years = sorted(_yearly(sel[0].equity))
    print(f"{'전략':10} " + " ".join(f"{y:>7}" for y in years))
    for r in sel:
        yr = _yearly(r.equity)
        print(f"{r.name:10} " + " ".join(f"{yr.get(y, 0)*100:+6.0f}%" for y in years))


if __name__ == "__main__":
    main()
