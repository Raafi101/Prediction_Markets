"""Bounded data-quality audit and executable-price replay for this engine."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from engine.ledger import Ledger
from engine.replay import replay


def audit_legacy(path, max_files=0):
    import pyarrow.parquet as pq
    files = sorted(path.rglob("*.parquet"))
    if max_files:
        files = files[:max_files]
    result = {"files": 0, "rows": 0, "bytes": 0, "fields": [], "complete_depth_rows": 0,
              "source_timestamp_rows": 0, "official_result_rows": 0, "errors": 0}
    columns = set()
    for file in files:
        try:
            reader = pq.ParquetFile(file)
            result["files"] += 1
            result["rows"] += reader.metadata.num_rows
            result["bytes"] += file.stat().st_size
            names = set(reader.schema_arrow.names)
            columns.update(names)
            required = [f"{s}_{f}_size" for s in ("yes", "no") for f in ("bid", "ask")]
            wanted = [n for n in required + ["spot_ts", "source_ts", "result"] if n in names]
            if wanted:
                for batch in reader.iter_batches(batch_size=4096, columns=wanted):
                    for row in batch.to_pylist():
                        result["complete_depth_rows"] += all(row.get(n) is not None for n in required)
                        result["source_timestamp_rows"] += row.get("spot_ts", row.get("source_ts")) is not None
                        result["official_result_rows"] += row.get("result") in {"yes", "no"}
        except Exception:
            result["errors"] += 1
    result["fields"] = sorted(columns)
    result["execution_replay_eligible"] = result["complete_depth_rows"] > 0 and result["source_timestamp_rows"] > 0
    result["note"] = "Legacy model outputs are not training truth. Aggregate liquidity/one-cent depth cannot substitute for contemporaneous best-quote size. Preserve raw data; do not invent missing execution fields."
    return result


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    audit = sub.add_parser("audit-legacy")
    audit.add_argument("path", type=Path)
    audit.add_argument("--max-files", type=int, default=0)
    audit.add_argument("--output", type=Path, default=ROOT / "artifacts/legacy-audit.json")
    back = sub.add_parser("replay")
    back.add_argument("--data-dir", type=Path, default=ROOT / "data")
    back.add_argument("--settings", type=Path)
    back.add_argument("--start", type=float)
    back.add_argument("--end", type=float)
    back.add_argument("--latency", type=float, default=1)
    back.add_argument("--output", type=Path, default=ROOT / "artifacts/replay.json")
    args = parser.parse_args()
    if args.command == "audit-legacy":
        result = audit_legacy(args.path, args.max_files)
    else:
        ledger = Ledger(args.data_dir)
        try:
            settings = json.loads(args.settings.read_text()) if args.settings else None
            result = replay(ledger.iter_snapshots(args.start, args.end), settings, args.latency)
        finally:
            ledger.close()
    result["generated_at"] = datetime.now(timezone.utc).isoformat()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k not in {"trades", "fields", "settings"}}, indent=2))
    print(f"Report: {args.output}")


if __name__ == "__main__":
    main()
