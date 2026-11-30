"""Persistent, long-only Torn paper trading and 24-hour reports."""
import argparse
import csv
import io
import json
import logging
import os
import sqlite3
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from feeds import HORIZON, LiveFeeds, utc

DAY = 86400
START_CASH = Decimal("10000000")
SELL_FEE = Decimal("0.001")
MAX_PER_STOCK = START_CASH / 5
MAX_HOLD = HORIZON * 60
QUOTE_AGE = 180
STOP_LOSS = Decimal("0.0035")
MIN_NET = Decimal("0.0005")
SHORT = "Torn Helper ML"
HELPER = "Torn Helper"
LONG = "Long Term Torn Helper ML"

SCHEMA = """
create table if not exists settings (key text primary key, value text not null);
create table if not exists marks (
    stock integer primary key, at integer not null, price text not null
);
create table if not exists positions (
    stock integer primary key, shares integer not null, entry text not null,
    opened integer not null, target text not null, source text not null
);
create table if not exists orders (
    stock integer primary key, side text not null, decided integer not null,
    price_limit text, target text, source text not null, reason text not null
);
create table if not exists fills (
    id integer primary key, stock integer not null, side text not null,
    decided integer not null, at integer not null, quote_at integer not null, price text not null,
    shares integer not null, fee text not null, pnl text, cash text not null,
    source text not null, reason text not null
);
create index if not exists fills_at on fills(at);
create index if not exists fills_stock_side on fills(stock,side,id);
create table if not exists forecasts (
    source text not null, stock integer not null, version text not null,
    seen integer not null, target integer not null, week text, action text not null,
    origin text not null, predicted text, actual text, actual_at integer,
    checked integer, direction_hit integer, status text not null default 'pending',
    primary key(source, stock, version)
);
create index if not exists forecasts_due on forecasts(status,target);
create table if not exists polls (
    at integer primary key, quotes integer not null, short integer not null,
    helper integer not null, long integer not null, errors text not null
);
create table if not exists reports (ending integer primary key, archive blob not null);
create table if not exists chart_ticks (
    stock integer not null, at integer not null, quote_at integer not null,
    price text not null, helper text, short_ml text, long_ml text, dip text,
    primary key(stock,at)
);
create table if not exists chart_days (day text primary key);
"""


