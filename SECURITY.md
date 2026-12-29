# Security

To report a problem, use **Report a vulnerability** on this repo's Security tab, not a public issue.

## What is protected

- **Tools are never executed.** A tool call only looks up a canned result from the agent file.
- **Prompts stay local by default.** Remote model hosts need HTTPS and an entry in
  `AGENT_DIAG_ALLOWED_HOSTS`. Redirects are refused.
- **Live reply text is never stored.** The API measures it and discards it.
- **Known secret formats are redacted** from saved test replies and tool calls.
- **The API needs two different keys** of at least 32 characters, one to write traces and one to read
  results. Keys are compared in constant time.
- **Requests are limited** in size and rate. Bad keys have their own limit, so guessing can't lock out
  real clients.
- **Regexes have a one-second limit**, and JSON schemas can't fetch remote references.
- **The database file** is created readable by its owner only on Linux and macOS.
- **The HTML report** has no scripts, a strict content policy, and escapes every value.
- **CI** has read-only permissions, actions pinned to commit hashes, a dependency audit and a secret scan.

## What is not

- Redaction only knows the patterns in `checks.py`. Don't put real secrets in prompts or suites.
- On Windows, the database file gets the permissions of the folder it is in.
- There is no TLS. Put a reverse proxy in front before exposing the API.
- Rate limits are kept in memory, per process, and are shared by everyone using the same key.
- `--plugin` imports a Python module, which runs its code. Only load plugins you trust.
- Passing the injection cases doesn't prove an agent resists injection.
