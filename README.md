# ETH / Hourly Desk

A new Kalshi KXETHD research engine, paper trader, live execution adapter, and private dashboard. The implementation is independent of the previous ETH/BTC applications. It uses Python 3.12, SQLite WAL, Zstd Parquet, and a small static dashboard.

**Starts in paper mode with entries paused.** Collection begins immediately. No real orders were submitted while building or testing this project. Statistical profitability has not been established; the intrahour exit forecast is an explicitly unvalidated price-convergence hypothesis. Software tests do not establish economic edge.

## Start on Windows

To view a **running Linux server** from Windows, configure an SSH key and verify the server's host key on your first SSH connection. Set these values in PowerShell before running the dashboard launcher. Replace the examples with your own values and keep them outside Git.

```powershell
$env:PM_SSH_SERVER = 'operator@server.example.com'
$env:PM_SSH_PROJECT_DIR = '/home/operator/Prediction_Markets'
$env:PM_SSH_IDENTITY_FILE = "$env:USERPROFILE\.ssh\prediction_markets_server_ed25519"
& '.\Open Linux Dashboard.cmd'
```

Set the same Windows user environment variables to use the launcher by double-clicking. It connects over SSH, copies the Linux dashboard token to your clipboard, and opens `http://127.0.0.1:8788`. In **Configure connection**, use that address and paste the token. Keep the launcher window open while viewing. The Linux service runs independently.

For a separate **Windows paper test instance**, use the launcher below. It has its own token, settings, and history.

Open **Start Windows.cmd**. It installs the locked dependencies, copies the dashboard access token to your clipboard, and starts the engine. The terminal stays open while the engine runs. Open `http://127.0.0.1:8787`, choose **Configure connection**, use that address, and paste the token. Press **Start paper trading** to enable simulated entries. The first launch needs about ten minutes of fresh reference observations to warm up.

Windows dependencies are installed in `%LOCALAPPDATA%\Prediction_Markets\windows\.venv`, including when the project is on a network drive. Network launches also keep the token, settings, and paper history in `%LOCALAPPDATA%\Prediction_Markets\windows\data` so SQLite stays on a local drive. A local checkout uses its own `data/`. The launcher prints the active paths.

