# Release validation — 10 September 2026

This is an operational research release, not a demonstrated profitable strategy.

## Automated checks

All **103 tests** pass on Windows with Python 3.12.13, on Ubuntu/WSL with Python 3.12.14, and on the actual Linux server with Python 3.12.3. Tests use synthetic exchange responses and temporary ledgers; none submit real orders. Two third-party test-client deprecation warnings remain; they do not affect the running service.

Coverage includes RSA-PSS signing and credential replacement, current order direction/fixed-point schemas, exact hourly market selection and 5 p.m. behavior, pagination, unsupported market/rule changes, duplicate or partial acknowledgements, missing fill economics, durable unknown orders across restart, external-account changes, fee and exposure budgets, depth-constrained paper fills, idempotent settlement, atomic snapshot compaction recovery, retention, numerical pricing, fixed-grid volatility, strict settlement ties, future-data rejection, settings version conflicts, protected API endpoints, paused-position exits, event-level adaptation, and delayed execution replay.

JavaScript syntax and Python static checks pass. The local dashboard returns HTTP 200 and its authenticated state/settings endpoints are exercised in integration tests. No interactive browser automation or phone interaction test was performed. The deployment was published privately through Sites; that does not connect it to a server by itself.

## Real feed checks

Windows launcher repair: cold dependency setup and paper startup from the mapped `Z:` project succeed using Windows PowerShell 5.1. The authenticated API reports paper mode with entries paused and `/health` reports `ok`; the interpreter, token, and SQLite ledger are on the local Windows drive. Warm setup through the batch launcher and direct UNC path also passes. The existing incomplete shared `.venv` remains untouched. A local checkout retains its existing data path, and the launcher restores a pre-existing `UV_PROJECT_ENVIRONMENT` after setup.

- Recovered `keys.txt` parsed and authenticated without exposing its contents.
- Read-only portfolio reconciliation succeeded; no positions or resting orders were returned during that check.
- Official ETHUSD_RTI WebSocket observations were received. Coinbase fallback is separately labeled.
- Discovery selected the actual next hourly event and 12 nearby strikes received fresh fixed-point books.
- A 15-second paper/paused smoke run had no engine error and a final cycle of about 781 ms. A later warm run had 168 return observations, valid estimates for all 12 tracked strikes, no error, and about 766 ms for its last cycle. These are observations, not a throughput benchmark or latency guarantee.
- Collection was left paused for entries while the preview ran. No real or paper positions were opened by those checks.

## Economic evidence

The first forward-collection replay processed 1,776 market rows from one event. It found no qualifying entries; 418 rows lacked complete usable fields, generally warmup or absent book sides. Zero trades and zero realized P&L are **not** evidence that the strategy is profitable or that its risk limits have been validated through actual exchange execution.

The initial legacy audit covered 24 Parquet files containing 123,500 rows. It found no complete best-quote size fields, explicit source timestamps, or official result fields. Therefore that sample cannot produce an honest fill-aware backtest without additional data. The old code's probability/edge/decision fields were not used as ground truth.

The release includes an execution replay and a proposed chronological event-group validation protocol. It does not include a trained ML alpha model, an independently held-out profit result, an implemented news/social/on-chain signal, a complete order-event queue simulator, or live-order execution proof. The deliberate convergence heuristic and all sizing/exit assumptions are visible and editable.

## Deployment status and limits

Windows and Linux use the same source with their own dependency environment. SSH access to `operator@server.example.com` was established through a local password prompt that installed a dedicated project key; the password was not sent to chat or stored by the setup script. The incomplete shared Windows environment was preserved under `artifacts/incomplete-venv`, and a working Linux environment was created in `.venv/`.

The actual `eth-hourly` system service is installed, enabled at boot, and running in paper mode with entries paused. `/health` reports `ok`; authenticated state shows the official CF Benchmarks ETHUSD_RTI feed, 12 tracked markets, no engine error, and no positions or orders. Snapshot collection and Parquet archives were verified on the server. A controlled service restart was completed. The service binds only to `127.0.0.1:8787`; Windows dashboard access uses an SSH tunnel on local port 8788. Phone access still requires the private HTTPS connection described in the README.

The Windows Linux-dashboard launcher was exercised from the mapped `Z:` source using Windows PowerShell 5.1. Through its tunnel, the dashboard returned HTTP 200 and authenticated state reported the healthy, paused paper engine with its official feed. The clipboard token matched the server token without either being printed. Closing the test tunnel left the Linux service running.

Systemd packaging, shell syntax, service startup, and a controlled restart are checked; a physical reboot, actual host outages, Docker execution, and end-to-end phone connectivity have not been tested. A live-capable adapter and fail-closed reconciliation are included, but live trading remains an explicit operator action.

Original ETH/BTC folders and historical snapshots are preserved. The new engine does not import their strategy code. Source archives and Git commits exclude keys and runtime data.
