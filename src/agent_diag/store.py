"""SQLite storage. Every query is parameterized."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, agent TEXT, version TEXT, model TEXT, suite TEXT,
  repeats INTEGER, suite_json TEXT, environment TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS results (
  id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES runs(id), case_id TEXT, repeat INTEGER,
  critical INTEGER, errored INTEGER, passed INTEGER, grades TEXT, failures TEXT,
  latency_ms REAL, output TEXT, calls TEXT);
CREATE TABLE IF NOT EXISTS gates (
  id INTEGER PRIMARY KEY, agent TEXT, candidate_run INTEGER, champion_run INTEGER,
  verdict TEXT, detail TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS champions (
  id INTEGER PRIMARY KEY, agent TEXT, version TEXT, run_id INTEGER, reason TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS traces (
  id INTEGER PRIMARY KEY, agent TEXT, version TEXT, chars INTEGER, latency_ms REAL,
  refused INTEGER, error INTEGER, secrets INTEGER, created TEXT);
CREATE TABLE IF NOT EXISTS acks (
  id INTEGER PRIMARY KEY, agent TEXT, through_trace INTEGER, leaks INTEGER, note TEXT, created TEXT);
CREATE INDEX IF NOT EXISTS traces_by_version ON traces(agent, version, id);
CREATE INDEX IF NOT EXISTS leaks_by_agent ON traces(agent, id) WHERE secrets > 0;
CREATE INDEX IF NOT EXISTS results_by_run ON results(run_id);
"""
TABLES = {"runs", "results", "gates", "champions", "traces", "acks"}


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path = "agent-diag.db"):
        if str(path) != ":memory:":
            # Create the file readable by its owner only.
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_: object) -> None:
        self.db.close()

    def add(self, table: str, **values: object) -> int:
        if table not in TABLES:
            raise ValueError(f"unknown table {table!r}")
        columns = ",".join(values)
        marks = ",".join("?" * len(values))
        sql = f"INSERT INTO {table} ({columns}) VALUES ({marks})"  # noqa: S608 - fixed names
        with self.db:
            return self.db.execute(sql, list(values.values())).lastrowid

    def rows(self, sql: str, *args: object) -> list[sqlite3.Row]:
        return self.db.execute(sql, args).fetchall()

    def one(self, sql: str, *args: object) -> sqlite3.Row | None:
        return self.db.execute(sql, args).fetchone()

    def champion(self, agent: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM champions WHERE agent=? ORDER BY id DESC LIMIT 1", agent)

    def last_gate(self, agent: str) -> dict | None:
        row = self.one("SELECT * FROM gates WHERE agent=? ORDER BY id DESC LIMIT 1", agent)
        return {**dict(row), "detail": json.loads(row["detail"])} if row else None