The [uv installation guide](https://docs.astral.sh/uv/getting-started/installation/) covers the Python manager if it is not already installed. Development commands (from the project folder):

```powershell
.\start.ps1 -SetupOnly
& "$env:LOCALAPPDATA\Prediction_Markets\windows\.venv\Scripts\python.exe" -m pytest -q
.\start.ps1 -NoBrowser
```

Create `keys.txt` in the project folder with your Kalshi key ID and private key in the supported `Public:` / `Private:` format. Keep this file outside source control and web directories.

## Run on Linux

On Linux, choose a project path without spaces or percent signs. Linux creates its own `.venv/` in the project. Transfer `keys.txt` separately over a private connection. Source archives exclude credentials.

For an interactive paper run:

```bash
cd ~/Prediction_Markets
bash start.sh
```

For a service that starts on boot, restarts after a crash, and continues without a terminal:

```bash
cd ~/Prediction_Markets
bash deploy/install-service.sh
```

The installer installs dependencies, runs the test suite, and starts `eth-hourly` in paper mode. It refuses a detected legacy trader. It does not stop or disable unknown existing services or scheduled jobs. Ensure an old ETH trader is stopped before enabling this one. Use exactly one engine instance for a given data directory and account. The lock protects one shared data directory, not multiple computers trading the same account.

```bash
sudo systemctl status eth-hourly
sudo journalctl -u eth-hourly -n 100 --no-pager
sudo systemctl restart eth-hourly
sudo systemctl stop eth-hourly
cat data/dashboard.token
```

The dashboard token is a separate access credential, not a Kalshi key. It authorizes viewing account state and changing engine controls. Keep it private. `Pause entries` leaves collection, exits, and settlement accounting active. Stopping the service stops those activities; existing exchange positions still exist.

## Access from your phone

The engine serves the dashboard from `dashboard/dist/`. A separately hosted copy also works with a reachable HTTPS connection to the engine. Configure any hosting account and site identifier outside source control.

For private access, sign into the same Tailscale network on the Linux server and phone, enable HTTPS certificates for that network, and run:

```bash
sudo tailscale serve --bg http://127.0.0.1:8787
```

Open the [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve) HTTPS address on the connected phone. For a separately hosted dashboard, copy `deploy/env.example` to `.env`, set `PM_ALLOWED_ORIGINS` to the exact dashboard origin, restart the service, and enter the server's HTTPS address in **Configure connection**.

## What is implemented

- Exact next UTC top-of-hour KXETHD selection from `close_time`, including the 5 p.m. listing only when due next. `expiration_time` is never used as the pricing maturity.
- Official CF Benchmarks ETHUSD_RTI WebSocket observations, with an explicitly labeled Coinbase proxy fallback. Source timestamps, receipt timestamps, and benchmark samples are recorded.
- Fast and slow observed-time EWMA variance, a volatility stress scenario, physical GBM arithmetic-average probabilities, basis stress, numerical delta/gamma/theta, and observed momentum. Greeks are diagnostics, not independent entry votes.
- A distinct intrahour convergence hypothesis with scenario haircut, horizon scaling, both fees and both-side slippage. Nothing assumes that a settlement-pricing discrepancy must close intrahour.
- Fee-inclusive **$2 per trade** by default, $6 aggregate exposure, $10 daily realized-loss limit, at most two entries per hour, and a 30-minute cooldown. No minimum number of trades is forced.
- IOC limit orders, owned-position-only exits, durable client IDs, cumulative-fill accounting, restart reconciliation, and explicit blocking after ambiguous submissions or external account changes. Unsupported fractional fills block for review; the currently observed product has fractional trading disabled.
- Profit, stop-loss, maximum-hold, and pre-settlement exit rules. Stops are execution attempts, not guaranteed maximum losses. If liquidity is unavailable, positions remain open and may settle.
- Optional settlement holding requires a valid official-reference model and a conservative expected-value advantage. Official results, never proxy-derived labels, drive settlement bookkeeping.
- Event-level Brier scoring after official results. Bounded multiplicative weight updates begin after 24 scored events, occur between decisions, and leave a versioned audit record. Result fetching runs away from the main quote loop. It adapts calibration weights, not a trained alpha forecast.
- Responsive dashboard, authenticated controls, version conflict detection, explicit parameter review/apply, open positions, fee-inclusive trades, source health, storage status, and research limitations.

## Live trading is a separate operator action

Live execution is implemented but **has not been tested with real order submissions**. First collect forward paper evidence, replay the data, and review the assumptions in [docs/RESEARCH.md](docs/RESEARCH.md). The screening gate requires at least 50 completed paper trades over 20 events and positive mean event P&L minus two standard errors. This simple gate is not an independent holdout study or proof of a durable edge.

To deliberately start a live-capable process:

```bash
PM_ENABLE_LIVE=YES .venv/bin/python -m engine.app --mode live
```

It still starts with entries paused. Press **Start live entries** only after reviewing the displayed limits. The default live gate remains enforced. An operator who explicitly chooses to bypass that evidence gate can add `--accept-unvalidated`; this is not recommended by the research findings. The server-side environment flag and command-line mode cannot be enabled from the dashboard.

For a live system service, add `PM_ENABLE_LIVE=YES` to `.env`, create an explicit systemd override for `ExecStart` using the same command with `--mode live`, and restart. Keep `.env` private. The engine requires sufficient available balance on the exchange shard used by KXETHD.

If an order is marked unknown, the engine repeatedly looks up that **same** client order ID; it never blindly resubmits. If account records remain inconsistent, pause and inspect the ledger against Kalshi. Do not delete the ledger to clear the condition. Do not run an external/manual trader concurrently against these positions.

## Data, replay, and the old history

`data/ledger.sqlite3` is the authoritative local ledger for positions, intents, fills, settings, and model state. Fresh market snapshots stage there, then compact into `data/snapshots/date=.../*.parquet` with Zstd compression. Parquet uses indexed timestamp/ticker columns plus a complete JSON payload to tolerate feature-schema changes. Official benchmark observations are retained at roughly one per second. Selected strike books are recorded every five seconds by default, not every exchange book mutation.

Default snapshot retention is **30 days**, with a **5 GiB** storage budget. Both are editable. The collector drops snapshots under backpressure and stops new entries when storage reports pressure; execution audit records are retained. The disk budget governs snapshot retention and shedding, not an absolute filesystem quota over indefinitely retained audit records. Monitor free disk and back up the ledger. Old snapshots outside the retention window are intentionally removed. A lower retention/budget change authorizes that pruning.

```bash
uv run python scripts/research.py replay --data-dir data --latency 1 --output artifacts/replay.json
uv run python scripts/research.py audit-legacy Prediction_Markets_ETH/run-logs/parquet/market-snapshots
```

Replay only fills on a later observed executable quote with sufficient depth, adverse slippage, and fees. Missing exits remain unresolved and receive a separate worst-case cost exposure. It preserves chronological decisions and reports skipped out-of-order rows. It is a conservative snapshot simulation, not a queue-accurate exchange simulator. It does not silently promote parameters or feed its hypothetical fills into the production ledger.

The initial legacy audit sampled 24 Parquet files / 123,500 rows: none had the complete best-quote depth, explicit source timestamps, or official outcome fields required for this execution replay. Aggregate `liquidity` and the old model's `probability_yes` are not substitutes. The original history is preserved for research and future audited normalization; no unsupported performance result is claimed from it.

Read [docs/RESEARCH.md](docs/RESEARCH.md) for the mathematical specification, paper assessments, validation protocol, and limitations. Read [docs/VALIDATION.md](docs/VALIDATION.md) for the checks completed for this release.

## Files to keep and transfer

| Location | Purpose | Transfer to Linux? |
|---|---|---|
| `engine/`, `dashboard/`, `scripts/`, `deploy/`, `docs/`, root source/config files | Complete application | Yes |
| `keys.txt` | Kalshi credentials | Yes, privately |
| `data/` | Engine-specific persistent history and positions | Preserve on its owning machine; never overwrite an active ledger |
| `.venv/` | Platform-specific installed libraries | No; recreated on Linux |
| `%LOCALAPPDATA%\Prediction_Markets\windows\` | Windows dependencies and network-launch paper history | No; keep on Windows |
| `artifacts/Prediction_Markets-source.zip` or `.tar.gz` | Portable source release | Either archive; excludes keys/data |
| Old `Prediction_Markets_ETH/` and `Prediction_Markets_BTC/` | Optional legacy source/history | Keep separately if needed for research |

The Docker files are an optional packaging alternative. Bind-mounted keys must be readable by container UID 10001; do not loosen them to world-readable. The system service is the primary Linux setup.
