"""Read production inputs from PostgreSQL with read-only transactions."""
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timezone
from functools import lru_cache
from pathlib import Path
from time import time as now_seconds

ANALYSIS = 10080  # Seven-day lookback, one-hour forecast.
HORIZON = 60
LONG_ANALYSIS = 365
LONG_HORIZON = 7

QUOTES = """
select s.stock_id, q.price::text as price, q.observed_at,
       (q.price / nullif(p5.price,0) - 1)::float as dip_drop,
       q.price < recent.mean as dip_below_mean,
       q.price > p1.price as dip_recovering,
       recent.points >= 57 as dip_coverage
from stock_engine.stocks s
join lateral (
    select price, observed_at from stock_engine.prices
    where stock_id=s.stock_id and observed_at<=%s
    order by observed_at desc limit 1
) q on true
left join stock_engine.prices p5 on p5.stock_id=s.stock_id
    and p5.observed_at=q.observed_at-interval '5 minutes'
left join stock_engine.prices p1 on p1.stock_id=s.stock_id
    and p1.observed_at=q.observed_at-interval '1 minute'
left join lateral (
    select avg(price) as mean, count(*) as points from stock_engine.prices
    where stock_id=s.stock_id and observed_at>q.observed_at-interval '60 minutes'
      and observed_at<=q.observed_at
) recent on true
where s.stock_id=any(%s)
"""


def utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc)


def stock_shards():
    config = json.loads(os.environ.get("STOCK_ML_PROJECTS_JSON", "{}"))
    if not isinstance(config, dict):
        raise ValueError("Expected a JSON map of stock shard connections.")
    shards = {int(key): value for key, value in config.items()}
    if any(not 1 <= key <= 18 or not isinstance(value, str) or not value.strip()
           for key, value in shards.items()):
        raise ValueError("Invalid stock shard connection.")
    return shards


def query(dsn, statement, params):
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=5) as conn:
        conn.read_only = True
        conn.execute("set local statement_timeout = '7s'")
        return conn.execute(statement, params).fetchall()


class StockHistory:
    """Serve recorded market prices even when the simulator worker is offline."""
    def __init__(self, shards):
        self.shards = shards

    def configured(self, stock):
        return (stock + 1) // 2 in self.shards

    def days(self, stock):
        return self._days(stock, int(now_seconds()) // 300)

    @lru_cache(maxsize=70)
    def _days(self, stock, refresh_bucket):
        today = utc(refresh_bucket * 300).replace(hour=0, minute=0, second=0, microsecond=0)
        result = query(self.shards[(stock + 1) // 2], """
            select (day at time zone 'UTC')::date as day
            from generate_series(%s - interval '179 days', %s, interval '24 hours') as days(day)
            where exists (
                select 1 from stock_engine.prices p
                where p.stock_id=%s and p.observed_at>=day
                  and p.observed_at<day+interval '24 hours' and p.price>0
            )
            order by day desc
        """, (today, today, stock))
        return tuple(row["day"].isoformat() for row in result)

    def prices(self, stock, start, end):
        result = query(self.shards[(stock + 1) // 2], """
            select observed_at, price::text as price
            from stock_engine.prices
            where stock_id=%s and observed_at >= %s and observed_at < %s
              and observed_at <= now() and price>0
            order by observed_at
        """, (stock, utc(start), utc(end)))
        return [{"quote_at": int(row["observed_at"].timestamp()), "price": row["price"]}
                for row in result]


class LiveFeeds:
    query = staticmethod(query)

    def __init__(self):
        self.shards = stock_shards()
        if set(self.shards) != set(range(1, 19)):
            raise ValueError("Configure the 18 stock shard connections.")
        self.long_dsn = os.environ["LONG_TERM_DATABASE_URL"]
        self.helper_path = Path(os.environ["TORN_HELPER_DIR"]).resolve()
        if not (self.helper_path / "src/lib/stock-target-signal.ts").is_file():
            raise ValueError("TORN_HELPER_DIR must point to a Torn Helper checkout.")

    def shard(self, project, now):
        ids = [stock for stock in (project * 2 - 1, project * 2) if stock <= 35]
        dsn = self.shards[project]
        quotes = self.query(dsn, QUOTES, (utc(now), ids))
        forecasts = self.query(dsn, """
            select stock_id, origin_at, computed_at, payload
            from stock_engine.ml_v2_latest
            where stock_id=any(%s) and style='short'
              and analysis_minutes=%s and horizon_minutes=%s
              and computed_at<=%s
        """, (ids, ANALYSIS, HORIZON, utc(now)))
        for quote in quotes:
            quote["at"] = int(quote.pop("observed_at").timestamp())
        short = {}
        for row in forecasts:
            payload = row["payload"]
            payload["origin_minute"] = int(row["origin_at"].timestamp()) // 60
            payload["computed_at"] = int(row["computed_at"].timestamp())
            short[row["stock_id"]] = payload
        return quotes, short

    def weekly(self, now):
        rows = self.query(self.long_dsn, """
            select distinct on (stock_id) stock_id, issued_at, origin_week,
                   target_week, origin_price::text, predicted_price::text,
                   signal, validation->'horizon_validation'->>'status' as validation_status
            from long_term.forecasts
            where analysis_range_days=%s and horizon_days=%s and issued_at<=%s
            order by stock_id, issued_at desc, forecast_id desc
        """, (LONG_ANALYSIS, LONG_HORIZON, utc(now)))
        return {row["stock_id"]: {
            **row,
            "issued_at": int(row["issued_at"].timestamp()),
            "target": int(datetime.combine(row["target_week"], time(), timezone.utc).timestamp()) + 604800,
            "origin_week": row["origin_week"].isoformat(),
            "target_week": row["target_week"].isoformat(),
        } for row in rows}

    def snapshot(self, now, plans):
        quotes, short, weekly, errors = [], {}, {}, []
        with ThreadPoolExecutor(max_workers=8) as pool:
            long_job = pool.submit(self.weekly, now)
            jobs = {project: pool.submit(self.shard, project, now) for project in self.shards}
            for project, job in jobs.items():
                try:
                    marks, predictions = job.result()
                except Exception as error:
                    errors.append(f"stock shard {project}: {type(error).__name__}")
                else:
                    quotes.extend(marks)
                    short.update(predictions)
            try:
                weekly = long_job.result()
            except Exception as error:
                errors.append(f"long-term ML: {type(error).__name__}")
        helper = {}
        try:
            result = subprocess.run(
                ["node", str(Path(__file__).with_name("helper.mjs")), str(self.helper_path)],
                input=json.dumps(dict(quotes=quotes, forecasts=short, plans=plans,
                                      now=now, horizon=HORIZON)),
                text=True, capture_output=True, check=True, timeout=20,
            )
            helper = {int(stock): value for stock, value in json.loads(result.stdout).items()}
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            errors.append(f"Torn Helper decision code: {type(error).__name__}")
        return quotes, short, weekly, helper, errors

    def weekly_outcomes(self, pending):
        if not pending:
            return {}
        rows = self.query(self.long_dsn, """
            select stock_id, week_start, close_price::text
            from long_term.weekly_prices
            where is_complete=true and close_price>0
              and stock_id=any(%s) and week_start=any(%s)
        """, (list({stock for stock, _ in pending}),
              [datetime.fromisoformat(day).date() for day in sorted({day for _, day in pending})]))
        return {(row["stock_id"], row["week_start"].isoformat()): row["close_price"]
                for row in rows}
