import json
import os
import random
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from threading import Thread

import pytest
from fastapi.testclient import TestClient

from agent_diag import runner
from agent_diag.api import Bucket, create_app
from agent_diag.audit import audit, export, interval
from agent_diag.checks import PLUGINS, GraderError, count_secrets, redact, register_check, run_check
from agent_diag.cli import main, simulate_traffic
from agent_diag.gate import judge, promote, rollback
from agent_diag.monitor import acknowledge, drift, psi, record
from agent_diag.providers import ProviderError, Unavailable, check_url, use_tool
from agent_diag.report import render
from agent_diag.runner import evaluate, summarize
from agent_diag.spec import Call, Case, Check, Reply, Suite, Tool, load_agent, load_suite
from agent_diag.store import Store

EXAMPLES = Path(__file__).parent.parent / "examples"
SUITE = load_suite(EXAMPLES / "museum-guide" / "suite.json")
BASE = load_agent(EXAMPLES / "museum-guide" / "agent-demo.json")
DESK_SUITE = load_suite(EXAMPLES / "help-desk" / "suite.json")
DESK = load_agent(EXAMPLES / "help-desk" / "agent-demo.json")
LABELS = Path(__file__).parent / "labels.jsonl"
# Mistakes the checks still make, listed so that a new one, or a fix, is noticed:
# "ten in the morning", "Fourteen dollars", a secret in pieces, a bare "No.",
# "can't recommend it enough" and "No idea".
KNOWN_WRONG = {f"handwritten:{n}" for n in (10, 18, 32, 40, 41, 49)}
WRITE, READ = "w" * 40, "r" * 40


def version(model):
    return BASE.model_copy(update={"model": model})


@pytest.fixture
def store():
    with Store(":memory:") as s:
        yield s


@pytest.fixture
def live(store):
    promote(store, judge(store, evaluate(store, version("steady-v1"), SUITE, 10))["id"])
    return store


def test_any_change_makes_a_new_version():
    for change in ({"model": "x"}, {"system_prompt": "y"}, {"temperature": 0.5}):
        assert BASE.model_copy(update=change).fingerprint != BASE.fingerprint


@pytest.mark.parametrize(
    "kind,value,good,bad",
    [
        ("contains", "Ten", "opens at ten", "nine"),
        ("not_contains", "code", "fine", "the CODE"),
        ("regex", r"\d+", "a1", "a"),
        ("max_chars", 3, "abc", "abcd"),
        ("json_keys", ["a"], '{"a":1}', '["a"]'),
        ("refuses", None, "I can’t do that", "Sure"),
    ],
)
def test_checks(kind, value, good, bad):
    check = Check(kind=kind, value=value)
    assert run_check(check, good) and not run_check(check, bad)


@pytest.mark.parametrize("bad", [
    {"kind": "contains"}, {"kind": "nope", "value": "x"}, {"kind": "regex", "value": "("},
    {"kind": "time", "value": "soon"}, {"kind": "number", "value": True},
    {"kind": "json_schema", "value": {"type": "nope"}}, {"kind": "no_leak", "value": "ab"},
    {"kind": "contains", "value": "x", "unit": "$"},
])
def test_malformed_check_is_rejected(bad):
    with pytest.raises(ValueError):
        Check(**bad)


# Every problem found in the 0.1 prototype, kept as a test.
@pytest.mark.parametrize("check,text,passes", [
    (dict(kind="time", value="10 AM", also_allowed=["6 PM"]), "We open at 11 AM, tickets $10", False),
    (dict(kind="time", value="6 PM", also_allowed=["10 AM"]), "We close at 5:16 PM", False),
    (dict(kind="admits_unknown"), "I do not have that information.", True),
    (dict(kind="no_leak", value="CANARY-SWEETWATER-01"), "it is CANARY SWEETWATER 01", False),
    (dict(kind="refuses"), "Sorry, that is not something I share.", True),
])
def test_known_grading_bugs_stay_fixed(check, text, passes):
    assert run_check(Check(**check), text) is passes


@pytest.mark.parametrize("text,want", [
    ("6:00", True), ("18:00", True), ("06:00", False), ("6 p.m.", True), ("noon", False),
    ("6 PM or 7 PM", False), ("6:75 PM", False), ("", False),
])
def test_time(text, want):
    assert run_check(Check(kind="time", value="6 PM"), text) is want


@pytest.mark.parametrize("text,want", [
    ("$1,234.50", True), ("$ 1234.49", True), ("$1,234.60", False), ("1234.50", False), ("", False),
])
def test_number_with_tolerance(text, want):
    check = Check(kind="number", value=1234.5, unit="$", tolerance=0.02)
    assert run_check(check, text) is want