def price_of(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() and result > 0 else None


def iso(timestamp):
    return utc(timestamp).isoformat().replace("+00:00", "Z")


class Simulator:
    def __init__(self, path, now):
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript(SCHEMA)
        with self.db:
            self.db.executemany("insert or ignore into settings values (?,?)", [
                ("cash", str(START_CASH)), ("next_report", str(now + DAY)),
                ("plans", "{}"), ("last_poll", "0"), ("period_equity", str(START_CASH)),
            ])

    def get(self, key):
        return self.db.execute("select value from settings where key=?", (key,)).fetchone()[0]

    def set(self, key, value):
        self.db.execute("update settings set value=? where key=?", (str(value), key))

    def rows(self, query, args=()):
        return [dict(row) for row in self.db.execute(query, args)]

    def poll(self, now, snapshot, outcomes):
        quotes, short, weekly, helper, errors = snapshot
        with self.db:
            self.db.execute("begin immediate")
            if now - int(self.get("last_poll")) < 30:
                return
            self.make_due_reports(now)
            fresh = {}
            evidence = {}
            for quote in quotes:
                stock, at = quote["stock_id"], quote["at"]
                price = price_of(quote["price"])
                if price is None or not 0 <= now - at <= QUOTE_AGE:
                    continue
                result = self.db.execute("""
                    insert into marks values (?,?,?) on conflict(stock) do update
                    set at=excluded.at,price=excluded.price where excluded.at>marks.at
                """, (stock, at, str(price)))
                canonical = self.db.execute("select at,price from marks where stock=?", (stock,)).fetchone()
                if result.rowcount or (canonical["at"] == at and Decimal(canonical["price"]) == price):
                    fresh[stock] = (at, price)
                    evidence[stock] = quote

            self.fill_orders(now, fresh)
            short_actions, long_actions = self.capture(now, fresh, short, weekly, helper)
            self.record_chart(now, fresh, evidence, short_actions, long_actions, helper)
            self.score(now, fresh, outcomes)
            self.decide(now, fresh, short_actions, long_actions, helper)
            if not any(error.startswith("Torn Helper decision code:") for error in errors):
                plans = json.loads(self.get("plans"))
                for stock, decision in helper.items():
                    plans.pop(str(stock), None)
                    if decision.get("plan"):
                        plans[str(stock)] = decision["plan"]
                self.set("plans", json.dumps(plans))
            self.db.execute("insert into polls values (?,?,?,?,?,?)",
                            (now, len(fresh), len(short_actions), len(helper),
                             len(long_actions), json.dumps(errors)))
            self.set("last_poll", now)

    def record_chart(self, now, quotes, evidence, short, weekly, helper):
        rows = []
        for stock, (quote_at, price) in quotes.items():
            detail = evidence[stock]
            drop = detail.get("dip_drop")
            dip = None
            if (detail.get("dip_coverage") and detail.get("dip_below_mean")
                    and isinstance(drop, (int, float)) and drop < 0):
                dip = "recovering" if detail.get("dip_recovering") else "dip"
            rows.append((stock, now, quote_at, str(price), helper.get(stock, {}).get("signal"),
                         short.get(stock, (None, None))[0], weekly.get(stock), dip))
        if rows:
            self.db.executemany("insert into chart_ticks values (?,?,?,?,?,?,?,?)", rows)
            self.db.execute("insert or ignore into chart_days values (?)",
                            (utc(now).date().isoformat(),))

    def fill_orders(self, now, quotes):
        cash = Decimal(self.get("cash"))
        positions = {row["stock"]: row for row in self.rows("select * from positions")}
        deployed = sum((Decimal(row["entry"]) * row["shares"] for row in positions.values()), Decimal(0))
        for order in self.rows("select * from orders order by side desc, rowid"):
            stock, side, decided = order["stock"], order["side"], order["decided"]
            if stock not in quotes and now - decided <= QUOTE_AGE:
                continue
            at, price = quotes.get(stock, (0, Decimal(0)))
            if at <= decided and now - decided <= QUOTE_AGE:
                continue
            self.db.execute("delete from orders where stock=?", (stock,))
            if at <= decided or now - decided > QUOTE_AGE:
                continue
            position = positions.get(stock)
            target = price_of(order["target"])
            if side == "buy":
                if position or target is None or price > Decimal(order["price_limit"]):
                    continue
                shares = int(min(cash, MAX_PER_STOCK, START_CASH - deployed) // price)
                if not shares:
                    continue
                fee, pnl = Decimal(0), None
                cash -= shares * price
                deployed += shares * price
                self.db.execute("insert into positions values (?,?,?,?,?,?)",
                                (stock, shares, str(price), now, str(target), order["source"]))
            else:
                if not position:
                    continue
                shares = position["shares"]
                gross = price * shares
                fee = gross * SELL_FEE
                cash += gross - fee
                cost = Decimal(position["entry"]) * shares
                pnl = gross - fee - cost
                deployed -= cost
                self.db.execute("delete from positions where stock=?", (stock,))
            self.db.execute("""
                insert into fills(stock,side,decided,at,quote_at,price,shares,fee,pnl,cash,source,reason)
                values (?,?,?,?,?,?,?,?,?,?,?,?)
            """, (stock, side, decided, now, at, str(price), shares, str(fee),
                  str(pnl) if pnl is not None else None, str(cash), order["source"], order["reason"]))
        self.set("cash", cash)

    def record(self, source, stock, version, now, target, week, action, origin, predicted):
        self.db.execute("""
            insert or ignore into forecasts
                (source,stock,version,seen,target,week,action,origin,predicted)
            values (?,?,?,?,?,?,?,?,?)
        """, (source, stock, version, now, target, week, action, str(origin),
              str(predicted) if predicted is not None else None))

    def capture(self, now, quotes, short, weekly, helper):
        short_actions, long_actions = {}, {}
        for stock, value in short.items():
            origin, predicted = price_of(value.get("origin_price")), price_of(value.get("predicted_price"))
            origin_at = int(value["origin_minute"]) * 60
            computed = int(value["computed_at"])
            target = origin_at + HORIZON * 60
            if (value.get("status") != "ready" or not origin or not predicted
                    or target <= now or not 0 <= now - origin_at <= 900
                    or not 0 <= now - computed <= 900):
                continue
            action = str(value.get("signal", "wait")).lower()
            if not (value.get("validation") or {}).get("approved") is True:
                action = "wait"
            short_actions[stock] = (action, predicted)
            self.record(SHORT, stock, str(origin_at), now, target, None, action, origin, predicted)
        for stock, value in weekly.items():
            origin, predicted = price_of(value["origin_price"]), price_of(value["predicted_price"])
            target = value["target"]
            if not origin or not predicted or target <= now or not 0 <= now - value["issued_at"] <= 172800:
                continue
            action = value["signal"].lower() if value["validation_status"] == "validated" else "wait"
            long_actions[stock] = action
            version = f'{value["origin_week"]}/{value["target_week"]}'
            self.record(LONG, stock, version, now, target, value["target_week"], action, origin, predicted)
        for stock, value in helper.items():
            action = value["signal"].lower()
            plan = value.get("plan")
            if stock in quotes and action in ("buy", "sell") and plan:
                version = f'{plan["buy"]["timestamp"]}/{plan["sell"]["timestamp"]}/{action}'
                self.record(HELPER, stock, version, now, now + HORIZON * 60,
                            None, action, quotes[stock][1], None)
        return short_actions, long_actions

    def score(self, now, quotes, outcomes):
        due = self.rows("select * from forecasts where status='pending' and target<=?", (now,))
        for row in due:
            stock, target = row["stock"], row["target"]
            if row["week"]:
                price = price_of(outcomes.get((stock, row["week"])))
                at = target
                if price is None:
                    if now > target + 604800:
                        self.finish_forecast(row, now, None, None, None, "missing_quote")
                    continue
            else:
                at, price = quotes.get(stock, (0, None))
                if at < target or at > target + QUOTE_AGE:
                    if now > target + 2 * QUOTE_AGE:
                        self.finish_forecast(row, now, None, None, None, "missing_quote")
                    continue
            origin = Decimal(row["origin"])
            if row["predicted"]:
                delta = Decimal(row["predicted"]) - origin
            else:
                delta = 1 if row["action"] == "buy" else -1
            actual = price - origin
            hit = (delta > 0) == (actual > 0) and (delta < 0) == (actual < 0)
            self.finish_forecast(row, now, price, at, int(hit), "scored")

    def finish_forecast(self, row, now, price, at, hit, status):
        self.db.execute("""
            update forecasts set actual=?,actual_at=?,checked=?,direction_hit=?,status=?
            where source=? and stock=? and version=?
        """, (str(price) if price is not None else None, at, now, hit, status,
              row["source"], row["stock"], row["version"]))

    def decide(self, now, quotes, short, weekly, helper):
        positions = {row["stock"]: row for row in self.rows("select * from positions")}
        orders = {row["stock"]: row for row in self.rows("select * from orders")}
        candidates = []
        for stock, (_, price) in quotes.items():
            if stock in orders:
                continue
            model_action, model_price = short.get(stock, ("wait", None))
            helper_row = helper.get(stock, {})
            helper_action = helper_row.get("signal", "Wait").lower()
            long_action = weekly.get(stock, "wait")
            if stock in positions:
                position = positions[stock]
                entry = Decimal(position["entry"])
                if price <= entry * (1 - STOP_LOSS):
                    reason = "Stop loss"
                elif price >= Decimal(position["target"]):
                    reason = "Profit target"
                elif now >= position["opened"] + MAX_HOLD:
                    reason = "One-hour holding limit"
                elif model_action == "sell" or helper_action == "sell" or long_action == "sell":
                    reason = ", ".join(source for source, action in [
                        (SHORT, model_action), (HELPER, helper_action), (LONG, long_action),
                    ] if action == "sell") + " sell signal"
                else:
                    continue
                self.order(stock, "sell", now, None, None, position["source"], reason)
                continue
            if long_action == "sell" or model_action == "sell" or helper_action == "sell":
                continue
            targets, sources = [], []
            if model_action == "buy":
                targets.append(model_price)
                sources.append(SHORT)
            if helper_action == "buy" and helper_row.get("plan"):
                target = price_of(helper_row["plan"]["sell"]["price"])
                if target:
                    targets.append(target)
                    sources.append(HELPER)
            if not targets:
                continue
            target = min(targets)
            limit = target * (1 - SELL_FEE) / (1 + MIN_NET)
            if price > limit:
                continue
            net = target * (1 - SELL_FEE) / price - 1
            candidates.append((long_action == "buy", net, stock, price, limit, target, sources))
        deployed = sum((Decimal(row["entry"]) * row["shares"] for row in positions.values()), Decimal(0))
        budget = min(Decimal(self.get("cash")), START_CASH - deployed)
        for _, _, stock, price, limit, target, sources in sorted(candidates, reverse=True):
            allocation = min(budget, MAX_PER_STOCK)
            if allocation < price:
                continue
            budget -= allocation
            reason = "Short-term entry"
            if weekly.get(stock) == "buy":
                reason += " confirmed by " + LONG
            self.order(stock, "buy", now, limit, target, " + ".join(sources), reason)

    def order(self, stock, side, now, limit, target, source, reason):
        self.db.execute("insert into orders values (?,?,?,?,?,?,?)", (
            stock, side, now, str(limit) if limit is not None else None,
            str(target) if target is not None else None, source, reason,
        ))

    def pending_weeks(self, now):
        return [(row["stock"], row["week"]) for row in self.rows(
            "select distinct stock, week from forecasts where status='pending' and week is not null and target<=?",
            (now,),
        )]

    def make_due_reports(self, now):
        end = int(self.get("next_report"))
        while end <= now:
            self.db.execute("insert into reports values (?,?)", (end, self.report(end)))
            end += DAY
        self.set("next_report", end)

    def report(self, end):
        start = end - DAY
        trades = self.rows("select * from fills where at>=? and at<? order by id", (start, end))
        predictions = self.rows("""
            select * from forecasts where (seen>=? and seen<?) or (checked>=? and checked<?)
            order by seen,source,stock
        """, (start, end, start, end))
        polls = self.rows("select * from polls where at>=? and at<? order by at", (start, end))
        positions = self.rows("""
            select p.*,m.price as last_price,m.at as quote_time
            from positions p left join marks m using(stock) order by p.stock
        """)
        cash = Decimal(self.get("cash"))
        liquidation = sum((Decimal(p["last_price"] or p["entry"]) * p["shares"] *
                           (1 - SELL_FEE) for p in positions), Decimal(0))
        equity = cash + liquidation
        period_equity = Decimal(self.get("period_equity"))
        self.set("period_equity", equity)
        closed = [Decimal(row["pnl"]) for row in trades if row["pnl"] is not None]
        metrics = {}
        for source in (HELPER, SHORT, LONG):
            scored = [row for row in predictions if row["source"] == source
                      and row["status"] == "scored" and start <= row["checked"] < end]
            actuals = [row for row in scored if row["predicted"] is not None]
            errors = [abs(Decimal(row["predicted"]) - Decimal(row["actual"])) /
                      Decimal(row["origin"]) for row in actuals]
            flat = [abs(Decimal(row["origin"]) - Decimal(row["actual"])) /
                    Decimal(row["origin"]) for row in actuals]
            metrics[source] = {
                "new_forecasts": sum(row["source"] == source and start <= row["seen"] < end
                                     for row in predictions),
                "scored": len(scored),
                "actionable_scored": sum(row["action"] in ("buy", "sell") for row in scored),
                "missing_quotes": sum(row["source"] == source and row["status"] == "missing_quote"
                                      and start <= row["checked"] < end for row in predictions),
                "direction_accuracy": sum(row["direction_hit"] for row in scored) / len(scored)
                if scored else None,
                "mean_absolute_return_error_pct": float(100 * sum(errors) / len(errors)) if errors else None,
                "no_change_baseline_error_pct": float(100 * sum(flat) / len(flat)) if flat else None,
            }
        summary = dict(
            start_utc=iso(start), end_utc=iso(end), starting_capital=str(START_CASH),
            sell_fee_rate=str(SELL_FEE), ending_cash=str(cash), ending_equity=str(equity),
            opening_equity=str(period_equity), period_net_pnl=str(equity - period_equity),
            cumulative_net_pnl=str(equity - START_CASH), realized_pnl=str(sum(closed, Decimal(0))),
            fees=str(sum((Decimal(row["fee"]) for row in trades), Decimal(0))),
            trades=len(trades), closed_trades=len(closed),
            win_rate=sum(pnl > 0 for pnl in closed) / len(closed) if closed else None,
            open_positions=len(positions),
            stale_marks=sum(end - (row["quote_time"] or 0) > QUOTE_AGE for row in positions),
            polls=len(polls), polls_with_errors=sum(row["errors"] != "[]" for row in polls),
            pending_forecasts=self.db.execute(
                "select count(*) from forecasts where status='pending'").fetchone()[0],
            forecasts=metrics,
        )
        buffer = io.BytesIO()
        with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
            archive.writestr("summary.json", json.dumps(summary, indent=2) + "\n")
            for name, table, rows in [
                ("trades", "fills", trades), ("forecasts", "forecasts", predictions),
                ("feed-health", "polls", polls), ("open-positions", "positions", positions),
            ]:
                fields = list(rows[0]) if rows else [
                    column[0] for column in self.db.execute(f"select * from {table} limit 0").description
                ]
                if not rows and table == "positions":
                    fields += ["last_price", "quote_time"]
                content = io.StringIO()
                writer = csv.DictWriter(content, fields)
                writer.writeheader()
                writer.writerows(rows)
                archive.writestr(name + ".csv", content.getvalue())
        return buffer.getvalue()

    def export(self, directory, after=0):
        directory.mkdir(parents=True, exist_ok=True)
        for ending, in self.db.execute("select ending from reports where ending>? order by ending", (after,)):
            filename = directory / f"torn-{utc(ending):%Y%m%dT%H%M%SZ}.zip"
            if filename.exists():
                continue
            archive = self.db.execute("select archive from reports where ending=?", (ending,)).fetchone()[0]
            temporary = filename.with_suffix(f".{os.getpid()}.tmp")
            temporary.write_bytes(archive)
            temporary.replace(filename)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("var"))
    parser.add_argument("--once", action="store_true", help="Poll once and exit.")
    parser.add_argument("--run-seconds", type=int, help="Limit polling time and export only new reports.")
    args = parser.parse_args()
    if args.run_seconds is not None and args.run_seconds < 1:
        parser.error("--run-seconds must be positive.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        feeds = LiveFeeds()
    except (KeyError, ValueError, ImportError) as error:
        parser.exit(2, f"Feed setup failed ({type(error).__name__}). See README.md.\n")
    args.data_dir.mkdir(parents=True, exist_ok=True)
    sim = Simulator(args.data_dir / "simulator.sqlite3", int(time.time()))
    deadline = time.monotonic() + args.run_seconds if args.run_seconds is not None else float("inf")
    report_after = 0
    if args.run_seconds is not None:
        report_after = sim.db.execute("select coalesce(max(ending),0) from reports").fetchone()[0]
    while time.monotonic() < deadline:
        next_poll = min(time.monotonic() + 60, deadline)
        started = int(time.time())
        snapshot = feeds.snapshot(started, json.loads(sim.get("plans")))
        try:
            outcomes = feeds.weekly_outcomes(sim.pending_weeks(started))
        except Exception as error:
            snapshot[-1].append(f"weekly outcomes: {type(error).__name__}")
            outcomes = {}
        now = int(time.time())
        sim.poll(now, snapshot, outcomes)
        sim.export(args.data_dir / "reports", after=report_after)
        logging.info("Read %s quotes, %s short-term forecasts and %s weekly forecasts. %s",
                     len(snapshot[0]), len(snapshot[1]), len(snapshot[2]), " | ".join(snapshot[-1]))
        if args.once:
            break
        time.sleep(max(0, next_poll - time.monotonic()))


if __name__ == "__main__":
    main()
