# Release validation

This is an operational research release, not a demonstrated profitable strategy.

## Automated checks

All **103 tests** passed on Windows and Ubuntu with Python 3.12. Tests use synthetic exchange responses and temporary ledgers. Two third-party test-client deprecation warnings remain.

Coverage includes RSA-PSS signing and credential replacement, current order direction/fixed-point schemas, exact hourly market selection and 5 p.m. behavior, pagination, unsupported market/rule changes, duplicate or partial acknowledgements, missing fill economics, durable unknown orders across restart, external-account changes, fee and exposure budgets, depth-constrained paper fills, idempotent settlement, atomic snapshot compaction recovery, retention, numerical pricing, fixed-grid volatility, strict settlement ties, future-data rejection, settings version conflicts, protected API endpoints, paused-position exits, event-level adaptation, and delayed execution replay.

JavaScript syntax and Python static checks passed for the engine release. The local dashboard returns HTTP 200 and its authenticated state/settings endpoints are exercised in integration tests.

## Real feed checks

Cold dependency setup and paper startup from a mapped network drive succeeded in Windows PowerShell 5.1. Warm setup passed through the batch launcher and a UNC path. The launcher kept the interpreter, token, and SQLite ledger on the Windows drive and restored a pre-existing `UV_PROJECT_ENVIRONMENT` after setup.

- Credential parsing, authentication, and read-only portfolio reconciliation succeeded.
- Official ETHUSD_RTI WebSocket observations were received. Coinbase fallback is separately labeled.
- Discovery selected the actual next hourly event and 12 nearby strikes received fresh fixed-point books.
- A 15-second paper/paused smoke run had no engine error and a final cycle of about 781 ms. A later warm run had 168 return observations, valid estimates for all 12 tracked strikes, no error, and about 766 ms for its last cycle. These are observations, not a throughput benchmark or latency guarantee.
- Collection was left paused for entries while the preview ran. No real or paper positions were opened by those checks.

## Economic evidence

The first forward-collection replay processed 1,776 market rows from one event. It found no qualifying entries; 418 rows lacked complete usable fields, generally warmup or absent book sides. Zero trades and zero realized P&L are **not** evidence that the strategy is profitable or that its risk limits have been validated through actual exchange execution.

The initial legacy audit covered 24 Parquet files containing 123,500 rows. It found no complete best-quote size fields, explicit source timestamps, or official result fields. Therefore that sample cannot produce an honest fill-aware backtest without additional data. The old code's probability/edge/decision fields were not used as ground truth.

The release includes an execution replay and a proposed chronological event-group validation protocol. It does not include a trained ML alpha model, an independently held-out profit result, an implemented news/social/on-chain signal, a complete order-event queue simulator, or live-order execution proof. The deliberate convergence heuristic and all sizing/exit assumptions are visible and editable.

## Deployment status and limits

System service validation covered Ubuntu installation, startup, a controlled restart, paused paper state, and snapshot and Parquet writes. The service defaults to `127.0.0.1:8787`. Dashboard access through an SSH tunnel and retrieving the token for clipboard use were verified in Windows PowerShell 5.1.

Systemd packaging, shell syntax, service startup, and a controlled restart are checked; a physical reboot, actual host outages, Docker execution, and end-to-end phone connectivity have not been tested. A live-capable adapter and fail-closed reconciliation are included, but live trading remains an explicit operator action.

Source archives exclude credentials, local deployment metadata, and runtime data.
