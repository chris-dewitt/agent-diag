"""Small HTTP API for reporting live traces. Needs two different keys to start."""

from __future__ import annotations

import hmac
import os
import threading
import time

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .monitor import drift, record
from .store import Store

MAX_BODY = 200_000


class Trace(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    version: str = Field(pattern=r"^[0-9a-f]{16}$")
    output: str = Field(max_length=50_000)
    latency_ms: float = Field(ge=0, le=3_600_000, allow_inf_nan=False)
    error: bool = False


class Bucket:
    """Token bucket: a steady rate, with room for a burst of one minute's worth."""

    def __init__(self, per_minute: int):
        self.size = float(per_minute)
        self.left, self.seen, self.lock = self.size, time.monotonic(), threading.Lock()

    def take(self) -> bool:
        with self.lock:
            t = time.monotonic()
            self.left = min(self.size, self.left + (t - self.seen) * self.size / 60)
            self.seen = t
            if self.left < 1:
                return False
            self.left -= 1
            return True


def read_key(name: str) -> bytes:
    key = os.getenv(name, "")
    if len(key) < 32:
        raise RuntimeError(f"set {name} to a random value of at least 32 characters")
    return key.encode()


def create_app(db_path: str | None = None) -> FastAPI:
    keys = {"write": read_key("AGENT_DIAG_WRITE_KEY"), "read": read_key("AGENT_DIAG_READ_KEY")}
    if hmac.compare_digest(keys["write"], keys["read"]):
        raise RuntimeError("the write key and the read key must be different")
    per_minute = int(os.getenv("AGENT_DIAG_RATE_PER_MINUTE", "600"))
    if per_minute < 1:
        raise RuntimeError("AGENT_DIAG_RATE_PER_MINUTE must be at least 1")
    # Bad keys get their own bucket, so guessing can't lock out real clients.
    buckets = {role: Bucket(per_minute) for role in ("write", "read", "rejected")}
    store = Store(db_path or os.getenv("AGENT_DIAG_DB", "agent-diag.db"))
    lock = threading.Lock()  # one SQLite connection is shared across worker threads
    app = FastAPI(title="Agent diagnostics", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def limit_body(request: Request, call_next):
        if request.method == "POST":
            length = request.headers.get("content-length", "")
            if not (length.isascii() and length.isdecimal()):
                return JSONResponse({"detail": "content-length required"}, 411)
            if int(length[:12]) > MAX_BODY:
                return JSONResponse({"detail": "body too large"}, 413)
        return await call_next(request)

    def needs(role: str):
        def guard(x_api_key: str = Header(default="")) -> None:
            ok = hmac.compare_digest(x_api_key.encode(), keys[role])
            if not buckets[role if ok else "rejected"].take():
                raise HTTPException(429, "too many requests", {"Retry-After": "60"})
            if not ok:
                raise HTTPException(401, "bad or missing API key")

        return Depends(guard)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.post("/v1/traces", status_code=202, dependencies=[needs("write")])
    def add_trace(trace: Trace) -> dict:
        with lock:
            known = store.one(
                "SELECT 1 FROM champions WHERE agent=? AND version=?", trace.agent, trace.version
            )
            if not known:
                raise HTTPException(404, "that agent version was never promoted")
            record(store, **trace.model_dump())
        return {"stored": "signals only"}

    @app.get("/v1/agents/{agent}/drift", dependencies=[needs("read")])
    def get_drift(agent: str) -> dict:
        with lock:
            try:
                return drift(store, agent)
            except ValueError as exc:
                raise HTTPException(404, "no champion for that agent") from exc

    return app
