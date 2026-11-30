import io
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile

from simulator import DAY, HELPER, LONG, SHORT, Simulator

START = 1_800_000_000


def quote(at, price="100", stock=1):
    return {"stock_id": stock, "at": at, "price": price}


def forecast(at, signal="Buy", approved=True):
    return {"status": "ready", "signal": signal, "origin_minute": at // 60,
            "computed_at": at, "origin_price": 100, "predicted_price": 102,
            "validation": {"approved": approved}}


def weekly(at, signal, stock=1, target=None):
    return {stock: {"origin_week": "2027-01-04", "target_week": "2027-01-11",
                    "origin_price": "100", "predicted_price": "90" if signal == "sell" else "110",
                    "issued_at": at, "target": target or at + DAY,
                    "signal": signal, "validation_status": "validated"}}


class SimulatorTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.sim = Simulator(self.path / "state.sqlite3", START)
        self.addCleanup(self.sim.db.close)

    def poll(self, at, quotes=(), short=None, long=None, helper=None, outcomes=None):
        self.sim.poll(at, (quotes, short or {}, long or {}, helper or {}, []), outcomes or {})

    def fills(self):
        return self.sim.rows("select * from fills order by id")

    def test_next_quote_fee_persistence_and_download(self):
        self.poll(START, [quote(START)], {1: forecast(START)})
        self.poll(START + 60, [quote(START)], {1: forecast(START)})
        self.assertEqual(self.fills(), [])
        self.poll(START + 120, [quote(START + 60)])
        buy, = self.fills()
        self.assertEqual((buy["side"], buy["quote_at"], buy["shares"], buy["fee"]),
                         ("buy", START + 60, 20000, "0"))

        self.sim.db.close()
        self.sim = Simulator(self.path / "state.sqlite3", START + 150)
        self.addCleanup(self.sim.db.close)
        self.poll(START + 180, [quote(START + 180, "102")])
        self.poll(START + 240, [quote(START + 240, "102")])
        _, sell = self.fills()
        self.assertEqual(sell["side"], "sell")
        self.assertEqual(Decimal(sell["fee"]), Decimal("2040"))
        self.assertEqual(Decimal(sell["pnl"]), Decimal("37960"))
        self.assertEqual(Decimal(self.sim.get("cash")), Decimal("10037960"))

        self.poll(START + 3600, [quote(START + 3600, "102")])
        self.poll(START + DAY)
        self.poll(START + DAY + 60)
        self.sim.export(self.path / "reports")
        first, = (self.path / "reports").glob("*.zip")
        with ZipFile(io.BytesIO(first.read_bytes())) as report:
            self.assertIsNone(report.testzip())
            summary = json.loads(report.read("summary.json"))
            self.assertEqual(Decimal(summary["period_net_pnl"]), Decimal("37960"))
            self.assertEqual(summary["forecasts"][SHORT]["direction_accuracy"], 1)
            self.assertEqual(summary["forecasts"][SHORT]["mean_absolute_return_error_pct"], 0)
            self.assertEqual(summary["forecasts"][SHORT]["no_change_baseline_error_pct"], 2)
            self.assertEqual(len(report.read("trades.csv").splitlines()), 3)

    def test_weekly_veto_and_unapproved_short(self):
        self.poll(START, [quote(START)], {1: forecast(START)}, weekly(START, "sell"))
        self.assertEqual([], self.sim.rows("select * from orders"))
        now = START + 60
        self.poll(now, [quote(now)], {1: forecast(now, approved=False)})
        self.assertEqual([], self.sim.rows("select * from orders"))
        now += 60
        self.poll(now, [quote(now)], long=weekly(now, "buy"))
        self.assertEqual([], self.sim.rows("select * from orders"))

    def test_helper_entry_waits_for_limit_and_weekly_scores_at_target(self):
        helper = {1: {"signal": "Buy", "plan": {
            "buy": {"timestamp": START, "price": 100},
            "sell": {"timestamp": START + 3600, "price": 101},
        }}}
        long = weekly(START, "buy", target=START + 3600)
        self.poll(START, [quote(START)], long=long, helper=helper)
        order, = self.sim.rows("select * from orders")
        self.assertEqual(order["source"], HELPER)
        self.assertIn(LONG, order["reason"])
        self.poll(START + 60, [quote(START + 60, "101")])
        self.assertEqual([], self.fills())
        self.poll(START + 3600, [quote(START + 3600, "101")],
                  outcomes={(1, "2027-01-11"): "110"})
        rows = self.sim.rows("select source,status,direction_hit from forecasts order by source")
        self.assertEqual(rows, [
            {"source": LONG, "status": "scored", "direction_hit": 1},
            {"source": HELPER, "status": "scored", "direction_hit": 1},
        ])

    def test_stale_quotes_and_strict_cap(self):
        self.sim.set("cash", "20000000")
        self.sim.db.commit()
        self.poll(START, [quote(START - 181, stock=99)] + [quote(START, stock=n) for n in range(1, 8)],
                  {n: forecast(START) for n in range(1, 8)})
        self.poll(START + 60, [quote(START + 60, stock=n) for n in range(1, 8)])
        self.assertEqual(len(self.fills()), 5)
        self.assertEqual(sum(Decimal(row["price"]) * row["shares"] for row in self.fills()),
                         Decimal("10000000"))
        self.assertFalse(self.sim.rows("select * from marks where stock=99"))

    def test_no_fabricated_fill_or_target_quote_after_outage(self):
        self.poll(START, [quote(START)], {1: forecast(START)})
        self.poll(START + 600, [quote(START + 600)])
        self.assertEqual([], self.fills())
        self.poll(START + 4000, [quote(START + 4000)])
        result, = self.sim.rows("select status,actual from forecasts")
        self.assertEqual(result, {"status": "missing_quote", "actual": None})


if __name__ == "__main__":
    unittest.main()