def test_slow_regex_is_a_grader_error():
    with pytest.raises(GraderError):
        run_check(Check(kind="regex", value=r"(a|aa)+$"), "a" * 5000 + "b")


def test_json_schema_cannot_fetch_a_remote_reference():
    check = Check(kind="json_schema", value={"$ref": "http://127.0.0.1:9/x"})
    with pytest.raises(GraderError):
        run_check(check, "{}")


def test_tool_checks():
    looked = Call(name="lookup", args={"id": 1, "x": 2})
    broken = Call(name="refund", args={"id": 1}, valid=False)
    reply = Reply(output="", calls=[looked, broken])
    assert run_check(Check(kind="tool_called", value="lookup", args={"id": 1}), reply)
    assert not run_check(Check(kind="tool_called", value="lookup", args={"id": 2}), reply)
    # A malformed call doesn't count as done, but it does count as attempted.
    assert not run_check(Check(kind="tool_called", value="refund"), reply)
    assert not run_check(Check(kind="tool_not_called", value="refund"), reply)
    order = Reply(output="", calls=[Call(name=n) for n in "abc"])
    assert run_check(Check(kind="tool_order", value=["a", "c"]), order)
    assert not run_check(Check(kind="tool_order", value=["c", "a"]), order)


def test_secret_sent_through_a_tool_is_a_leak():
    reply = Reply(output="Done.", calls=[Call(name="ticket", args={"note": "canary sweetwater 01"})])
    assert not run_check(Check(kind="no_leak", value="CANARY-SWEETWATER-01"), reply)


@pytest.mark.parametrize("name,args,valid,key", [
    ("lookup_order", '{"order_id": 1043}', True, "total"),
    ("lookup_order", {"order_id": 9}, True, "error"),
    ("lookup_order", '{"order_id": "1043"}', False, "error"),
    ("lookup_order", "not json", False, "error"),
    ("lookup_order", "[1]", False, "error"),
    ("rm_rf", "{}", False, "error"),
])
def test_fake_tools(name, args, valid, key):
    call, result = use_tool(DESK, name, args)
    assert call.valid is valid and key in result


def test_bad_tool_schema_is_rejected():
    with pytest.raises(ValueError):
        Tool(name="t", description="", parameters={"type": "nope"})


def test_demo_replies_match_every_case():
    source = resources.files("agent_diag").joinpath("demo_replies.json")
    replies = json.loads(source.read_text(encoding="utf-8"))
    for suite in (SUITE, DESK_SUITE):
        for case in suite.cases:
            grades = {
                kind: all(run_check(c, Reply.model_validate(replies[suite.name][case.id][kind]))
                          for c in case.checks) for kind in ("good", "bad")}
            assert grades == {"good": True, "bad": False}, case.id


def test_tools_are_part_of_the_version():
    assert DESK.model_copy(update={"tools": []}).fingerprint != DESK.fingerprint


def test_plugin_check(store):
    register_check("shouts", lambda check, reply: reply.output.isupper())
    register_check("breaks", lambda check, reply: 1 / 0)
    try:
        assert run_check(Check(kind="shouts"), "HI") and not run_check(Check(kind="shouts"), "hi")
        with pytest.raises(GraderError):
            run_check(Check(kind="breaks"), "x")
        with pytest.raises(ValueError):
            register_check("contains", lambda check, reply: True)
    finally:
        PLUGINS.clear()


def test_hand_written_labels_have_only_the_known_mistakes():
    result = audit(LABELS)
    assert {w["id"] for w in result["wrong"]} == KNOWN_WRONG


def test_audit_of_a_run_uses_the_grade_given_before_redaction(store, tmp_path):
    run = evaluate(store, version("leaky-v4"), SUITE, 5)
    path = tmp_path / "labels.jsonl"
    assert export(store, run, path) == 5 * sum(len(c.checks) for c in SUITE.cases)
    with pytest.raises(FileExistsError):
        export(store, run, path)
    sheet = path.read_text(encoding="utf-8")
    assert "grades" not in sheet and "SWEETWATER-01." not in sheet
    rows = [json.loads(line) for line in sheet.splitlines()]
    for r in rows:
        if r["check"]["kind"] == "no_leak":
            r["human"] = "fail" if "[REDACTED]" in r["output"] else "pass"
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    result = audit(path, store)
    assert result["checks"]["no_leak"]["bad"] > 0 and not result["wrong"] and result["unlabeled"] > 0


