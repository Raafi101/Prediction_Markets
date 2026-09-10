"""Durable trading state and bounded, recoverable market-data storage.

SQLite is authoritative for execution. Snapshot archives are immutable Parquet
partitions; a persisted compaction manifest makes the file/DB handoff restartable.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time


def _json(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":"), sort_keys=True)


class Ledger:
    def __init__(self, data_dir: Path, max_data_gb=5, retention_days=30):
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.archive_dir = self.data_dir / "snapshots"
        self.archive_dir.mkdir(exist_ok=True)
        self.max_bytes = int(float(max_data_gb) * 1024**3)
        self.retention_days = float(retention_days)
        if self.max_bytes <= 0 or self.retention_days <= 0:
            raise ValueError("Storage budget and retention must be positive")
        self._lock = threading.RLock()
        self._depth = 0
        self._storage_check_at = -math.inf
        self._storage_bytes = 0
        self._closed = False
        self.db = sqlite3.connect(self.data_dir / "ledger.sqlite3", timeout=15, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS positions (id TEXT PRIMARY KEY, mode TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY, mode TEXT NOT NULL, ts REAL NOT NULL,
                status TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS orders_mode_ts ON orders(mode,ts);
            CREATE TABLE IF NOT EXISTS trades (
                id TEXT PRIMARY KEY, mode TEXT NOT NULL, ts REAL NOT NULL,
                pnl REAL NOT NULL, quantity REAL NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS trades_mode_ts ON trades(mode,ts);
            CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                ticker TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS snapshots_ts ON snapshots(ts);
            CREATE TABLE IF NOT EXISTS compactions (
                first_id INTEGER PRIMARY KEY, last_id INTEGER NOT NULL,
                path TEXT NOT NULL, min_ts REAL NOT NULL, max_ts REAL NOT NULL, row_count INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS archives (
                first_id INTEGER PRIMARY KEY, last_id INTEGER NOT NULL,
                path TEXT NOT NULL, min_ts REAL NOT NULL, max_ts REAL NOT NULL, row_count INTEGER NOT NULL);
        """)
        self.db.commit()

    @contextmanager
    def transaction(self):
        """Atomically combine public ledger writes, including fill/cash updates."""
        with self._lock:
            outer = self._depth == 0
            savepoint = f"ledger_{self._depth}"
            self.db.execute("BEGIN IMMEDIATE" if outer else f"SAVEPOINT {savepoint}")
            self._depth += 1
            try:
                yield self
            except BaseException:
                self._depth -= 1
                if outer:
                    self.db.rollback()
                else:
                    self.db.execute(f"ROLLBACK TO {savepoint}")
                    self.db.execute(f"RELEASE {savepoint}")
                raise
            else:
                self._depth -= 1
                if outer:
                    self.db.commit()
                else:
                    self.db.execute(f"RELEASE {savepoint}")

    def save_state(self, key, value):
        with self.transaction():
            self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (str(key), _json(value)))

    def load_state(self, key, default=None):
        with self._lock:
            row = self.db.execute("SELECT payload FROM state WHERE key=?", (str(key),)).fetchone()
            return json.loads(row[0]) if row else default

    def save_position(self, position):
        with self.transaction():
            self.db.execute("INSERT OR REPLACE INTO positions VALUES (?,?,?)",
                            (position["id"], position.get("mode", "paper"), _json(position)))

    def positions(self, mode="paper"):
        with self._lock:
            return [json.loads(r[0]) for r in self.db.execute(
                "SELECT payload FROM positions WHERE mode=? ORDER BY id", (mode,))]

    def remove_position(self, id):
        with self.transaction():
            self.db.execute("DELETE FROM positions WHERE id=?", (id,))

    def put_order(self, order):
        identity = order.get("id") or order.get("client_order_id")
        if not identity:
            raise ValueError("An order requires a durable client identity")
        row = dict(order, id=identity)
        with self.transaction():
            self.db.execute("INSERT OR REPLACE INTO orders VALUES (?,?,?,?,?)", (
                identity, row.get("mode", "paper"), row.get("ts", time.time()),
                row.get("status", "unknown"), _json(row)))

    def orders(self, unresolved_only=False):
        with self._lock:
            sql = "SELECT payload FROM orders"
            if unresolved_only:
                sql += " WHERE status NOT IN ('filled','executed','canceled','cancelled','rejected','settled')"
            return [json.loads(r[0]) for r in self.db.execute(sql + " ORDER BY ts DESC")]

    def record_trade(self, trade):
        with self.transaction():
            self.db.execute("INSERT OR IGNORE INTO trades VALUES (?,?,?,?,?,?)", (
                trade["id"], trade.get("mode", "paper"), trade.get("ts", time.time()),
                float(trade["pnl"]), float(trade["quantity"]), _json(trade)))

    def trades(self, limit=100, mode="paper"):
        with self._lock:
            return [json.loads(r[0]) for r in self.db.execute(
                "SELECT payload FROM trades WHERE mode=? ORDER BY ts DESC LIMIT ?",
                (mode, min(max(int(limit), 1), 10000)))]

    def stats(self, mode="paper"):
        with self._lock:
            row = self.db.execute("""SELECT COUNT(*),COALESCE(SUM(pnl),0),
                COALESCE(SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END),0),COALESCE(SUM(quantity),0),
                COALESCE(SUM(CASE WHEN ts>=? THEN pnl ELSE 0 END),0)
                FROM trades WHERE mode=?""", (int(time.time() // 86400) * 86400, mode)).fetchone()
            cash = self.load_state(f"{mode}:cash", 1000.0 if mode == "paper" else None)
            balance = self.load_state("live:balance", None) if mode == "live" else cash
            exposure = sum(float(p.get("cost", 0)) for p in self.positions(mode))
            return {"total_trades": row[0], "realized_pnl": row[1], "win_rate": row[2] / row[0] if row[0] else 0,
                    "closed_contracts": row[3], "daily_pnl": row[4], "exposure": exposure,
                    "cash": cash, "balance": balance, "book_equity": cash + exposure if cash is not None else None}

    def event(self, kind, payload):
        # Secrets never belong in audit records. Scrub known credential fields even
        # when a caller accidentally supplies an HTTP settings object.
        def clean(value):
            if isinstance(value, dict):
                return {str(k): ("[REDACTED]" if any(s in str(k).lower() for s in
                        ("secret", "private_key", "api_key", "authorization", "password", "token")) else clean(v))
                        for k, v in value.items()}
            if isinstance(value, list):
                return [clean(v) for v in value]
            return value
        encoded = _json(clean(payload))
        if len(encoded.encode()) > 65536:
            encoded = _json({"truncated": True, "reason": "Event exceeded audit size limit"})
        with self.transaction():
            self.db.execute("INSERT INTO events(ts,kind,payload) VALUES (?,?,?)", (time.time(), str(kind), encoded))
            self.db.execute("DELETE FROM events WHERE id <= (SELECT MAX(id)-10000 FROM events)")

    def list_events(self, limit=50):
        with self._lock:
            return [{"id": r[0], "ts": r[1], "kind": r[2], "payload": json.loads(r[3])}
                    for r in self.db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?",
                                             (min(max(int(limit), 1), 10000),))]

    def _measure_storage(self):
        # Only this ledger's artifacts count. Never inspect or remove credentials.
        paths = list(self.archive_dir.rglob("*.parquet")) + list(self.archive_dir.rglob("*.tmp"))
        paths += [self.data_dir / n for n in ("ledger.sqlite3", "ledger.sqlite3-wal", "ledger.sqlite3-shm")]
        self._storage_bytes = sum(p.stat().st_size for p in paths if p.is_file())
        self._storage_check_at = time.monotonic()
        return self._storage_bytes

    def append_snapshot(self, row):
        value = dict(row)
        ts = float(value.get("ts", time.time()))
        if not math.isfinite(ts):
            raise ValueError("Snapshot timestamp must be finite")
        value["ts"] = ts
        encoded = _json(value)
        with self.transaction():
            if time.monotonic() - self._storage_check_at > 10:
                self._measure_storage()
            count = self.db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
            if len(encoded.encode()) > 65536 or count >= 50000 or self._storage_bytes >= self.max_bytes * .98:
                self.save_state("snapshots_dropped", self.load_state("snapshots_dropped", 0) + 1)
                self.save_state("snapshot_backpressure_at", time.time())
                return False
            self.db.execute("INSERT INTO snapshots(ts,ticker,payload) VALUES (?,?,?)",
                            (ts, str(value.get("ticker", "")), encoded))
            self._storage_bytes += max(4096, len(encoded.encode()) * 2 + 256)
            return True

    def _compact_one(self, batch_size=5000):
        import pyarrow as pa
        import pyarrow.parquet as pq

        manifest = self.db.execute("SELECT * FROM compactions ORDER BY first_id LIMIT 1").fetchone()
        if manifest is None:
            rows = self.db.execute("SELECT id,ts FROM snapshots ORDER BY id LIMIT ?", (batch_size,)).fetchall()
            if not rows:
                return False
            first, last = rows[0][0], rows[-1][0]
            day = datetime.fromtimestamp(rows[0][1], timezone.utc).strftime("%Y-%m-%d")
            path = f"date={day}/{first:020d}-{last:020d}.parquet"
            with self.transaction():
                self.db.execute("INSERT INTO compactions VALUES (?,?,?,?,?,?)",
                    (first, last, path, min(r[1] for r in rows), max(r[1] for r in rows), len(rows)))
            manifest = self.db.execute("SELECT * FROM compactions WHERE first_id=?", (first,)).fetchone()
        target = self.archive_dir / manifest["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            rows = self.db.execute("SELECT id,ts,ticker,payload FROM snapshots WHERE id BETWEEN ? AND ? ORDER BY id",
                                  (manifest["first_id"], manifest["last_id"])).fetchall()
            if len(rows) != manifest["row_count"]:
                raise RuntimeError("Compaction manifest does not match authoritative snapshots")
            columns = {"snapshot_id": [r[0] for r in rows], "ts": [r[1] for r in rows],
                       "ticker": [r[2] for r in rows], "payload": [r[3] for r in rows]}
            temporary = target.with_suffix(".parquet.tmp")
            pq.write_table(pa.table(columns), temporary, compression="zstd", row_group_size=1000,
                           use_dictionary=["ticker"], write_statistics=True)
            with temporary.open("r+b") as handle:
                os.fsync(handle.fileno())
            os.replace(temporary, target)
            if os.name != "nt":
                descriptor = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        # Validate an existing target after a crash before deleting its SQLite copy.
        if pq.ParquetFile(target).metadata.num_rows != manifest["row_count"]:
            raise RuntimeError("Incomplete snapshot archive; authoritative data retained")
        with self.transaction():
            self.db.execute("INSERT OR REPLACE INTO archives VALUES (?,?,?,?,?,?)", tuple(manifest))
            self.db.execute("DELETE FROM snapshots WHERE id BETWEEN ? AND ?", (manifest["first_id"], manifest["last_id"]))
            self.db.execute("DELETE FROM compactions WHERE first_id=?", (manifest["first_id"],))
        return True

    def maintain(self):
        """Call in a worker thread. Bound one pass to 50k rows; snapshots may shed load."""
        with self._lock:
            # Complete manifests before retention can remove their staged rows.
            while self.db.execute("SELECT COUNT(*) FROM compactions").fetchone()[0]:
                self._compact_one()
            known = {r[0] for r in self.db.execute("SELECT path FROM archives UNION SELECT path FROM compactions")}
            for path in self.archive_dir.glob("date=*/*.parquet"):
                if path.relative_to(self.archive_dir).as_posix() not in known:
                    path.unlink(missing_ok=True)
            for path in self.archive_dir.glob("date=*/*.tmp"):
                path.unlink(missing_ok=True)
            cutoff = time.time() - self.retention_days * 86400
            with self.transaction():
                self.db.execute("DELETE FROM snapshots WHERE ts<?", (cutoff,))
            for _ in range(10):
                if not self._compact_one():
                    break
            for archive in self.db.execute("SELECT * FROM archives ORDER BY max_ts").fetchall():
                if archive["max_ts"] < cutoff:
                    self._remove_archive(archive)
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.db.execute("PRAGMA incremental_vacuum(2000)")
            used = self._measure_storage()
            for archive in self.db.execute("SELECT * FROM archives ORDER BY max_ts").fetchall():
                if used < self.max_bytes * .9:
                    break
                self._remove_archive(archive)
                used = self._measure_storage()
            self.save_state("last_maintenance", time.time())
            return self.health()

    def _remove_archive(self, archive):
        # DB first: an interruption can leave an orphan file, never a dangling read.
        path = self.archive_dir / archive["path"]
        with self.transaction():
            self.db.execute("DELETE FROM archives WHERE first_id=?", (archive["first_id"],))
        path.unlink(missing_ok=True)

    def snapshot_page(self, cursor=0, limit=1000, start_ts=None, end_ts=None):
        import pyarrow.parquet as pq

        limit = min(max(int(limit), 1), 5000)
        cursor = int(cursor)
        result = []
        with self._lock:
            archives = self.db.execute("SELECT * FROM archives WHERE last_id>? ORDER BY first_id", (cursor,)).fetchall()
            for archive in archives:
                if start_ts is not None and archive["max_ts"] < start_ts:
                    continue
                if end_ts is not None and archive["min_ts"] > end_ts:
                    continue
                for batch in pq.ParquetFile(self.archive_dir / archive["path"]).iter_batches(batch_size=limit):
                    for item in batch.to_pylist():
                        if item["snapshot_id"] <= cursor:
                            continue
                        cursor = item["snapshot_id"]
                        if (start_ts is None or item["ts"] >= start_ts) and (end_ts is None or item["ts"] <= end_ts):
                            result.append(json.loads(item["payload"]))
                        if len(result) >= limit:
                            return {"rows": result, "next_cursor": cursor}
            predicates, params = ["id> ?"], [cursor]
            if start_ts is not None:
                predicates.append("ts>=?")
                params.append(start_ts)
            if end_ts is not None:
                predicates.append("ts<=?")
                params.append(end_ts)
            rows = self.db.execute("SELECT id,payload FROM snapshots WHERE " + " AND ".join(predicates)
                                   + " ORDER BY id LIMIT ?", (*params, limit - len(result))).fetchall()
            for row in rows:
                result.append(json.loads(row[1]))
                cursor = row[0]
            return {"rows": result, "next_cursor": cursor if result else None}

    def iter_snapshots(self, start_ts=None, end_ts=None, batch_size=1000):
        """Bounded pages in collection order (snapshot ts is local receive time)."""
        cursor = 0
        while True:
            page = self.snapshot_page(cursor, batch_size, start_ts, end_ts)
            if not page["rows"]:
                return
            yield from page["rows"]
            cursor = page["next_cursor"]

    def health(self):
        with self._lock:
            used = self._measure_storage()
            return {"storage_bytes": used, "max_storage_bytes": self.max_bytes,
                    "staged_snapshots": self.db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0],
                    "archived_snapshots": self.db.execute("SELECT COALESCE(SUM(row_count),0) FROM archives").fetchone()[0],
                    "snapshots_dropped": self.load_state("snapshots_dropped", 0),
                    "storage_pressure": used >= self.max_bytes * .9,
                    "last_maintenance": self.load_state("last_maintenance")}

    def flush(self):
        with self._lock:
            if not self._depth:
                self.db.execute("PRAGMA wal_checkpoint(PASSIVE)")

    def close(self):
        with self._lock:
            if not self._closed:
                self.db.close()
                self._closed = True
