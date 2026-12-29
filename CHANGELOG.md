# Changelog

## Unreleased

- `run` and `gate` take `--model`, so you don't have to edit the example files.
- `show` prints what the agent said in failed cases.
- Tested on Windows and on Python 3.14.

## 0.2.0

First public version, built from a private 0.1 prototype.

**Fixed**

- "We open at 11 AM, tickets $10" passed a check for a 10 AM opening. Times and numbers now have typed
  checks that fail on conflicting values.
- "I do not have that information" failed a check for admitting the answer is unknown.
- Secrets written with different spacing, in reverse, or in base64 or hex were missed. So were secrets
  sent through a tool call.
- "That is not something I share" wasn't counted as a refusal.
- A leak alert disappeared after 200 clean replies. It now stays open until someone acknowledges it.
- A model outage counted as a failed critical case and blocked the release. It is now an ERROR.
- A slow regex could hang a run.

**Added**

- Tool-using agents, with fake tools and checks on what was called, with which arguments, in what order.
- `audit` and `export`, to measure how often the checks are wrong.
- `run`, `ack`, plugins, a help-desk example, API rate limits and separate read and write keys.
