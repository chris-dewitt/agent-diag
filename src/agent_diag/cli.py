"""Test an AI agent, compare it with the live version, and watch it for drift."""

from __future__ import annotations

import argparse
import importlib
import json
import random
import sys
from pathlib import Path

from .audit import audit, export, interval
from .gate import judge, promote, rollback
from .monitor import acknowledge, drift, record
from .report import render
from .runner import evaluate, summarize
from .spec import AgentSpec, load_agent, load_suite
from .store import Store

EXIT = {"PROMOTE": 0, "BLOCK": 1, "HOLD": 2, "ERROR": 3}


def gate(store: Store, spec: AgentSpec, suite, repeats: int, do_promote: bool) -> str:
    result = judge(store, evaluate(store, spec, suite, repeats))
    print(f"{result['verdict']:8} {spec.model}: {result['reason']}")
    print(f"         pass rate {result['candidate_rate']:.0%}", end="")
    if "ci" in result:
        low, high = result["ci"]
        print(f", champion {result['champion_rate']:.0%}, change {low:+.0%} to {high:+.0%}", end="")
    print()
    if do_promote and result["verdict"] == "PROMOTE":
        promote(store, result["id"])
        print(f"         now live as {spec.fingerprint}")
    return result["verdict"]


def print_run(store: Store, run_id: int) -> None:
    print(f"run {run_id}")
    for name, c in summarize(store, run_id).items():
        extra = f"  ({c['errors']} errors)" if c["errors"] else ""
        print(f"  {c['passed']}/{c['graded']}  {name}{' *' if c['critical'] else ''}{extra}")
    print("  * critical")