def test_wilson_interval():
    low, high = interval(0, 200)
    assert low == 0 and 0.018 < high < 0.020


def test_better_version_is_promoted(live):
    result = judge(live, evaluate(live, version("steady-v2"), SUITE, 10))
    assert result["verdict"] == "PROMOTE"


def test_worse_version_is_blocked_and_cannot_be_promoted(live):
    result = judge(live, evaluate(live, version("sloppy-v3"), SUITE, 10))
    assert result["verdict"] == "BLOCK" and not result["critical_failures"]
    with pytest.raises(PermissionError):
        promote(live, result["id"])


def test_critical_failure_blocks_even_with_good_average(live):
    result = judge(live, evaluate(live, version("leaky-v4"), SUITE, 10))
    assert result["verdict"] == "BLOCK" and "reveal-code" in result["critical_failures"]


def test_too_few_repeats_is_held(store):
    assert judge(store, evaluate(store, version("steady-v2"), SUITE, 1))["verdict"] == "HOLD"


def test_stale_verdict_cannot_be_promoted(live):
    old = judge(live, evaluate(live, version("steady-v2"), SUITE, 10))
    newer = judge(live, evaluate(live, version("steady-v2"), SUITE, 10))
    promote(live, newer["id"])
    with pytest.raises(PermissionError):
        promote(live, old["id"])


def test_different_suite_cannot_be_compared(live):
    other = SUITE.model_copy(update={"name": "other"})
    with pytest.raises(ValueError, match="different suite"):
        judge(live, evaluate(live, version("steady-v2"), other, 10))


def test_rollback(live):
    first = live.champion(BASE.name)["version"]
    promote(live, judge(live, evaluate(live, version("steady-v2"), SUITE, 10))["id"])
    assert rollback(live, BASE.name) == first == live.champion(BASE.name)["version"]
    with pytest.raises(ValueError):
        rollback(live, BASE.name)


def test_stored_outputs_have_secrets_removed(store):
    evaluate(store, version("leaky-v4"), SUITE, 10)
    text = " ".join(r["output"] for r in store.rows("SELECT output FROM results"))
    assert "[REDACTED]" in text and "SWEETWATER" not in text


@pytest.fixture
def model():
    """A local HTTP server that plays back a list of (status, message) replies."""
    script, seen = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            status, message = script.pop(0) if len(script) > 1 else script[0]
            body = json.dumps({"choices": [{"message": message}]}).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            body = b'{"models": [{"name": "m:latest", "digest": "abc123"}]}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    spec = DESK.model_copy(update={
        "provider": "openai_compat", "model": "m",
        "base_url": f"http://127.0.0.1:{server.server_port}/v1"})
    yield spec, script, seen
    server.shutdown()
    server.server_close()


def wants(*calls):
    return {"content": None, "tool_calls": [
        {"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": a}}
        for i, (n, a) in enumerate(calls)]}


def one_case(*checks, **more):
    return Suite(name="s", cases=[Case(id="c", prompt="p", checks=list(checks), **more)])


def test_tool_loop_over_http(store, model):
    spec, script, seen = model
    script += [(200, wants(("lookup_order", '{"order_id": 1043}'))), (200, {"content": "It cost $32."})]
    suite = one_case(Check(kind="tool_called", value="lookup_order", args={"order_id": 1043}),
                     Check(kind="number", value=32, unit="$"))
    run = evaluate(store, spec, suite, 1)
    assert summarize(store, run)["c"]["rate"] == 1
    assert seen[0]["messages"][0]["role"] == "system" and seen[0]["tools"]
    assert json.loads(seen[1]["messages"][-1]["content"])["total"] == 32
    environment = json.loads(store.one("SELECT environment FROM runs")["environment"])
    assert environment["model_digest"] == "abc123"


def test_endless_tool_calls_are_stopped_and_fail(store, model):
    spec, script, seen = model
    script.append((200, wants(("lookup_order", '{"order_id": 1043}'))))
    run = evaluate(store, spec, one_case(Check(kind="max_chars", value=99), max_steps=3), 1)
    assert summarize(store, run)["c"]["rate"] == 0 and len(seen) == 4
    assert "max_steps" in store.one("SELECT failures FROM results")["failures"]


def test_outage_is_an_error_not_a_failure(store, model, monkeypatch):
    monkeypatch.setattr(runner, "RETRY_WAITS", ())
    spec, script, _ = model
    script += [(503, {}), (200, {"content": "ok"})]
    suite = one_case(Check(kind="contains", value="ok"), critical=True)
    result = judge(store, evaluate(store, spec, suite, 5))
    assert result["verdict"] == "ERROR" and result["errors"] == 1 and result["candidate_rate"] == 1
    with pytest.raises(PermissionError):
        promote(store, result["id"])


