"""일별 리포트 시작값 테스트 — 직전 리포트 종료 총자산을 당일 시작으로 사용.

실행: .venv/bin/python -m unittest tests.test_daily_report -v
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from scheduler.jobs import TradingScheduler


class _Client:
    def get_krw_balance_detail(self):
        return {"total": 110_000.0}

    def get_balance(self, currency="ALL"):
        return {"status": "0000", "data": {}}


def _run(prev):
    repo = mock.MagicMock()
    repo.get_recent_trades.return_value = []
    repo.get_previous_daily_report.return_value = prev
    repo.upsert_daily_report.side_effect = lambda **kw: SimpleNamespace(
        pnl_krw=kw["ending_krw"] - kw["starting_krw"], pnl_pct=0.0,
    )
    notifier = mock.MagicMock()
    sch = TradingScheduler(_Client(), repo, lambda: 100_000.0, notifier=notifier)
    sch._job_save_daily_report()
    return repo.upsert_daily_report.call_args.kwargs, notifier.notify_daily_report.call_args.kwargs


class DailyReportTest(unittest.TestCase):
    def test_uses_previous_ending(self):
        saved, sent = _run(SimpleNamespace(ending_krw=108_000.0))
        self.assertEqual(saved["starting_krw"], 108_000.0)
        self.assertEqual(sent["pnl_krw"], 2_000.0)
        self.assertEqual(sent["boot_krw"], 100_000.0)

    def test_fallback_to_boot_when_no_previous(self):
        saved, _ = _run(None)
        self.assertEqual(saved["starting_krw"], 100_000.0)


if __name__ == "__main__":
    unittest.main()