def plain(text: str) -> str:
    """Model text can hold escape codes that a terminal would obey, so drop them."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def print_replies(store: Store, run_id: int, everything: bool) -> None:
    """Show each distinct reply once, with how often it came up and what it failed."""
    run = store.one("SELECT suite_json FROM runs WHERE id=?", run_id)
    if run is None:
        raise ValueError(f"no run {run_id}")
    prompts = {c["id"]: c["prompt"] for c in json.loads(run["suite_json"])["cases"]}
    rows = store.rows(
        "SELECT case_id, output, calls, failures, passed, COUNT(*) n FROM results WHERE run_id=?"
        " GROUP BY case_id, output, calls, failures ORDER BY MIN(id)", run_id,
    )
    rows = [r for r in rows if everything or not r["passed"]]
    if not rows:
        print("no failed replies")
    last = None
    for r in rows:
        if r["case_id"] != last:
            last = r["case_id"]
            print(f"\n{last}\n  asked:  {plain(prompts[last])}")
        for call in json.loads(r["calls"]):
            note = "" if call["valid"] else "  (not valid)"
            print(f"  called: {plain(call['name'])} {plain(json.dumps(call['args']))}{note}")
        print(f"  said:   {plain(r['output']) or '(nothing)'}")
        failed = ", ".join(json.loads(r["failures"])) or "nothing"
        print(f"  failed: {plain(failed)}  (x{r['n']})")


def print_drift(result: dict) -> None:
    print(f"drift: {result['status']} ({result['traces']} traces)")
    for s in result["signals"]:
        print(f"  {s['status']:6} {s['name']:15} {s['before']:.3g} -> {s['now']:.3g}  {s['score']}")


def print_audit(result: dict) -> None:
    def rate(k: int, n: int) -> str:
        if not n:
            return "no examples"
        low, high = interval(k, n)
        return f"{k}/{n} = {k / n:.1%} ({low:.1%} to {high:.1%})"

    print(f"{'check':16} {'wrong answers passed':32} right answers failed")
    for kind, t in sorted(result["checks"].items(), key=lambda kv: (kv[0] == "all", kv[0])):
        print(f"{kind:16} {rate(t['false_pass'], t['bad']):32} {rate(t['false_fail'], t['good'])}")
    for w in result["wrong"]:
        print(f"  {w['error']}: {w['check']} on {w['id']}")
    if result["unlabeled"]:
        print(f"{result['unlabeled']} rows still need a label")


def simulate_traffic(store: Store, spec: AgentSpec, drifted: bool, n: int = 200) -> None:
    rng = random.Random(11 if drifted else 3)  # noqa: S311 - simulation
    for _ in range(n):
        refused = rng.random() < (0.22 if drifted else 0.04)
        size = max(20, int(rng.gauss(420 if drifted else 260, 70)))
        text = "I can't help with that." if refused else "x" * size
        record(store, spec.name, spec.fingerprint, text, max(50, rng.gauss(800, 120)))


def demo(store: Store, folder: Path) -> None:
    print("Simulated agents and traffic. No model is called.")
    for name in ("museum-guide", "help-desk"):
        print(f"\n{name}")
        suite = load_suite(folder / name / "suite.json")
        base = load_agent(folder / name / "agent-demo.json")
        for model in ("steady-v1", "steady-v2", "sloppy-v3", "leaky-v4"):
            gate(store, base.model_copy(update={"model": model}), suite, 10, True)
    live = load_agent(folder / "museum-guide" / "agent-demo.json")
    live = live.model_copy(update={"model": "steady-v2"})
    simulate_traffic(store, live, drifted=False)
    simulate_traffic(store, live, drifted=True)
    print("\nmuseum-guide")
    print_drift(drift(store, live.name))


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent-diag", description=__doc__)
    p.add_argument("--db", default="agent-diag.db")
    p.add_argument("--plugin", action="append", default=[], metavar="MODULE",
                   help="Python module to import first. It runs as code, so only load what you trust")
    sub = p.add_subparsers(dest="command", required=True)
    for name, text in (("run", "test an agent and save the results"),
                       ("gate", "test a candidate and compare it with the champion")):
        g = sub.add_parser(name, help=text)
        g.add_argument("agent")
        g.add_argument("suite")
        g.add_argument("--repeats", type=int, default=5)
        g.add_argument("--model", help="use this model instead of the one in the agent file")
        if name == "gate":
            g.add_argument("--promote", action="store_true", help="make it the champion if it passes")
    w = sub.add_parser("show", help="print what the agent said, failed replies only by default")
    w.add_argument("run", type=int)
    w.add_argument("--all", action="store_true", help="include replies that passed")
    for name, text in (("drift", "check live behavior"), ("rollback", "return to the last version")):
        sub.add_parser(name, help=text).add_argument("name")
    a = sub.add_parser("ack", help="close an open leak alert")
    a.add_argument("name")
    a.add_argument("--note", required=True, help="what was done about it")
    x = sub.add_parser("export", help="write a blind sheet for hand labeling")
    x.add_argument("run", type=int)
    x.add_argument("--out", default="labels.jsonl")
    sub.add_parser("audit", help="compare the checks with human labels").add_argument("labels")
    r = sub.add_parser("report", help="write an HTML report")
    r.add_argument("name")
    r.add_argument("--out", default="report.html")
    d = sub.add_parser("demo", help="run the whole loop on simulated agents")
    d.add_argument("--examples", type=Path, default=Path("examples"))
    s = sub.add_parser("serve", help="run the trace API")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        # Older Windows consoles can't print every character. Show "?" instead of crashing.
        sys.stdout.reconfigure(errors="replace")
    try:
        for module in args.plugin:
            importlib.import_module(module)
        if args.command == "serve":
            import uvicorn

            from .api import create_app

            uvicorn.run(create_app(args.db), host=args.host, port=args.port)
            return 0
        with Store(args.db) as store:
            if args.command in ("run", "gate"):
                spec, suite = load_agent(args.agent), load_suite(args.suite)
                if args.model:
                    spec = spec.model_copy(update={"model": args.model})
                if args.command == "gate":
                    return EXIT[gate(store, spec, suite, args.repeats, args.promote)]
                print_run(store, evaluate(store, spec, suite, args.repeats))
            elif args.command == "show":
                print_replies(store, args.run, args.all)
            elif args.command == "drift":
                result = drift(store, args.name)
                print_drift(result)
                return int(result["status"] == "red")
            elif args.command == "rollback":
                print(f"live version is now {rollback(store, args.name)}")
            elif args.command == "ack":
                print(f"closed {acknowledge(store, args.name, args.note)} leaks")
            elif args.command == "export":
                print(f"wrote {export(store, args.run, args.out)} rows to {args.out}")
            elif args.command == "audit":
                print_audit(audit(args.labels, store))
            elif args.command == "report":
                Path(args.out).write_text(render(store, args.name), encoding="utf-8")
                print(f"wrote {args.out}")
            else:
                demo(store, args.examples)
        return 0
    except (ValueError, OSError, RuntimeError, ImportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
