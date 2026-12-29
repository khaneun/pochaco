"""TrendFollower 주문 로직 테스트 (가짜 거래소 클라이언트).

실행: .venv/bin/python -m unittest tests.test_trend_follower -v
"""
from __future__ import annotations

import unittest
from unittest import mock

from strategy import trend_follower as tf
from strategy.trend_follower import TrendFollower, TrendSignal


class FakeClient:
    """잔고·시세를 메모리로 흉내내는 거래소 클라이언트 (수수료 0.05%)."""

    def __init__(self, krw: float, coins: dict[str, float], prices: dict[str, float]):
        self.krw = krw
        self.coins = dict(coins)
        self.prices = prices
        self.orders: list[tuple] = []

    def get_balance(self, currency="ALL"):
        data = {"available_krw": str(self.krw)}
        for s, u in self.coins.items():
            data[f"available_{s.lower()}"] = str(u)
        return {"status": "0000", "data": data}

    def get_current_price(self, symbol):
        if symbol not in self.prices:
            raise RuntimeError("시세 없음")
        return self.prices[symbol]

    def market_buy(self, symbol, krw_amount):
        self.orders.append(("buy", symbol, krw_amount))
        self.krw -= krw_amount * 1.0005
        self.coins[symbol] = self.coins.get(symbol, 0) + krw_amount / self.prices[symbol]
        return {"status": "0000", "data": {"uuid": "b"}}

    def market_sell(self, symbol, units):
        self.orders.append(("sell", symbol, units))
        assert units <= self.coins[symbol] + 1e-12, "잔고 초과 매도"
        self.coins[symbol] -= units
        self.krw += units * self.prices[symbol] * 0.9995
        return {"status": "0000", "data": {"uuid": "s"}}


def _sig(sym: str, on: bool) -> TrendSignal:
    return TrendSignal(sym, "2026-12-04", 100.0, 90.0 if on else 110.0, on)


class TrendFollowerTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(tf.time, "sleep", lambda *_: None)
        p.start()
        self.addCleanup(p.stop)
        s = mock.patch.multiple(
            tf.settings, TREND_SYMBOLS="BTC,ETH", TREND_SMA_DAYS=50,
            TREND_DRY_RUN=False, TREND_SWEEP_OTHERS=True,
        )
        s.start()
        self.addCleanup(s.stop)
        self.repo = mock.Mock()

    def _make(self, client, signals: dict[str, bool], paused=False) -> TrendFollower:
        t = TrendFollower(client, self.repo, is_paused=lambda: paused)
        t.compute_signal = lambda sym: _sig(sym, signals[sym])
        return t

    def test_진입_동일비중(self):
        c = FakeClient(100_000, {}, {"BTC": 70_000_000, "ETH": 2_000_000})
        self._make(c, {"BTC": True, "ETH": True}).run_once("t")
        buys = [o for o in c.orders if o[0] == "buy"]
        self.assertEqual([o[1] for o in buys], ["BTC", "ETH"])
        self.assertAlmostEqual(buys[0][2], 50_000, delta=1)
        self.assertGreater(buys[1][2], 49_000)   # 두 번째는 수수료만큼 적음
        self.assertGreaterEqual(c.krw, 0)

    def test_재실행_멱등(self):
        c = FakeClient(100_000, {}, {"BTC": 70_000_000, "ETH": 2_000_000})
        t = self._make(c, {"BTC": True, "ETH": True})
        t.run_once("1")
        n = len(c.orders)
        t.run_once("2")
        self.assertEqual(len(c.orders), n, "보유 중 재실행 시 추가 주문 없어야 함")

    def test_신호이탈_전량매도(self):
        c = FakeClient(50_000, {"BTC": 0.0007}, {"BTC": 70_000_000, "ETH": 2_000_000})
        self._make(c, {"BTC": False, "ETH": False}).run_once("t")
        self.assertEqual(c.orders, [("sell", "BTC", 0.0007)])
        self.assertAlmostEqual(c.coins["BTC"], 0, places=10)

    def test_최소주문_미만_잔여는_건드리지_않음(self):
        c = FakeClient(90_000, {"BTC": 0.00002, "USDT": 3.3}, {"BTC": 70_000_000, "USDT": 1_370})
        self._make(c, {"BTC": False, "ETH": False}).run_once("t")
        self.assertEqual(c.orders, [])

    def test_대상외_코인_정리_시세없는건_스킵(self):
        c = FakeClient(10_000, {"XRP": 10.0, "FANC": 2000.0}, {"BTC": 1, "ETH": 1, "XRP": 3_000})
        self._make(c, {"BTC": False, "ETH": False}).run_once("t")
        self.assertEqual(c.orders, [("sell", "XRP", 10.0)])

    def test_일시정지면_주문없음(self):
        c = FakeClient(100_000, {}, {"BTC": 70_000_000, "ETH": 2_000_000})
        self._make(c, {"BTC": True, "ETH": True}, paused=True).run_once("t")
        self.assertEqual(c.orders, [])

    def test_신호실패_코인은_현상태유지(self):
        c = FakeClient(100_000, {"ETH": 0.025}, {"BTC": 70_000_000, "ETH": 2_000_000})
        t = TrendFollower(c, self.repo)

        def sig(sym):
            if sym == "ETH":
                raise RuntimeError("API 실패")
            return _sig(sym, True)
        t.compute_signal = sig
        t.run_once("t")
        self.assertEqual([o[1] for o in c.orders], ["BTC"])   # ETH 매도 안 함
        self.assertEqual(c.coins["ETH"], 0.025)

    def test_실제_업비트_신호_계산(self):
        """네트워크 필요 — 공개 API로 SMA 신호가 계산되는지 (실패 시 스킵)."""
        t = TrendFollower(FakeClient(0, {}, {}), self.repo)
        try:
            s = t.compute_signal("BTC")
        except Exception as e:
            self.skipTest(f"네트워크 불가: {e}")
        self.assertGreater(s.sma, 0)
        self.assertEqual(s.on, s.close > s.sma)


if __name__ == "__main__":
    unittest.main()
