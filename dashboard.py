"""Serve the read-only Torn paper-trading dashboard on localhost."""
import argparse
import csv
import io
import json
import logging
import re
import sqlite3
from contextlib import closing, nullcontext
from datetime import date, datetime, time, timezone
from decimal import Decimal
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from feeds import StockHistory, stock_shards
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
    if db is None:
        return []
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


def history_rows(history, stock, start, end):
    if history is None or not history.configured(stock):
        return [], False
    try:
        return history.prices(stock, start, end), False
    except Exception as error:
        logging.warning("Chart prices for DB%s: %s", (stock + 1) // 2, type(error).__name__)
        return [], True


def chart_download(history, db, stock, start, end):
    points, failed = history_rows(history, stock, start, end)
    ticks = chart_rows(db, stock, start, end)
    sampled = {tick["quote_at"] for tick in ticks}
    combined = [{"at": None, **point, "helper": None, "short_ml": None,
                 "long_ml": None, "dip": None, "source": "stock history"}
                for point in points if point["quote_at"] not in sampled]
    combined.extend({**tick, "source": "simulator"} for tick in ticks)
    return sorted(combined, key=lambda row: (row["quote_at"], row["at"] or 0)), failed


def dashboard_data(db, stock, selected=None, history=None):
    reports = rows(db, "select ending from reports order by ending desc") if db else []
    market_days = set()
    if db:
        dates = rows(db, "select distinct date(at,'unixepoch') as day from fills")
        dates += rows(db, "select distinct date(at,'unixepoch') as day from marks")
        if db.execute("select 1 from sqlite_master where name='chart_days'").fetchone():
            dates += rows(db, "select day from chart_days")
        market_days.update(row["day"] for row in dates)
    dates_failed = False
    if history is not None and history.configured(stock):
        try:
            market_days.update(history.days(stock))
        except Exception as error:
            logging.warning("Chart dates for DB%s: %s", (stock + 1) // 2, type(error).__name__)
            dates_failed = True
    days = sorted(market_days |
                  {utc(row["ending"]).date().isoformat() for row in reports}, reverse=True)
    latest = max(market_days) if market_days else (days[0] if days else datetime.now(timezone.utc).date().isoformat())
    day = selected or latest
    start, end = bounds(day)
    trades = trade_rows(db, start, end) if db else []
    ticks = chart_rows(db, stock, start, end)
    prices, prices_failed = history_rows(history, stock, start, end)
    cash = db.execute("select cash from fills where at<? order by id desc limit 1", (end,)).fetchone() if db else None
    last_poll = db.execute("select at,quotes,errors from polls order by at desc limit 1").fetchone() if db else None
    return dict(day=day, dates=days, stock=stock, symbols=SYMBOLS, ticks=ticks, trades=trades,
                history=prices, history_error=dates_failed or prices_failed,
                cash=cash["cash"] if cash else str(START_CASH),
                reports=[row["ending"] for row in reports if start <= row["ending"] < end],
                last_poll=dict(last_poll) if last_poll else None)


def response(data, content_type, filename=None, status=200):
    headers = [
        ("Content-Type", content_type),
        ("Content-Length", str(len(data))),
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
        ("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'"),
    ]
    if filename:
        headers.append(("Content-Disposition", f'attachment; filename="{filename}"'))
    return status, headers, data


def json_response(payload, status=200):
    return response(json.dumps(payload).encode(), "application/json", status=status)


def error_response(status, message=None):
    return json_response({"error": message or HTTPStatus(status).phrase}, status)


def dashboard_response(target, database=None, history=None):
    url = urlsplit(target)
    if url.path in STATIC:
        name, mime = STATIC[url.path]
        return response((WEB / name).read_bytes(), mime + "; charset=utf-8")

    if url.path not in ("/api/dashboard", "/download/trades", "/download/chart") and not re.fullmatch(
            r"/download/report/[0-9]{1,12}", url.path):
        return error_response(404)
    params = parse_qs(url.query)
    day = params.get("date", [None])[0]
    try:
        if day is not None:
            bounds(day)
        stock = int(params.get("stock", ["1"])[0])
        if not 1 <= stock <= len(SYMBOLS):
            raise ValueError("Invalid stock ID.")
    except ValueError:
        return json_response({"error": "Invalid trading date or stock."}, 400)
    try:
        ledger = closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) \
            if database is not None and database.is_file() else nullcontext(None)
        with ledger as db:
            if db is not None:
                db.row_factory = sqlite3.Row
                db.execute("begin")
            if url.path == "/api/dashboard":
                return json_response(dashboard_data(db, stock, day, history))
            if url.path in ("/download/trades", "/download/chart"):
                if day is None:
                    return error_response(400, "Choose a trading date.")
                if url.path == "/download/trades":
                    data = trade_rows(db, *bounds(day)) if db else []
                    filename = f"torn-trades-{day}.csv"
                else:
                    data, failed = chart_download(history, db, stock, *bounds(day))
                    if failed and not data:
                        return error_response(503, "Stock history is temporarily unavailable.")
                    filename = f"torn-chart-{SYMBOLS[stock - 1]}-{day}.csv"
                if not data:
                    return error_response(404, "No data for this date.")
                output = io.StringIO()
                writer = csv.DictWriter(output, list(data[0]))
                writer.writeheader()
                writer.writerows(data)
                return response(output.getvalue().encode(), "text/csv; charset=utf-8", filename)
            ending = int(url.path.rsplit("/", 1)[-1])
            report = db.execute("select archive from reports where ending=?", (ending,)).fetchone() if db else None
            if report is None:
                return error_response(404, "No report for this window.")
            return response(report["archive"], "application/zip",
                                     f"torn-{utc(ending):%Y%m%dT%H%M%SZ}.zip")
    except sqlite3.OperationalError:
        return json_response({"error": "The simulator ledger is temporarily unavailable."}, 503)


class Dashboard(BaseHTTPRequestHandler):
    def do_GET(self):
        status, headers, body = dashboard_response(
            self.path, self.server.database, getattr(self.server, "history", None),
        )
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("var"))
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    try:
        history = StockHistory(stock_shards())
    except ValueError:
        parser.error("STOCK_ML_PROJECTS_JSON must contain valid shard connections.")
    with ThreadingHTTPServer(("127.0.0.1", args.port), Dashboard) as server:
        server.history = history
        server.database = args.data_dir.resolve() / "simulator.sqlite3"
        print(f"Torn simulator dashboard at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
