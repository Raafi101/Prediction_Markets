"""Read-only integration check using real feeds; never enables trading."""
import asyncio
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from engine.runtime import Engine


async def main():
    engine = Engine(ROOT, data_dir=ROOT / "artifacts" / "smoke-data")
    task = asyncio.create_task(engine.run())
    await asyncio.sleep(15)
    state = engine.state()
    print(json.dumps({"mode": state["mode"], "enabled": state["settings"]["enabled"],
        "status": state["status"], "error": state["last_error"], "official_feed": bool(state["spot"] and state["spot"]["official"]),
        "markets": len(state["markets"]), "quoted": sum("yes_bid" in m for m in state["markets"]),
        "account_blocked": state["account"]["blocked"], "latency_ms": round(state["latency_ms"], 1),
        "snapshots": engine.ledger.health(), "events": state["events"][:4]}, indent=2))
    engine.stop.set()
    await task


asyncio.run(main())
