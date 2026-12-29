"""일봉 추세추종 매매기 (v6.0)

5분봉 단타 엔진을 대체하는 저빈도 전략. 백테스트(`backtest/trend_daily.py`)에서
BTC+ETH SMA50 규칙이 OOS(2022~) CAGR +34%·MDD -31%(매수보유 -3%/-65%)로 검증됨.

규칙:
  - 매일 09:05 KST(업비트 일봉 마감 09:00 직후) 1회 실행
  - 코인별 전일 종가 > SMA(N)이면 보유, 아니면 전량 매도
  - 신규 진입 시 진입금 = (KRW + 대상 코인 평가액) / 대상 코인 수
  - 보유 중 비중 리밸런싱은 하지 않음 (회전 최소화)
  - 보유 여부는 거래소 실잔고로 판단 → 상태 파일 없음, 재시작해도 멱등

부수 정리:
  - 대상 외 코인 중 최소주문금액 이상인 잔여분은 매도 (봇 전용 계정 전제)
"""
from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import requests

from config import settings
from core import BaseExchangeClient
from database import TradeRepository

logger = logging.getLogger(__name__)

# ── 상수 ─────────────────────────────────────────────────────────────────── #
_UPBIT_DAYS_URL = "https://api.upbit.com/v1/candles/days"
_MIN_ORDER_KRW = 5_100        # 양 거래소 최소주문 5,000원 + 여유
_FEE_BUFFER = 1.003           # 매수 시 수수료 몫 KRW 여유
_FILL_WAIT_SEC = 2.0          # 시장가 체결 반영 대기


@dataclass
class TrendSignal:
    """코인별 일봉 추세 신호."""
    symbol: str
    date: str          # 기준 일봉 날짜 (UTC)
    close: float
    sma: float
    on: bool


def _floor8(x: float) -> float:
    """수량을 소수점 8자리로 내림 (잔고 초과 주문 방지)."""
    return math.floor(x * 1e8) / 1e8


