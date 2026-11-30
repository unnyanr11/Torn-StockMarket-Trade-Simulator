import csv
import io
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen
from zipfile import ZipFile

from dashboard import Dashboard
from feeds import StockHistory
from simulator import DAY, Simulator, utc
from test_simulator import START, forecast, quote


class DashboardTest(unittest.TestCase):
    def test_db1_through_db9_chart_history_without_worker(self):
        trade_date = utc(START).date().isoformat()
        shards = {key: f"db{key}" for key in range(1, 10)}

        def market_query(dsn, sql, params):
            stock = params[-1] if "generate_series" in sql else params[0]
            self.assertEqual(dsn, f"db{(stock + 1) // 2}")
            if "generate_series" in sql:
                return [{"day": utc(START).date()}]
            return [{"observed_at": utc(START), "price": "101.25"}]

        with tempfile.TemporaryDirectory() as directory, patch("feeds.query", side_effect=market_query):
            with ThreadingHTTPServer(("127.0.0.1", 0), Dashboard) as server:
                server.database = Path(directory) / "absent.sqlite3"
                server.history = StockHistory(shards)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    base = f"http://127.0.0.1:{server.server_port}"
                    for stock in (1, 3, 5, 7, 9, 11, 13, 15, 18):
                        with urlopen(f"{base}/api/dashboard?stock={stock}") as response:
                            board = json.load(response)
                        self.assertEqual(board["dates"], [trade_date])
                        self.assertEqual(board["history"], [{"quote_at": START, "price": "101.25"}])
                        self.assertEqual(board["ticks"], [])
                        self.assertEqual(board["trades"], [])
                    with urlopen(f"{base}/download/chart?stock=18&date={trade_date}") as response:
                        downloaded = next(csv.DictReader(io.StringIO(response.read().decode())))
                    self.assertEqual(downloaded["price"], "101.25")
                    self.assertEqual(downloaded["source"], "stock history")
                    with urlopen(f"{base}/api/dashboard?stock=19") as response:
                        self.assertEqual(json.load(response)["history"], [])
                finally:
                    server.shutdown()
                    thread.join()

    def test_paper_fills_chart_and_date_downloads(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "simulator.sqlite3"
            sim = Simulator(database, START)
            self.addCleanup(sim.db.close)

            first = dict(quote(START), dip_coverage=True, dip_below_mean=True,
                         dip_recovering=True, dip_drop=-0.002)
            sim.poll(START, ([first], {1: forecast(START)}, {}, {}, []), {})
            sim.poll(START + 60, ([quote(START + 60)], {}, {}, {}, []), {})
            sim.poll(START + 120, ([quote(START + 120, "99")], {}, {}, {}, []), {})
            sim.poll(START + 180, ([quote(START + 180, "99")], {}, {}, {}, []), {})
            sim.poll(START + DAY, ([], {}, {}, {}, []), {})

            with ThreadingHTTPServer(("127.0.0.1", 0), Dashboard) as server:
                server.database = database
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    base = f"http://127.0.0.1:{server.server_port}"
                    trade_date = utc(START).date().isoformat()
                    report_date = utc(START + DAY).date().isoformat()
                    with urlopen(f"{base}/api/dashboard?stock=1&date={trade_date}") as response:
                        board = json.load(response)
                    self.assertEqual(board["dates"], [report_date, trade_date])
                    self.assertEqual([t["side"] for t in board["trades"]], ["sell", "buy"])
                    self.assertEqual(board["trades"][0]["pnl"], "-21980.000")
                    self.assertEqual(board["trades"][1]["closed_pnl"], "-21980.000")
                    self.assertEqual(board["ticks"][0]["dip"], "recovering")
                    self.assertEqual(board["ticks"][0]["short_ml"], "buy")

                    with urlopen(f"{base}/download/trades?date={trade_date}") as response:
                        self.assertIn(trade_date, response.headers["Content-Disposition"])
                        self.assertEqual(next(csv.DictReader(io.StringIO(response.read().decode())))["side"], "sell")
                    with urlopen(f"{base}/download/chart?stock=1&date={trade_date}") as response:
                        self.assertIn("torn-chart-TSB", response.headers["Content-Disposition"])
                        self.assertIn(b"recovering", response.read())
                    with urlopen(f"{base}/download/report/{START + DAY}") as response:
                        with ZipFile(io.BytesIO(response.read())) as archive:
                            self.assertIn("summary.json", archive.namelist())
                    with self.assertRaises(HTTPError) as error:
                        urlopen(f"{base}/api/dashboard?date=wrong")
                    self.assertEqual(error.exception.code, 400)
                finally:
                    server.shutdown()
                    thread.join()


if __name__ == "__main__":
    unittest.main()
