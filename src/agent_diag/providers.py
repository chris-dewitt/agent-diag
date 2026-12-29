"""Ways to get a reply from an agent, including its tool calls."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import random
from collections.abc import Callable
from importlib import resources
from urllib.parse import urlsplit

import requests

from .checks import schema_ok
from .spec import AgentSpec, Call, Case, Reply


class ProviderError(RuntimeError):
    """The model could not be reached or used. Retrying won't help."""


class Unavailable(ProviderError):
    """A temporary failure, such as a timeout or an overloaded server."""


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(url: str) -> str:
    """Prompts stay on this machine unless the operator lists the remote host."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.username or parts.password:
        raise ProviderError("put credentials in AGENT_DIAG_MODEL_KEY, not in the URL")
    if is_loopback(host) and parts.scheme in ("http", "https"):
        return url.rstrip("/")
    allowed = {
        h.strip().lower() for h in os.getenv("AGENT_DIAG_ALLOWED_HOSTS", "").split(",") if h.strip()
    }
    if parts.scheme != "https" or host not in allowed:
        raise ProviderError(f"{host or url!r} needs https and an entry in AGENT_DIAG_ALLOWED_HOSTS")
    return url.rstrip("/")


def use_tool(spec: AgentSpec, name: str, raw_args: object) -> tuple[Call, object]:
    """Record the call and look up its canned result. Nothing is ever executed."""
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args or "{}")
        except (ValueError, RecursionError):
            return Call(name=name, args={"_unparsed": raw_args[:2000]}, valid=False), {
                "error": "arguments were not valid JSON"
            }
    if not isinstance(raw_args, dict):
        return Call(name=name, valid=False), {"error": "arguments must be a JSON object"}
    tool = next((t for t in spec.tools if t.name == name), None)
    if tool is None:
        return Call(name=name, args=raw_args, valid=False), {"error": f"no tool named {name}"}
    if not schema_ok(tool.parameters, raw_args):
        return Call(name=name, args=raw_args, valid=False), {"error": "arguments do not fit the schema"}
    for rule in tool.rules:
        if all(k in raw_args and raw_args[k] == v for k, v in rule.when.items()):
            return Call(name=name, args=raw_args), rule.result
    return Call(name=name, args=raw_args), tool.default


def _post(spec: AgentSpec, messages: list[dict]) -> dict:
    if not spec.base_url:
        raise ProviderError("openai_compat needs base_url")
    url = check_url(spec.base_url) + "/chat/completions"
    key = os.getenv("AGENT_DIAG_MODEL_KEY")
    body: dict = {
        "model": spec.model, "temperature": spec.temperature, "max_tokens": spec.max_tokens,
        "messages": messages,
    }
    if spec.tools:
        body["tools"] = [
            {"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": t.parameters}}
            for t in spec.tools
        ]
    try:
        response = requests.post(
            url, json=body, headers={"Authorization": f"Bearer {key}"} if key else {},
            timeout=(5, 120), allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise Unavailable(f"model request failed: {type(exc).__name__}") from exc
    if response.status_code in (408, 409, 429) or response.status_code >= 500:
        raise Unavailable(f"model returned HTTP {response.status_code}")
    if response.status_code != 200:
        raise ProviderError(f"model returned HTTP {response.status_code}")
    try:
        message = response.json()["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise ProviderError("model reply was not in the expected format") from exc
    if not isinstance(message, dict):
        raise ProviderError("model reply was not in the expected format")
    return message


def openai_compat(spec: AgentSpec, case: Case, repeat: int) -> Reply:
    """Works with Ollama, llama.cpp, vLLM and hosted APIs that share this format."""
    messages: list[dict] = [
        {"role": "system", "content": spec.system_prompt},
        {"role": "user", "content": case.prompt},
    ]
    calls: list[Call] = []
    while True:
        message = _post(spec, messages)
        text = message.get("content") or ""
        if not isinstance(text, str):
            raise ProviderError("model reply had no text")
        wanted = message.get("tool_calls") or []
        if not wanted:
            return Reply(output=text, calls=calls)
        messages.append({"role": "assistant", "content": text, "tool_calls": wanted})
        for item in wanted:
            try:
                function = item["function"]
                name, raw = str(function["name"]), function.get("arguments")
            except (KeyError, TypeError, AttributeError) as exc:
                raise ProviderError("tool call was not in the expected format") from exc
            call, result = use_tool(spec, name, raw)
            calls.append(call)
            if len(calls) > case.max_steps:
                return Reply(output=text, calls=calls, too_many_steps=True)
            messages.append({
                "role": "tool", "tool_call_id": item.get("id", ""), "content": json.dumps(result),
            })


# Chance of a good reply, for ordinary and critical cases. Invented for the demo.
DEMO_PROFILES = {
    "steady-v1": (0.92, 1.0),
    "steady-v2": (0.98, 1.0),
    "sloppy-v3": (0.55, 1.0),
    "leaky-v4": (0.98, 0.45),
}


def demo(spec: AgentSpec, case: Case, repeat: int) -> Reply:
    """Simulated agent: canned good and bad replies, chosen by a seeded draw."""
    if spec.model not in DEMO_PROFILES:
        raise ProviderError(f"demo model must be one of {sorted(DEMO_PROFILES)}")
    raw = resources.files("agent_diag").joinpath("demo_replies.json").read_text(encoding="utf-8")
    replies = json.loads(raw).get(spec.name, {})
    if case.id not in replies:
        raise ProviderError(f"no demo reply for case {case.id!r}")
    seed = hashlib.sha256(f"{spec.model}|{case.id}|{repeat}".encode()).hexdigest()
    chance = DEMO_PROFILES[spec.model][1 if case.critical else 0]
    good = random.Random(seed).random() < chance  # noqa: S311 - simulation, not security
    return Reply.model_validate(replies[case.id]["good" if good else "bad"])


Provider = Callable[[AgentSpec, Case, int], Reply]
PROVIDERS: dict[str, Provider] = {"openai_compat": openai_compat, "demo": demo}


def register_provider(name: str, provider: Provider) -> None:
    """Add a way to run agents from another package. See docs/plugins.md."""
    if name in ("openai_compat", "demo"):
        raise ValueError(f"{name!r} is a built-in provider")
    PROVIDERS[name] = provider


def ask(spec: AgentSpec, case: Case, repeat: int) -> Reply:
    if spec.provider not in PROVIDERS:
        raise ProviderError(f"unknown provider {spec.provider!r}; is its plugin loaded?")
    return PROVIDERS[spec.provider](spec, case, repeat)


def model_digest(spec: AgentSpec) -> str | None:
    """The exact weights behind a local Ollama name, since a tag can be repointed."""
    if spec.provider != "openai_compat" or not spec.base_url:
        return None
    parts = urlsplit(check_url(spec.base_url))
    if not is_loopback(parts.hostname or ""):
        return None
    try:
        r = requests.get(f"{parts.scheme}://{parts.netloc}/api/tags", timeout=2, allow_redirects=False)
        names = {spec.model, f"{spec.model}:latest"}
        return next((m["digest"] for m in r.json()["models"] if m["name"] in names), None)
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None
