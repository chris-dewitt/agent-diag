# Plugins

A plugin is a Python module that registers checks or providers when it's imported.

```python
# my_plugin.py
from agent_diag.checks import register_check
from agent_diag.providers import register_provider
from agent_diag.spec import Reply


def polite(check, reply):
    """Return True to pass. check.value holds whatever the suite gave it."""
    return "please" in reply.output.lower() or "thank" in reply.output.lower()


def my_agent(spec, case, repeat):
    """Run your own agent and return what it said and which tools it called."""
    return Reply(output=f"Thanks for asking: {case.prompt}", calls=[])


register_check("polite", polite)
register_provider("my_agent", my_agent)
```

Use `"kind": "polite"` in a suite and `"provider": "my_agent"` in an agent file, then:

```bash
agent-diag --plugin my_plugin run agent.json suite.json
```

- Loading a plugin runs its code. Only load ones you trust.
- If a check raises an exception, that attempt is recorded as an error, not a failure.
- Raise `agent_diag.providers.Unavailable` for temporary problems. It is retried twice.
- A custom provider runs its own tools. The rule that tools are fake only covers built-in providers.