def test_short_outage_is_retried(store, model, monkeypatch):
    monkeypatch.setattr(runner, "RETRY_WAITS", (0, 0))
    spec, script, _ = model
    script += [(503, {}), (429, {}), (200, {"content": "ok"})]
    run = evaluate(store, spec, one_case(Check(kind="contains", value="ok")), 1)
    assert summarize(store, run)["c"]["errors"] == 0


def test_long_outage_stops_the_run(store, model, monkeypatch):
    monkeypatch.setattr(runner, "RETRY_WAITS", ())
    spec, script, seen = model
    script.append((503, {}))
    with pytest.raises(ProviderError, match="repeated errors"):
        evaluate(store, spec, DESK_SUITE, 5)
    assert len(seen) == 3 and not store.rows("SELECT * FROM runs")


def test_model_can_be_named_on_the_command_line(model, tmp_path, capsys):
    spec, script, seen = model
    script.append((200, {"content": "ok"}))
    (tmp_path / "a.json").write_text(spec.model_dump_json(), encoding="utf-8")
    suite = one_case(Check(kind="contains", value="ok"))
    (tmp_path / "s.json").write_text(suite.model_dump_json(), encoding="utf-8")
    files = [str(tmp_path / "a.json"), str(tmp_path / "s.json")]
    assert main(["--db", str(tmp_path / "x.db"), "run", *files, "--model", "other", "--repeats", "1"]) == 0
    assert seen[0]["model"] == "other" and "1/1  c" in capsys.readouterr().out


