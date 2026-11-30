"""Read production inputs from PostgreSQL with read-only transactions."""
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timezone
from pathlib import Path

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


class LiveFeeds:
    def __init__(self):
        import psycopg
        from psycopg.rows import dict_row

        self.connect = psycopg.connect
        self.row_factory = dict_row
        self.shards = {int(key): value for key, value in
                       json.loads(os.environ["STOCK_ML_PROJECTS_JSON"]).items()}
        if set(self.shards) != set(range(1, 19)) or not all(self.shards.values()):
            raise ValueError("Configure the 18 stock shard connections.")
        self.long_dsn = os.environ["LONG_TERM_DATABASE_URL"]
        self.helper_path = Path(os.environ["TORN_HELPER_DIR"]).resolve()
        if not (self.helper_path / "src/lib/stock-target-signal.ts").is_file():
            raise ValueError("TORN_HELPER_DIR must point to a Torn Helper checkout.")

    def query(self, dsn, statement, params):
        with self.connect(dsn, row_factory=self.row_factory, connect_timeout=5) as conn:
            conn.read_only = True
            conn.execute("set local statement_timeout = '7s'")
            return conn.execute(statement, params).fetchall()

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
