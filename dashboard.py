"""Serve the read-only Torn paper-trading dashboard on localhost."""
import argparse
import csv
import io
import json
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from simulator import DAY, SELL_FEE, START_CASH, utc

SYMBOLS = (
    "TSB TCI SYS LAG IOU GRN THS YAZ TCT CNC MSG TMI TCP IIL FHG SYM LSC PRN EWM TCM "
    "ELT HRG TGP MUN WSU IST BAG EVL MCS WLT TCC ASS CBD LOS PTS"
).split()
STATIC = {
    "/": ("index.html", "text/html"),
    "/dashboard.css": ("dashboard.css", "text/css"),
    "/dashboard.js": ("dashboard.js", "text/javascript"),
}
WEB = Path(__file__).resolve().with_name("web")


def rows(db, query, args=()):
    return [dict(row) for row in db.execute(query, args)]


def bounds(day):
    parsed = date.fromisoformat(day)
    if day != parsed.isoformat():
        raise ValueError("Use YYYY-MM-DD for the trading date.")
    start = int(datetime.combine(parsed, time(), timezone.utc).timestamp())
    return start, start + DAY


def trade_rows(db, start, end):
    trades = rows(db, """
        select f.*, closing.pnl as closed_pnl, m.price as mark
        from fills f
        left join fills closing on f.side='buy' and closing.id=(
            select s.id from fills s where s.stock=f.stock and s.id>f.id and s.side='sell'
            order by s.id limit 1
        )
        left join marks m on m.stock=f.stock and f.side='buy' and closing.id is null
        where f.at>=? and f.at<? order by f.id desc
    """, (start, end))
    for trade in trades:
        mark = trade.pop("mark")
        closed_pnl = trade.pop("closed_pnl")
        trade["stock_symbol"] = SYMBOLS[trade["stock"] - 1]
        trade["outlay"] = str(Decimal(trade["price"]) * trade["shares"])
        trade["open_pnl"] = None
        trade["closed_pnl"] = closed_pnl
        if mark is not None:
            value = trade["shares"] * Decimal(mark) * (1 - SELL_FEE)
            trade["open_pnl"] = str(value - Decimal(trade["outlay"]))
    return trades


def chart_rows(db, stock, start, end):
    ticks = rows(db, """
        select at,quote_at,price,helper,short_ml,long_ml,dip from chart_ticks
        where stock=? and at>=? and at<? order by at
    """, (stock, start, end)) if db.execute("select 1 from sqlite_master where name='chart_ticks'").fetchone() else []
    if not ticks:
        ticks = rows(db, """
            select at,at as quote_at,price,null as helper,null as short_ml,null as long_ml,null as dip
            from marks where stock=? and at>=? and at<?
        """, (stock, start, end))
    return ticks


def dashboard_data(db, stock, selected=None):
    reports = rows(db, "select ending from reports order by ending desc")
    new_tables = db.execute("select 1 from sqlite_master where name='chart_days'").fetchone()
    dates = rows(db, "select distinct date(at,'unixepoch') as day from fills")
    dates += rows(db, "select distinct date(at,'unixepoch') as day from marks")
    if new_tables:
        dates += rows(db, "select day from chart_days")
    market_days = {row["day"] for row in dates}
    days = sorted(market_days |
                  {utc(row["ending"]).date().isoformat() for row in reports}, reverse=True)
    latest = max(market_days) if market_days else (days[0] if days else datetime.now(timezone.utc).date().isoformat())
    day = selected or latest
    start, end = bounds(day)
    trades = trade_rows(db, start, end)
    ticks = chart_rows(db, stock, start, end)
    cash = db.execute("select cash from fills where at<? order by id desc limit 1", (end,)).fetchone()
    last_poll = db.execute("select at,quotes,errors from polls order by at desc limit 1").fetchone()
    return dict(day=day, dates=days, stock=stock, symbols=SYMBOLS, ticks=ticks, trades=trades,
                cash=cash["cash"] if cash else str(START_CASH),
                reports=[row["ending"] for row in reports if start <= row["ending"] < end],
                last_poll=dict(last_poll) if last_poll else None)


class Dashboard(BaseHTTPRequestHandler):
    def send_payload(self, data, content_type, filename=None, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, payload, status=200):
        self.send_payload(json.dumps(payload).encode(), "application/json", status=status)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in STATIC:
            name, mime = STATIC[url.path]
            return self.send_payload((WEB / name).read_bytes(), mime + "; charset=utf-8")

        if url.path not in ("/api/dashboard", "/download/trades", "/download/chart") and not re.fullmatch(
                r"/download/report/[0-9]{1,12}", url.path):
            return self.send_error(404)
        params = parse_qs(url.query)
        day = params.get("date", [None])[0]
        try:
            if day is not None:
                bounds(day)
            stock = int(params.get("stock", ["1"])[0])
            if not 1 <= stock <= len(SYMBOLS):
                raise ValueError("Invalid stock ID.")
        except ValueError:
            return self.send_json({"error": "Invalid trading date or stock."}, 400)
        if not self.server.database.is_file():
            if url.path == "/api/dashboard":
                return self.send_json(dict(day=day, dates=[], stock=stock, symbols=SYMBOLS,
                                           ticks=[], trades=[], cash=str(START_CASH),
                                           reports=[], last_poll=None))
            return self.send_error(404)

        try:
            with closing(sqlite3.connect(self.server.database.as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                with db:
                    db.execute("begin")
                    if url.path == "/api/dashboard":
                        return self.send_json(dashboard_data(db, stock, day))
                    if url.path in ("/download/trades", "/download/chart"):
                        if day is None:
                            return self.send_error(400, "Choose a trading date.")
                        if url.path == "/download/trades":
                            data = trade_rows(db, *bounds(day))
                            filename = f"torn-trades-{day}.csv"
                        else:
                            data = chart_rows(db, stock, *bounds(day))
                            filename = f"torn-chart-{SYMBOLS[stock - 1]}-{day}.csv"
                        if not data:
                            return self.send_error(404, "No data for this date.")
                        output = io.StringIO()
                        writer = csv.DictWriter(output, list(data[0]))
                        writer.writeheader()
                        writer.writerows(data)
                        return self.send_payload(output.getvalue().encode(), "text/csv; charset=utf-8", filename)
                    ending = int(url.path.rsplit("/", 1)[-1])
                    report = db.execute("select archive from reports where ending=?", (ending,)).fetchone()
                    if report is None:
                        return self.send_error(404, "No report for this window.")
                    return self.send_payload(report["archive"], "application/zip",
                                             f"torn-{utc(ending):%Y%m%dT%H%M%SZ}.zip")
        except sqlite3.OperationalError:
            self.send_json({"error": "The simulator ledger is temporarily unavailable."}, 503)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("var"))
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Dashboard) as server:
        server.database = args.data_dir.resolve() / "simulator.sqlite3"
        print(f"Torn simulator dashboard at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