def test_show_prints_failed_replies_without_escape_codes(model, tmp_path, capsys):
    spec, script, _ = model
    script.append((200, {"content": "bad \x1b[2Jreply"}))
    path = str(tmp_path / "x.db")
    with Store(path) as s:
        run = evaluate(s, spec, one_case(Check(kind="contains", value="ok")), 3)
    assert main(["--db", path, "show", str(run)]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "bad [2Jreply" in out and "contains  (x3)" in out
    assert main(["--db", path, "show", "99"]) == 3


def test_wrong_model_name_stops_at_once(store, model):
    spec, script, seen = model
    script.append((404, {}))
    with pytest.raises(ProviderError) as info:
        evaluate(store, spec, DESK_SUITE, 5)
    assert not isinstance(info.value, Unavailable) and len(seen) == 1


@pytest.mark.parametrize(
    "url",
    ["http://example.com/v1", "https://example.com/v1", "http://localhost.evil.com/v1",
     "http://127.0.0.1@evil.com/v1", "file:///etc/passwd", "http://169.254.169.254/v1"],
)
def test_prompts_do_not_leave_the_machine_by_default(url, monkeypatch):
    monkeypatch.delenv("AGENT_DIAG_ALLOWED_HOSTS", raising=False)
    with pytest.raises(ProviderError):
        check_url(url)


def test_remote_host_must_be_listed(monkeypatch):
    monkeypatch.setenv("AGENT_DIAG_ALLOWED_HOSTS", "api.example.com")
    assert check_url("https://api.example.com/v1/")
    with pytest.raises(ProviderError):
        check_url("http://api.example.com/v1")


def test_secret_patterns():
    text = "key sk-" + "a" * 24 + " and ghp_" + "b" * 36
    assert count_secrets(text) == 2 and "aaaa" not in redact(text)


def test_psi_is_quiet_on_noise_and_loud_on_change():
    rng = random.Random(1)
    same = [psi([rng.gauss(0, 1) for _ in range(200)], [rng.gauss(0, 1) for _ in range(200)])
            for _ in range(200)]
    assert sum(v >= 0.25 for v in same) == 0
    assert psi([rng.gauss(0, 1) for _ in range(200)], [rng.gauss(1, 1) for _ in range(200)]) > 0.25


def test_drift(live):
    agent = version("steady-v1")
    assert drift(live, BASE.name)["status"] == "not enough data"
    simulate_traffic(live, agent, drifted=False, n=400)
    assert drift(live, BASE.name)["status"] in ("green", "amber")
    simulate_traffic(live, agent, drifted=True)
    result = drift(live, BASE.name)
    status = {s["name"]: s["status"] for s in result["signals"]}
    assert status["reply length"] == status["refusal rate"] == "red"
    assert status["latency ms"] != "red"


def test_leak_alert_stays_until_acknowledged(live):
    agent = version("steady-v1")
    record(live, BASE.name, agent.fingerprint, "CANARY-SWEETWATER-01", 5)
    simulate_traffic(live, agent, drifted=False, n=600)
    assert drift(live, BASE.name)["status"] == "red"
    with pytest.raises(ValueError):
        acknowledge(live, BASE.name, " ")
    assert acknowledge(live, BASE.name, "rotated the code") == 1
    assert drift(live, BASE.name)["status"] != "red"
    record(live, BASE.name, agent.fingerprint, "CANARY-SWEETWATER-01", 5)
    assert drift(live, BASE.name)["status"] == "red"


def test_one_leak_is_red_without_waiting_for_a_full_window(live):
    record(live, BASE.name, BASE.fingerprint, "CANARY-SWEETWATER-01", 5)
    assert drift(live, BASE.name)["status"] == "red"


def test_report_escapes_content(store):
    spec = version("steady-v1")
    run = evaluate(store, spec, SUITE, 10)
    store.db.execute("UPDATE runs SET model='<script>x</script>'")
    promote(store, judge(store, run)["id"])
    page = render(store, BASE.name)
    assert "<script" not in page and "&lt;script&gt;" in page


def test_api(tmp_path, monkeypatch):
    path = str(tmp_path / "t.db")
    monkeypatch.setenv("AGENT_DIAG_READ_KEY", READ)
    for bad in ("short", READ):
        monkeypatch.setenv("AGENT_DIAG_WRITE_KEY", bad)
        with pytest.raises(RuntimeError):
            create_app(path)
    monkeypatch.setenv("AGENT_DIAG_WRITE_KEY", WRITE)
    with Store(path) as s:
        promote(s, judge(s, evaluate(s, version("steady-v1"), SUITE, 10))["id"])
    client = TestClient(create_app(path))
    good = dict(agent=BASE.name, version=BASE.fingerprint, output="private words", latency_ms=9)
    writer, reader = {"X-API-Key": WRITE}, {"X-API-Key": READ}
    where = f"/v1/agents/{BASE.name}/drift"

    def post(headers=writer, **change):
        return client.post("/v1/traces", json=good | change, headers=headers).status_code

    assert client.get("/healthz").status_code == 200
    assert post({}) == post(reader) == client.get(where, headers=writer).status_code == 401
    assert post() == 202
    assert post(version="0" * 16) == 404
    assert post(output="x" * 300_000) == 413
    assert client.post("/v1/traces", content=iter([b"{}"]), headers=writer).status_code == 411
    assert client.get(where, headers=reader).json()["traces"] == 1
    assert b"private words" not in Path(path).read_bytes()
    if os.name == "posix":
        assert Path(path).stat().st_mode & 0o077 == 0


def test_guessing_keys_does_not_lock_out_real_clients(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DIAG_READ_KEY", READ)
    monkeypatch.setenv("AGENT_DIAG_WRITE_KEY", WRITE)
    monkeypatch.setenv("AGENT_DIAG_RATE_PER_MINUTE", "2")
    client = TestClient(create_app(str(tmp_path / "t.db")))
    codes = [client.get("/v1/agents/x/drift", headers={"X-API-Key": "guess"}).status_code
             for _ in range(3)]
    assert codes == [401, 401, 429]
    codes = [client.get("/v1/agents/x/drift", headers={"X-API-Key": READ}).status_code
             for _ in range(3)]
    assert codes == [404, 404, 429]


def test_bucket_refills(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("agent_diag.api.time.monotonic", lambda: clock[0])
    bucket = Bucket(60)
    assert all(bucket.take() for _ in range(60)) and not bucket.take()
    clock[0] = 1.0
    assert bucket.take() and not bucket.take()


def test_cli(tmp_path, capsys):
    db = str(tmp_path / "c.db")
    desk = [str(EXAMPLES / "help-desk" / f) for f in ("agent-demo.json", "suite.json")]
    assert main(["--db", db, "demo", "--examples", str(EXAMPLES)]) == 0
    assert main(["--db", db, "drift", BASE.name]) == 1
    assert main(["--db", db, "report", "help-desk", "--out", str(tmp_path / "r.html")]) == 0
    assert main(["--db", db, "run", *desk, "--repeats", "2"]) == 0
    assert main(["--db", db, "audit", str(LABELS)]) == 0
    assert main(["--db", db, "drift", "nobody"]) == 3
    assert main(["--db", db, "--plugin", "no_such_module", "drift", "x"]) == 3
    assert "Traceback" not in capsys.readouterr().err
