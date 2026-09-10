"""Authenticated dashboard API and lifecycle. Run: python -m engine.app."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import secrets
import time

from fastapi import FastAPI, Depends, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict
import uvicorn

from engine.config import Settings, PARAMETERS
from engine.runtime import Engine

ROOT = Path(__file__).resolve().parents[1]


class Changes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    changes: dict
    expected_version: str


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str


def dashboard_token(data_dir):
    supplied = os.environ.get("PM_DASHBOARD_TOKEN")
    if supplied:
        if len(supplied) < 32:
            raise ValueError("PM_DASHBOARD_TOKEN must have at least 32 characters")
        return supplied
    path = data_dir / "dashboard.token"
    if not path.exists():
        data_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(secrets.token_urlsafe(32))
    return path.read_text().strip()


def create_app(root=ROOT, mode="paper", accept_unvalidated=False, data_dir=None, engine_factory=Engine):
    data_dir = Path(data_dir or root / "data")
    token = dashboard_token(data_dir)
    engine = None

    @asynccontextmanager
    async def lifespan(app):
        nonlocal engine
        lock = FileLock(str(data_dir / "engine.lock"))
        try:
            lock.acquire(timeout=0)
        except Timeout:
            raise RuntimeError("Another engine already owns this data folder") from None
        task = None
        try:
            engine = engine_factory(root, mode=mode, accept_unvalidated=accept_unvalidated, data_dir=data_dir)
            app.state.engine = engine
            task = asyncio.create_task(engine.run())
            yield
        finally:
            if engine:
                engine.stop.set()
            if task:
                try:
                    await asyncio.wait_for(task, 20)
                except TimeoutError:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            lock.release()

    app = FastAPI(title="ETH Hourly Desk", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    origins = [s.strip() for s in os.environ.get("PM_ALLOWED_ORIGINS", "").split(",") if s.strip()]
    if "*" in origins:
        raise ValueError("Set explicit PM_ALLOWED_ORIGINS; wildcard is not accepted")
    if origins:
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=False,
                           allow_methods=["GET", "POST"], allow_headers=["Authorization", "Content-Type"])

    async def authenticated(authorization: str | None = Header(default=None)):
        if authorization is None or not secrets.compare_digest(authorization, "Bearer " + token):
            raise HTTPException(401, "Enter the dashboard access token from your server")

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self' https: http://127.0.0.1:* http://localhost:*; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        return response

    @app.get("/health")
    async def health():
        lag = time.time() - engine.last_good_cycle if engine else None
        return {"service": "eth-hourly", "status": "ok" if lag is not None and lag < 60 else "starting_or_degraded"}

    @app.get("/api/state", dependencies=[Depends(authenticated)])
    async def state():
        return engine.state()

    @app.get("/api/settings", dependencies=[Depends(authenticated)])
    async def settings():
        return {"settings": engine.settings.model_dump(), "version": engine.settings.version,
                "schema": Settings.model_json_schema(), "groups": PARAMETERS}

    @app.post("/api/settings", dependencies=[Depends(authenticated)])
    async def apply(payload: Changes):
        try:
            result = await engine.apply(payload.changes, payload.expected_version)
            return {"settings": result, "version": engine.settings.version}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/control", dependencies=[Depends(authenticated)])
    async def control(payload: Control):
        try:
            await engine.control(payload.action)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"enabled": engine.settings.enabled, "mode": engine.mode}

    @app.get("/api/export", dependencies=[Depends(authenticated)])
    async def export():
        return {"mode": engine.mode, "trades": engine.ledger.trades(limit=10000, mode=engine.mode),
                "stats": engine.ledger.stats(mode=engine.mode), "readiness": engine.readiness()}

    app.mount("/", StaticFiles(directory=root / "dashboard" / "dist", html=True), name="dashboard")
    return app


def main():
    parser = argparse.ArgumentParser(description="Kalshi hourly ETH research and execution desk")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--mode", choices=["paper", "live"], default="paper")
    parser.add_argument("--accept-unvalidated", action="store_true", help="Explicitly bypass the paper research gate; does not start entries")
    parser.add_argument("--data-dir", type=Path)
    args = parser.parse_args()
    if args.mode == "live" and os.environ.get("PM_ENABLE_LIVE") != "YES":
        parser.error("Live mode requires PM_ENABLE_LIVE=YES. Default paper mode never submits orders.")
    uvicorn.run(create_app(mode=args.mode, accept_unvalidated=args.accept_unvalidated, data_dir=args.data_dir),
                host=args.host, port=args.port, access_log=False, workers=1)


if __name__ == "__main__":
    main()