class TrendFollower:
    """BTC/ETH 일봉 SMA 추세추종 매매기.

    Args:
        client: 거래소 클라이언트 (빗썸/업비트)
        repo: 거래 기록 저장소
        notifier: TelegramBot (선택)
        is_paused: 일시정지 여부 콜백 (텔레그램 /pause 연동)
    """

    def __init__(
        self,
        client: BaseExchangeClient,
        repo: TradeRepository,
        notifier=None,
        is_paused=None,
    ):
        self._client = client
        self._repo = repo
        self._notifier = notifier
        self._is_paused = is_paused or (lambda: False)
        self._symbols = [s.strip().upper() for s in settings.TREND_SYMBOLS.split(",") if s.strip()]
        self._sma_days = settings.TREND_SMA_DAYS
        self._dry_run = settings.TREND_DRY_RUN
        self._lock = threading.Lock()
        # 기동 시 총자산 (리포트 누적 기준·직전 리포트 없을 때 시작값 폴백)
        self.daily_start_krw: float = 0.0
        self.last_signals: list[TrendSignal] = []

    def set_notifier(self, notifier) -> None:
        self._notifier = notifier

    # ────────────────────────────────────────────────────────────────────── #
    #  신호
    # ────────────────────────────────────────────────────────────────────── #
    def compute_signal(self, symbol: str) -> TrendSignal:
        """업비트 공개 일봉으로 SMA 신호 계산 (진행 중인 당일 봉 제외).

        백테스트와 동일 데이터 소스(업비트 KRW 일봉, UTC 00:00 마감)를 사용한다.
        KRW 현물가는 거래소 간 차익거래로 사실상 동일하므로 빗썸 봇에도 적용.

        Args:
            symbol: 코인 심볼

        Returns:
            TrendSignal

        Raises:
            RuntimeError: 완료 봉 수가 SMA 기간 미만이거나 API 실패
        """
        resp = requests.get(
            _UPBIT_DAYS_URL,
            params={"market": f"KRW-{symbol}", "count": self._sma_days + 5},
            timeout=10,
        )
        resp.raise_for_status()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        bars = [b for b in resp.json() if b["candle_date_time_utc"][:10] < today]
        bars.sort(key=lambda b: b["candle_date_time_utc"])
        if len(bars) < self._sma_days:
            raise RuntimeError(f"{symbol} 완료 일봉 부족: {len(bars)} < {self._sma_days}")
        closes = [float(b["trade_price"]) for b in bars[-self._sma_days:]]
        sma = sum(closes) / len(closes)
        return TrendSignal(
            symbol=symbol,
            date=bars[-1]["candle_date_time_utc"][:10],
            close=closes[-1],
            sma=sma,
            on=closes[-1] > sma,
        )

    # ────────────────────────────────────────────────────────────────────── #
    #  잔고
    # ────────────────────────────────────────────────────────────────────── #
    def _snapshot(self) -> tuple[float, dict[str, float]]:
        """KRW 가용잔고와 코인별 가용수량 조회.

        Returns:
            (KRW 가용, {심볼: 가용수량})
        """
        bal = self._client.get_balance("ALL")
        if bal.get("status") != "0000":
            raise RuntimeError(f"잔고 조회 실패: {bal}")
        data = bal["data"]
        krw = float(data.get("available_krw", 0))
        coins: dict[str, float] = {}
        for key, val in data.items():
            if key.startswith("available_") and key != "available_krw":
                amt = float(val)
                if amt > 0:
                    coins[key[len("available_"):].upper()] = amt
        return krw, coins

    def total_assets(self) -> float:
        """KRW + 대상 코인 평가액 (잔여 먼지 코인 제외).

        Returns:
            총자산(원). 시세 조회 실패 시 RuntimeError 전파 (과소평가 방지)
        """
        krw, coins = self._snapshot()
        total = krw
        for sym in self._symbols:
            units = coins.get(sym, 0.0)
            if units > 0:
                total += units * self._client.get_current_price(sym)
        return total

    # ────────────────────────────────────────────────────────────────────── #
    #  주문
    # ────────────────────────────────────────────────────────────────────── #
    def _buy(self, symbol: str, krw_amount: float, note: str) -> str:
        """시장가 매수 후 체결 수량을 잔고 차이로 확인해 기록한다."""
        krw_amount = math.floor(krw_amount)
        if self._dry_run:
            return f"[DRY] {symbol} 매수 {krw_amount:,}원"
        _, before = self._snapshot()
        res = self._client.market_buy(symbol, krw_amount)
        if res.get("status") != "0000":
            raise RuntimeError(f"{symbol} 매수 실패: {res.get('message', res)}")
        time.sleep(_FILL_WAIT_SEC)
        _, after = self._snapshot()
        units = after.get(symbol, 0.0) - before.get(symbol, 0.0)
        price = krw_amount / units if units > 0 else 0.0
        order_id = str((res.get("data") or {}).get("uuid", ""))
        try:
            self._repo.save_trade(symbol, "buy", price, units, krw_amount, order_id=order_id, note=note)
        except Exception as e:
            logger.warning(f"[추세추종] 매수 기록 실패: {e}")
        return f"🟢 {symbol} 매수 {krw_amount:,}원 ({units:.8f}개 @ {price:,.0f})"

    def _sell_all(self, symbol: str, units: float, note: str) -> str:
        """보유 전량 시장가 매도 후 KRW 증가분으로 체결액을 기록한다."""
        units = _floor8(units)
        if self._dry_run:
            return f"[DRY] {symbol} 전량매도 {units}개"
        krw_before, _ = self._snapshot()
        res = self._client.market_sell(symbol, units)
        if res.get("status") != "0000":
            raise RuntimeError(f"{symbol} 매도 실패: {res.get('message', res)}")
        time.sleep(_FILL_WAIT_SEC)
        krw_after, _ = self._snapshot()
        got = krw_after - krw_before
        price = got / units if units > 0 else 0.0
        order_id = str((res.get("data") or {}).get("uuid", ""))
        try:
            self._repo.save_trade(symbol, "sell", price, units, got, order_id=order_id, note=note)
        except Exception as e:
            logger.warning(f"[추세추종] 매도 기록 실패: {e}")
        return f"🔴 {symbol} 전량매도 {units}개 → {got:,.0f}원"

    # ────────────────────────────────────────────────────────────────────── #
    #  실행
    # ────────────────────────────────────────────────────────────────────── #
    def run_once(self, trigger: str = "스케줄") -> list[str]:
        """신호 계산 → 목표 보유 상태로 리밸런싱 → 텔레그램 보고.

        신호 하나라도 계산 실패 시 해당 코인은 현 상태 유지(부분 실패 허용).

        Args:
            trigger: 실행 계기 (로그·알림 표기용)

        Returns:
            수행 내역 문자열 목록
        """
        if not self._lock.acquire(blocking=False):
            logger.warning("[추세추종] 이전 실행이 진행 중 — 이번 실행 스킵")
            return []
        try:
            return self._run(trigger)
        finally:
            self._lock.release()

    def _run(self, trigger: str) -> list[str]:
        logger.info(f"=== [추세추종] 실행 ({trigger}) — {','.join(self._symbols)} SMA{self._sma_days} ===")
        actions: list[str] = []
        lines: list[str] = []

        # 1) 신호
        signals: dict[str, TrendSignal] = {}
        for sym in self._symbols:
            try:
                sig = self.compute_signal(sym)
                signals[sym] = sig
                gap = (sig.close / sig.sma - 1) * 100
                lines.append(
                    f"{sym}: 종가 {sig.close:,.0f} / SMA{self._sma_days} {sig.sma:,.0f} "
                    f"({gap:+.1f}%) → {'보유' if sig.on else '현금'}"
                )
                logger.info(f"[추세추종] {lines[-1]} (기준일 {sig.date})")
            except Exception as e:
                lines.append(f"{sym}: 신호 계산 실패 — 현 상태 유지 ({e})")
                logger.error(f"[추세추종] {sym} 신호 실패: {e}", exc_info=True)
        self.last_signals = list(signals.values())

        paused = self._is_paused()
        if paused:
            actions.append("⏸ 일시정지 상태 — 주문 생략")
        else:
            # 2) 청산 먼저 (KRW 확보)
            try:
                _, coins = self._snapshot()
                for sym, sig in signals.items():
                    units = coins.get(sym, 0.0)
                    if sig.on or units <= 0:
                        continue
                    value = units * self._client.get_current_price(sym)
                    if value < _MIN_ORDER_KRW:
                        continue  # 최소주문 미만 잔여분은 매도 불가 — 다음 진입 시 합산
                    note = f"[v6 추세] 청산 — 종가<SMA{self._sma_days}"
                    actions.append(self._sell_all(sym, units, note))
            except Exception as e:
                actions.append(f"⚠️ 청산 단계 오류: {e}")
                logger.error(f"[추세추종] 청산 오류: {e}", exc_info=True)

            # 3) 진입
            try:
                equity = self.total_assets()
                slot = equity / max(len(self._symbols), 1)
                for sym, sig in signals.items():
                    if not sig.on:
                        continue
                    krw, coins = self._snapshot()
                    held_value = coins.get(sym, 0.0) * self._client.get_current_price(sym)
                    if held_value >= slot * 0.5:
                        continue  # 이미 보유 중 — 비중 리밸런싱 안 함
                    amount = min(slot - held_value, krw / _FEE_BUFFER)
                    if amount < _MIN_ORDER_KRW:
                        actions.append(f"⚠️ {sym} 진입금 부족 ({amount:,.0f}원)")
                        continue
                    note = f"[v6 추세] 진입 — 종가>SMA{self._sma_days}"
                    actions.append(self._buy(sym, amount, note))
            except Exception as e:
                actions.append(f"⚠️ 진입 단계 오류: {e}")
                logger.error(f"[추세추종] 진입 오류: {e}", exc_info=True)

            # 4) 대상 외 잔여 코인 정리 (최소주문 이상만)
            if settings.TREND_SWEEP_OTHERS:
                actions.extend(self._sweep_others())

        # 5) 보고
        try:
            equity = self.total_assets()
            if not self.daily_start_krw:
                self.daily_start_krw = equity
        except Exception as e:
            equity = 0.0
            logger.warning(f"[추세추종] 총자산 조회 실패: {e}")
        for a in actions:
            logger.info(f"[추세추종] {a}")
        logger.info(f"[추세추종] 실행 완료 — 조치 {len(actions)}건 / 총자산 {equity:,.0f}원")
        if not actions:
            actions.append("변동 없음")
        msg = (
            f"📈 <b>{settings.APP_NAME} 추세추종</b> ({trigger}){' [DRY]' if self._dry_run else ''}\n"
            + "\n".join(lines)
            + "\n\n" + "\n".join(actions)
            + f"\n\n총자산(대상코인+KRW): {equity:,.0f}원"
        )
        if self._notifier:
            try:
                self._notifier.send(msg)
            except Exception as e:
                logger.warning(f"[추세추종] 알림 발송 실패: {e}")
        return actions

    def _sweep_others(self) -> list[str]:
        """대상 외 코인 중 최소주문금액 이상 보유분 전량 매도."""
        out: list[str] = []
        try:
            _, coins = self._snapshot()
        except Exception as e:
            return [f"⚠️ 잔여 정리 잔고 조회 실패: {e}"]
        for sym, units in coins.items():
            if sym in self._symbols:
                continue
            try:
                price = self._client.get_current_price(sym)
            except Exception:
                continue  # 상폐·거래정지 등 시세 없음
            if units * price < _MIN_ORDER_KRW:
                continue
            try:
                out.append(self._sell_all(sym, units, "[v6 추세] 대상 외 잔여 정리"))
            except Exception as e:
                out.append(f"⚠️ {sym} 잔여 정리 실패: {e}")
        return out
