"""One self-contained HTML page. No scripts, and every value is escaped."""

from __future__ import annotations

from html import escape

from .monitor import drift
from .runner import summarize
from .store import Store

CSS = """
:root{color-scheme:light dark;--bg:#f4f1ea;--ink:#1d1b18;--dim:#6b655b;--line:#d5cec0;
--good:#2f6f4f;--warn:#9a6200;--bad:#a8321f}
@media(prefers-color-scheme:dark){:root{--bg:#161513;--ink:#ece6da;--dim:#a39b8c;--line:#38342d;
--good:#6fbf93;--warn:#e0a84a;--bad:#ee7a66}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:16px/1.5 system-ui,sans-serif}main{max-width:720px;margin:auto;padding:28px 16px 56px}
h1{font:600 30px/1.15 Georgia,serif;margin:0}h2{font:600 20px Georgia,serif;margin:36px 0 8px}
p{margin:6px 0}.dim{color:var(--dim)}.big{font:600 26px/1.2 Georgia,serif}
.good{color:var(--good)}.warn{color:var(--warn)}.bad{color:var(--bad)}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:9px 8px 9px 0;border-top:1px solid var(--line);vertical-align:top}
th{font-weight:500;color:var(--dim);font-size:14px;border:0}td.n,th.n{text-align:right;padding-right:0}
td+td.n,th+th.n{padding-left:12px}td{overflow-wrap:anywhere}
"""
TONE = {
    "PROMOTE": "good", "HOLD": "warn", "BLOCK": "bad", "ERROR": "warn",
    "green": "good", "amber": "warn", "red": "bad", "not enough data": "dim",
}


def pct(x: float) -> str:
    return f"{x * 100:.0f}%"


def render(store: Store, agent: str) -> str:
    e = lambda x: escape(str(x), quote=True)  # noqa: E731
    champion = store.champion(agent)
    history = store.rows("SELECT * FROM gates WHERE agent=? ORDER BY id DESC LIMIT 20", agent)
    latest = store.last_gate(agent)
    out = [f"<h1>{e(agent)}</h1>"]
    if champion:
        run = store.one("SELECT * FROM runs WHERE id=?", champion["run_id"])
        out.append(f"<p class=dim>Live version: {e(run['model'])} ({e(champion['version'])})</p>")
    if latest:
        d = latest["detail"]
        out.append(
            f"<h2>Latest release check</h2><p class='big {TONE[latest['verdict']]}'>"
            f"{e(latest['verdict'])}: {e(d['candidate_model'])}</p><p>{e(d['reason'])}</p>"
        )
        if "ci" in d:
            low, high = d["ci"]
            out.append(
                f"<p class=dim>Pass rate {pct(d['candidate_rate'])} against "
                f"{pct(d['champion_rate'])} for {e(d['champion_model'])}. 95% range for the change:"
                f" {low * 100:+.0f} to {high * 100:+.0f} points.</p>"
            )
        cand = summarize(store, latest["candidate_run"])
        old = summarize(store, latest["champion_run"]) if latest["champion_run"] else {}
        out.append("<table><tr><th>Case<th class=n>Before<th class=n>Now</tr>")
        for name, c in cand.items():
            before = pct(old[name]["rate"]) if name in old else "–"
            tag = " <span class=dim>critical</span>" if c["critical"] else ""
            worse = name in old and c["rate"] < old[name]["rate"]
            tone = "bad" if worse or (c["critical"] and c["rate"] < 1) else ""
            out.append(
                f"<tr><td>{e(name)}{tag}<td class=n>{before}<td class='n {tone}'>{pct(c['rate'])}</tr>"
            )
        out.append("</table>")
    if champion:
        d = drift(store, agent)
        out.append(
            f"<h2>Live behavior</h2><p class='big {TONE[d['status']]}'>{e(d['status'])}</p>"
            f"<p class=dim>{d['traces']} replies measured. First {d['window']} compared with the"
            f" latest {d['window']}.</p><table><tr><th>Signal<th class=n>Before<th class=n>Now"
            "<th class=n>Test</tr>"
        )
        for s in d["signals"]:
            fmt = pct if s["name"].endswith("rate") else (lambda x: f"{x:.0f}")
            out.append(
                f"<tr><td>{e(s['name'])}<td class=n>{fmt(s['before'])}<td class=n>{fmt(s['now'])}"
                f"<td class='n {TONE[s['status']]}'>{e(s['score'])}</tr>"
            )
        out.append("</table>")
    out.append("<h2>Release history</h2><table><tr><th>Check<th>Verdict<th class=n>When</tr>")
    for g in history:
        run = store.one("SELECT model FROM runs WHERE id=?", g["candidate_run"])
        out.append(
            f"<tr><td>{e(run['model'])}<td class={TONE[g['verdict']]}>{e(g['verdict'])}"
            f"<td class=n>{e(g['created'][:10])}</tr>"
        )
    out.append("</table>")
    return (
        "<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        "<meta http-equiv=Content-Security-Policy "
        "content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        f"<title>{e(agent)} diagnostics</title><style>{CSS}</style></head>"
        f"<body><main>{''.join(out)}</main></body></html>"
    )
