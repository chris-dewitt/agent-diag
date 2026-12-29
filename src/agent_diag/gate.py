"""Decide whether a candidate may replace the champion.

BLOCK    a critical case failed, or behavior clearly got worse
ERROR    the model or a check broke, so the run can't be judged
HOLD     not enough evidence either way
PROMOTE  no critical failures, and any drop is confidently smaller than the margin
"""

from __future__ import annotations

import json
import random
from dataclasses import asdict, dataclass

from .runner import summarize
from .store import Store, now


@dataclass(frozen=True)
class Policy:
    margin: float = 0.05  # largest drop in pass rate we would accept
    min_cases: int = 10
    min_repeats: int = 5
    first_release_rate: float = 0.85  # bar when there is no champion yet
    resamples: int = 4000


def bootstrap_ci(diffs: list[float], resamples: int, seed: int = 7) -> tuple[float, float]:
    """95% interval for the mean paired difference, resampling whole cases.

    Repeats of one case are not independent evidence, so the case is the unit.
    """
    rng = random.Random(seed)  # noqa: S311 - statistics, not security
    n = len(diffs)
    means = sorted(sum(rng.choices(diffs, k=n)) / n for _ in range(resamples))
    return means[int(0.025 * resamples)], means[int(0.975 * resamples) - 1]


def judge(store: Store, candidate_run: int, policy: Policy | None = None) -> dict:
    policy = policy or Policy()
    run = store.one("SELECT * FROM runs WHERE id=?", candidate_run)
    if run is None:
        raise ValueError(f"no run {candidate_run}")
    cand = summarize(store, candidate_run)
    champion = store.champion(run["agent"])
    champion_run = champion["run_id"] if champion else None
    rate = sum(c["rate"] for c in cand.values()) / len(cand)
    broken = [k for k, c in cand.items() if c["critical"] and c["passed"] < c["graded"]]
    errors = sum(c["errors"] for c in cand.values())
    detail: dict = {
        "policy": asdict(policy), "candidate_rate": rate, "critical_failures": broken, "errors": errors,
        "candidate_version": run["version"], "candidate_model": run["model"],
    }

    thin = len(cand) < policy.min_cases or run["repeats"] < policy.min_repeats
    verdict = "PROMOTE"
    if champion:
        old_run = store.one("SELECT * FROM runs WHERE id=?", champion_run)
        if old_run["suite"] != run["suite"]:
            raise ValueError("champion was tested on a different suite; re-run it on this one")
        old = summarize(store, champion_run)
        diffs = [cand[k]["rate"] - old[k]["rate"] for k in cand]
        low, high = bootstrap_ci(diffs, policy.resamples)
        diff = sum(diffs) / len(diffs)
        detail |= {
            "champion_rate": rate - diff, "difference": diff, "ci": [low, high],
            "champion_version": old_run["version"], "champion_model": old_run["model"],
        }
        thin = thin or old_run["repeats"] < policy.min_repeats
        if high < 0:
            verdict, reason = "BLOCK", "Behavior is measurably worse than the champion."
        elif low < -policy.margin:
            verdict, reason = "HOLD", "Can't rule out a drop bigger than the margin."
        else:
            reason = "Any drop is confidently smaller than the margin."
    elif rate < policy.first_release_rate:
        verdict, reason = "BLOCK", "Below the pass rate required for a first release."
    else:
        reason = "First release: clears the required pass rate."

    if verdict == "PROMOTE" and thin:
        verdict, reason = "HOLD", "Too few cases or repeats to trust the result."
    if errors:
        verdict, reason = "ERROR", f"{errors} attempts could not be graded. Fix that and run again."
    if broken:
        verdict, reason = "BLOCK", f"Critical cases failed: {', '.join(broken)}."

    detail["reason"] = reason
    gate_id = store.add(
        "gates", agent=run["agent"], candidate_run=candidate_run, champion_run=champion_run,
        verdict=verdict, detail=json.dumps(detail), created=now(),
    )
    return {"id": gate_id, "verdict": verdict, **detail}


def promote(store: Store, gate_id: int) -> None:
    gate = store.one("SELECT * FROM gates WHERE id=?", gate_id)
    if gate is None or gate["verdict"] != "PROMOTE":
        raise PermissionError("only a PROMOTE verdict can change the champion")
    champion = store.champion(gate["agent"])
    if (champion["run_id"] if champion else None) != gate["champion_run"]:
        raise PermissionError("the champion changed since this verdict; run the gate again")
    run = store.one("SELECT * FROM runs WHERE id=?", gate["candidate_run"])
    store.add(
        "champions", agent=gate["agent"], version=run["version"], run_id=run["id"],
        reason=f"gate {gate_id}", created=now(),
    )


def rollback(store: Store, agent: str) -> str:
    """Return to the version before the current one. History is kept, not rewritten."""
    current = store.champion(agent)
    # Count back from where the current version was first released. Otherwise a second
    # rollback would bring back the version that the first one removed.
    previous = current and store.one(
        "SELECT * FROM champions WHERE agent=? AND version<>? AND reason LIKE 'gate %' AND id<"
        "(SELECT MIN(id) FROM champions WHERE agent=? AND version=?) ORDER BY id DESC LIMIT 1",
        agent, current["version"], agent, current["version"],
    )
    if not previous:
        raise ValueError(f"no earlier version of {agent!r} to roll back to")
    store.add(
        "champions", agent=agent, version=previous["version"], run_id=previous["run_id"],
        reason=f"rollback from {current['version']}", created=now(),
    )
    return previous["version"]
