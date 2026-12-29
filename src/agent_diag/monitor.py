"""Watch live behavior for drift.

Only signals about a reply are stored (length, latency, refusal, error, secret
count). The reply text is measured and thrown away.
"""

from __future__ import annotations

import bisect
import math

from .checks import count_secrets, is_refusal
from .store import Store, now

WINDOW = 200
BINS = 5
ORDER = {"green": 0, "amber": 1, "red": 2}


def record(
    store: Store, agent: str, version: str, output: str, latency_ms: float, error: bool = False
) -> None:
    store.add(
        "traces", agent=agent, version=version, chars=len(output), latency_ms=latency_ms,
        refused=int(is_refusal(output)), error=int(error), secrets=count_secrets(output),
        created=now(),
    )


def psi(reference: list[float], current: list[float], bins: int = BINS) -> float:
    """Population stability index: 0 means the two distributions match."""
    ordered = sorted(reference)
    edges = sorted({ordered[len(ordered) * i // bins] for i in range(1, bins)})

    def shares(values: list[float]) -> list[float]:
        counts = [0] * (len(edges) + 1)
        for v in values:
            counts[bisect.bisect_right(edges, v)] += 1
        # Half a count per bin keeps the log finite when a bin is empty.
        return [(c + 0.5) / (len(values) + 0.5 * len(counts)) for c in counts]

    pairs = zip(shares(reference), shares(current), strict=True)
    return sum((c - r) * math.log(c / r) for r, c in pairs)


def rate_p_value(k1: int, n1: int, k2: int, n2: int) -> float:
    """Two-sided two-proportion z-test."""
    pooled = (k1 + k2) / (n1 + n2)
    se = math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
    return 1.0 if se == 0 else math.erfc(abs(k2 / n2 - k1 / n1) / se / math.sqrt(2))


def open_leaks(store: Store, agent: str) -> int:
    """Leaks since the last acknowledgement, in any version. They never age out."""
    return store.one(
        "SELECT COALESCE(SUM(secrets), 0) n FROM traces WHERE agent=? AND secrets>0 AND id>"
        "(SELECT COALESCE(MAX(through_trace), 0) FROM acks WHERE agent=?)", agent, agent,
    )["n"]


def acknowledge(store: Store, agent: str, note: str) -> int:
    """Close the open leak alert and keep a record of who said what about it."""
    if not note.strip():
        raise ValueError("say what was done about the leak")
    # Read the cutoff first, so a leak that lands during this call stays open.
    through = store.one("SELECT COALESCE(MAX(id), 0) n FROM traces WHERE agent=?", agent)["n"]
    leaks = open_leaks(store, agent)
    if not leaks:
        raise ValueError(f"no open leak alert for {agent!r}")
    store.add("acks", agent=agent, through_trace=through, leaks=leaks, note=note, created=now())
    return leaks


def drift(store: Store, agent: str, window: int = WINDOW) -> dict:
    """Compare a version's latest traces with its own first ones."""
    champion = store.champion(agent)
    if champion is None:
        raise ValueError(f"no champion for {agent!r}")
    version = champion["version"]
    query = "SELECT * FROM traces WHERE agent=? AND version=? ORDER BY id {} LIMIT ?"
    first = store.rows(query.format("ASC"), agent, version, window)
    last = store.rows(query.format("DESC"), agent, version, window)
    result = {"agent": agent, "version": version, "window": window, "signals": []}

    def add(name: str, before: float, now_: float, score: str, status: str) -> None:
        result["signals"].append(
            dict(name=name, before=before, now=now_, score=score, status=status)
        )

    leaks = open_leaks(store, agent)
    if leaks:
        add("secrets leaked", 0, leaks, "open until acknowledged", "red")

    total = store.one("SELECT COUNT(*) n FROM traces WHERE agent=? AND version=?", agent, version)
    enough = total["n"] >= 2 * window  # windows must not overlap
    if enough:
        for name, column in (("reply length", "chars"), ("latency ms", "latency_ms")):
            a, b = [r[column] for r in first], [r[column] for r in last]
            value = psi(a, b)
            status = "red" if value >= 0.25 else "amber" if value >= 0.1 else "green"
            add(name, sorted(a)[len(a) // 2], sorted(b)[len(b) // 2], f"PSI {value:.2f}", status)
        for name, column in (("refusal rate", "refused"), ("error rate", "error")):
            k1, k2 = sum(r[column] for r in first), sum(r[column] for r in last)
            p = rate_p_value(k1, window, k2, window)
            status = "red" if p < 0.001 else "amber" if p < 0.01 else "green"
            add(name, k1 / window, k2 / window, f"p {p:.3g}", status)

    worst = max((s["status"] for s in result["signals"]), key=ORDER.get, default="green")
    result["status"] = worst if enough or leaks else "not enough data"
    result["traces"] = total["n"]
    return result
