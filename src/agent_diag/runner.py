"""Run a suite against an agent, several times per case."""

from __future__ import annotations

import json
import platform
import time

from . import __version__
from .checks import GraderError, redact, run_check
from .providers import ProviderError, Unavailable, ask, model_digest
from .spec import AgentSpec, Case, Reply, Suite
from .store import Store, now

RETRY_WAITS = (1.0, 4.0)
MAX_ERRORS_IN_A_ROW = 3


def ask_with_retries(spec: AgentSpec, case: Case, repeat: int) -> Reply:
    for wait in RETRY_WAITS:
        try:
            return ask(spec, case, repeat)
        except Unavailable:
            time.sleep(wait)
    return ask(spec, case, repeat)


def evaluate(store: Store, spec: AgentSpec, suite: Suite, repeats: int = 5) -> int:
    """Models are not deterministic, so one pass per case tells you very little.

    An outage or a broken check is recorded as an error, never as a failed case.
    It says nothing about the agent.
    """
    if not 1 <= repeats <= 100:
        raise ValueError("repeats must be between 1 and 100")
    environment = {
        "agent_diag": __version__, "python": platform.python_version(),
        "system": platform.system(), "machine": platform.machine(),
        "model_digest": model_digest(spec),
    }
    records, errors_in_a_row = [], 0
    for case in suite.cases:
        for i in range(repeats):
            start = time.perf_counter()
            reply, grades, failures, errored = Reply(output=""), [], [], 0
            try:
                reply = ask_with_retries(spec, case, i)
                elapsed = time.perf_counter() - start
                grades = [run_check(c, reply) for c in case.checks]
                failures = [c.kind for c, ok in zip(case.checks, grades, strict=True) if not ok]
                if reply.too_many_steps:
                    failures.append("max_steps")
                errors_in_a_row = 0
            except (Unavailable, GraderError) as exc:
                elapsed = time.perf_counter() - start
                errored, failures = 1, [f"{type(exc).__name__}: {exc}"]
                errors_in_a_row += 1
                if errors_in_a_row >= MAX_ERRORS_IN_A_ROW:
                    raise ProviderError(f"stopped after repeated errors: {exc}") from exc
            records.append(dict(
                case_id=case.id, repeat=i, critical=int(case.critical), errored=errored,
                passed=int(not failures), grades=json.dumps(grades), failures=json.dumps(failures),
                latency_ms=elapsed * 1000, output=redact(reply.output)[:4000],
                calls=redact(json.dumps([c.model_dump() for c in reply.calls])),
            ))
    run_id = store.add(
        "runs", agent=spec.name, version=spec.fingerprint, model=spec.model,
        suite=suite.fingerprint, repeats=repeats, suite_json=suite.model_dump_json(),
        environment=json.dumps(environment), created=now(),
    )
    for record in records:
        store.add("results", run_id=run_id, **record)
    return run_id


def summarize(store: Store, run_id: int) -> dict[str, dict]:
    """Pass rates by case. Errored attempts are counted but don't affect the rate."""
    rows = store.rows(
        "SELECT case_id, MAX(critical) critical, SUM(errored) errors, COUNT(*) n,"
        " SUM(CASE WHEN errored THEN 0 ELSE passed END) passed,"
        " SUM(1 - errored) graded FROM results WHERE run_id=? GROUP BY case_id ORDER BY MIN(id)",
        run_id,
    )
    return {
        r["case_id"]: {**dict(r), "rate": r["passed"] / r["graded"] if r["graded"] else 0.0}
        for r in rows
    }
