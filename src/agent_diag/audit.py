"""Measure how often the checks themselves are wrong, against human labels."""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

from .checks import run_check
from .spec import Label, Reply, Suite
from .store import Store


def interval(k: int, n: int) -> tuple[float, float]:
    """95% Wilson interval. It stays honest when k is 0 or n is small."""
    if n == 0:
        return 0.0, 1.0
    z, p = 1.96, k / n
    middle = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z / (1 + z * z / n) * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, middle - half), min(1.0, middle + half)


def export(store: Store, run_id: int, path: str | Path, seed: int = 1) -> int:
    """Write a blind labeling sheet: shuffled, with no automatic grades in it."""
    run = store.one("SELECT * FROM runs WHERE id=?", run_id)
    if run is None:
        raise ValueError(f"no run {run_id}")
    cases = {c.id: c for c in Suite.model_validate_json(run["suite_json"]).cases}
    lines = []
    for row in store.rows("SELECT * FROM results WHERE run_id=? AND errored=0", run_id):
        case = cases[row["case_id"]]
        for i, check in enumerate(case.checks):
            label = Label(
                id=f"result:{row['id']}:{i}", check=check, output=row["output"],
                calls=json.loads(row["calls"]), prompt=case.prompt,
            )
            lines.append(label.model_dump_json(exclude_defaults=False))
    random.Random(seed).shuffle(lines)  # noqa: S311 - ordering, not security
    # "x" mode: never overwrite a file that may hold finished labels.
    with Path(path).open("x", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return len(lines)


def stored_grade(store: Store, label: Label) -> bool:
    """Use the grade given during the run, because stored text is redacted and shortened."""
    _, result_id, index = label.id.split(":")
    row = store.one("SELECT grades FROM results WHERE id=?", int(result_id))
    if row is None:
        raise ValueError(f"label {label.id} is not in this database")
    return json.loads(row["grades"])[int(index)]


def audit(path: str | Path, store: Store | None = None) -> dict:
    tally: dict[str, dict] = {}
    skipped, wrong, seen = 0, [], set()
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            label = Label.model_validate_json(line)
        except ValueError as exc:
            raise ValueError(f"line {number} of {path} is not a valid label: {exc}") from exc
        if label.id in seen:
            raise ValueError(f"label {label.id} appears twice")
        seen.add(label.id)
        if not label.human:
            skipped += 1
            continue
        if label.id.startswith("result:"):
            if store is None:
                raise ValueError("labels from a run need the database that run was saved in")
            auto = stored_grade(store, label)
        else:
            auto = run_check(label.check, Reply(output=label.output, calls=label.calls))
        human = label.human == "pass"
        for key in (label.check.kind, "all"):
            t = tally.setdefault(key, dict(good=0, bad=0, false_fail=0, false_pass=0))
            t["good" if human else "bad"] += 1
            if auto != human:
                t["false_pass" if auto else "false_fail"] += 1
        if auto != human:
            wrong.append({"id": label.id, "check": label.check.kind,
                          "error": "false pass" if auto else "false fail"})
    if not tally:
        raise ValueError("no finished labels found; set \"human\" to pass or fail")
    return {"checks": tally, "unlabeled": skipped, "wrong": wrong}
