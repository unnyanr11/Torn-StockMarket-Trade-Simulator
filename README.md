# Torn Stock Market Trade Simulator

An automated paper-trading worker for the Torn game. It starts with $10 million in virtual cash, caps total open purchase cost at $10 million, and deducts a 0.1% fee when selling. It reads market data and forecasts from existing sources and writes its own orders, fills, forecasts, and reports to SQLite.

## Signals and execution

| Source | Input | How it is used |
| --- | --- | --- |
| Torn Helper | The checkout's stock-card target function, shared quote and dip evidence, and the saved short-term forecast | Buy on a recovering dip that meets the card's entry target. Sell when the card reaches its exit target. |
| Torn Helper ML | Published 7-day lookback, 1-hour forecast from the stock-data shards | A fresh, approved Buy can enter on its own. A Sell can close a holding and blocks new entries. |
| Long Term Torn Helper ML | Published, validated 7-day forecast using a 365-day lookback | A Buy ranks an eligible short-term entry above unconfirmed entries. A Sell blocks or closes a position. Weekly signals alone never open a short-term trade. |

The two short-term signals share prediction inputs. Their agreement does not count as two independent forecasts. The Torn Helper board can also use browser-computed forecasts and a signed-in player's live quotes. This worker runs its same target function using published forecasts and the shared price feed.

The worker polls every minute. It ranks entries by weekly confirmation and the expected gain after the fee. It requires at least 0.05% estimated net upside and allocates up to $2 million per stock, subject to available cash and the overall limit. Orders fill at the first fresh quote the simulator sees after recording the order. Buy orders also have a price limit. Positions exit on a Sell, a profit target, a 0.35% stop, or a one-hour holding limit, as soon as a fresh quote permits execution. Open positions and cash persist across restarts. Fills assume whole shares, no additional slippage and sufficient market liquidity.

## Run

Use Python 3.12 and Node 24. Provide a trusted local checkout of the private Torn Helper repository. The simulator imports its target function at runtime.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
export TORN_HELPER_DIR=/path/to/Torn-Helper
# Load the database connection strings from your host's secret manager.
python simulator.py --data-dir var
```

Set these environment variables through your host or secret manager:

| Variable | Value |
| --- | --- |
| `STOCK_ML_PROJECTS_JSON` | JSON object with keys 1–18 and PostgreSQL connection strings. Use read-only roles with access to `stock_engine.stocks`, `stock_engine.prices` and `stock_engine.ml_v2_latest`. |
| `LONG_TERM_DATABASE_URL` | PostgreSQL connection string for a read-only role with access to `long_term.forecasts` and `long_term.weekly_prices`. |
| `TORN_HELPER_DIR` | Absolute path to your authorized Torn Helper checkout. |

No Torn API key is needed. Run with `--once` for a single poll. For continuous collection and reports, run one worker on an always-on host with a persistent data directory. Missing or stale feeds stay unavailable on that poll. The report's feed log shows which reads failed.

## Download the daily report

The first archive is due 24 hours after the ledger is created. The worker then writes one ZIP per 24-hour window to `var/reports`. The archive contains a net performance summary, cash and open holdings, fills and fees, forecast outcomes, and feed health. Performance includes sale fees in both realized returns and estimated liquidation value. The report records stale marks and polling gaps. After a restart, missed windows are exported using only the saved ledger and quotes.

Short-term ML is scored against the first observed quote near its 1-hour target. Torn Helper's actionable card signals are scored on direction over one hour. Long-term ML is scored when the target week's completed close arrives. The archive reports matured outcomes independently of trade profitability and shows a no-change baseline for numeric forecasts. All timestamps in the CSVs are Unix seconds in UTC, and all money figures are virtual Torn dollars.

Use the [simulator dashboard](#simulator-dashboard) to download reports by date.

## Tests

```sh
python -m unittest discover -s tests -v
```

## Simulator dashboard

Start the worker as shown above, then run this in a second terminal against the same data directory:

```sh
python dashboard.py --data-dir var
```

Open [http://127.0.0.1:8080](http://127.0.0.1:8080). Select a stock and a UTC trading date to see collected quotes, Buy/Sell signals, recovering dips, and paper fills. Point to or focus a marker for details. The newest fills appear first across all stocks. A buy shows its cost and its open or closed P/L when available. A sell shows realized P/L after the 0.1% sale fee.

The page refreshes while the worker runs. Chart and trade CSVs are available on dates with matching data, and each 24-hour ZIP appears on the UTC date its window ends. Existing fills and reports appear immediately.

To show stored prices, pass the same `STOCK_ML_PROJECTS_JSON` to the dashboard process. The stock picker groups symbols by database. DB1–DB9 are keys `"1"`–`"9"` and cover stock IDs 1–18 under the current two-stocks-per-database layout. The dashboard also supports keys `"10"`–`"18"` when configured. It lists dates with recorded quotes from the last 180 UTC dates, reads prices from `stock_engine.prices`, and overlays saved signals and fills. Chart CSVs include these stored prices. For the chart alone, you can provide only keys 1–9 and use a read-only role with SELECT on `stock_engine.prices`. The trading worker still needs all 18 connections and the other settings described above.

The dashboard listens on localhost and only reads the SQLite ledger. On a remote host, use an SSH port forward to view it on your computer.

## Deploy the dashboard on Vercel

Import this repository with the root directory set to the repository root. Vercel detects the WSGI application in `app.py`. Add `STOCK_ML_PROJECTS_JSON` in the Vercel project’s server-side environment variables and deploy the updated branch to load the Supabase charts. GitHub Actions secrets are separate from these settings.

Vercel serves the price chart and chart CSV. Run automated paper trading on a separate worker with persistent storage. This Vercel entry point has no connection to the worker’s local SQLite file, so use the worker-hosted dashboard for its trade log and 24-hour reports.

## Run paper trading on GitHub Actions

Add these repository secrets under **Settings → Secrets and variables → Actions**:

| Secret | Value |
| --- | --- |
| `STOCK_ML_PROJECTS_JSON` | Read-only Session Pooler connections for all 18 short-term stock shards. |
| `LONG_TERM_DATABASE_URL` | Read-only Session Pooler connection for the weekly model. |
| `TORN_HELPER_READ_TOKEN` | Fine-grained GitHub token with Contents read access to the private `unnyanr11/Torn-Helper` repository. |
| `TORN_SIM_ARTIFACT_PASSPHRASE` | A strong passphrase you retain to decrypt the reports and checkpoint. |

Open **Actions → Paper trading → Run workflow** on `main` and check **Initialize** only if you are creating a new ledger. Each run polls every minute during an 11-minute window. After saving artifacts successfully, it queues its successor immediately. GitHub runner startup can still cause gaps. A failed or cancelled run ends the chain. To stop automatic requeuing, set the Actions repository variable `PAPER_TRADING_PAUSED` to `true`. To resume, clear that variable and manually start the workflow with **Initialize** unchecked if a checkpoint exists. Each successful run saves the encrypted ledger for the next run. The workflow stops if the ledger is missing and initialization was not explicitly enabled.

When a 24-hour report is ready, open the workflow run and download **torn-paper-reports** from **Artifacts**. Extract the artifact, then decrypt the report locally with `gpg --output report.zip --decrypt torn-DATE.zip.gpg`. GitHub Actions and the Vercel dashboard have separate storage.
