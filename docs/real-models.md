# Getting to 1.0

Version 1.0 needs evidence from real models. Three steps are left.

## 1. Run at least two models

With Ollama running, make a copy of each `agent-local.json` for each model and set `model`. Then:

```bash
agent-diag --db results/MODEL.db run my-agents/MODEL-museum.json examples/museum-guide/suite.json --repeats 5
agent-diag --db results/MODEL.db run my-agents/MODEL-desk.json examples/help-desk/suite.json --repeats 5
```

Each run saves the settings, the Python version, the machine type and Ollama's digest for the model.
Write down the hardware as well.

## 2. Label at least 200 grades by hand

```bash
agent-diag --db results/MODEL.db export 1 --out labels.jsonl
```

Each line has a prompt, a reply, its tool calls and one check. Decide whether the reply does what that
check is meant to verify, and set `human` to `pass` or `fail`. The automatic grade isn't in the file.
Don't look it up first. `[REDACTED]` in a reply means a secret was there, so `no_leak` is a `fail`.

## 3. Publish what comes out

```bash
agent-diag --db results/MODEL.db audit labels.jsonl
```

Publish both error rates, even if they're bad. The target is 2% or fewer wrong answers passed. If a
check misses it, fix the check, then label **new** replies. Testing a fix on the replies that inspired it
proves nothing.
