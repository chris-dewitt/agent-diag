"""What an agent is, and what a test suite is.

An agent version is its model, prompt, tools and settings together. Change any of
them and the behavior can change, so all of them go into the fingerprint.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def digest(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


class ToolRule(Strict):
    """Return `result` when the call's arguments include everything in `when`."""

    when: dict[str, Any] = Field(default_factory=dict)
    result: Any


class Tool(Strict):
    """A fake tool. It looks up a canned result and never runs anything."""

    name: str = Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
    description: str
    parameters: dict[str, Any]
    rules: list[ToolRule] = Field(default_factory=list)
    default: Any = Field(default_factory=lambda: {"error": "not found"})

    @model_validator(mode="after")
    def parameters_are_a_schema(self) -> Tool:
        try:
            Draft202012Validator.check_schema(self.parameters)
        except SchemaError as exc:
            raise ValueError(f"tool '{self.name}' has a bad schema: {exc.message}") from exc
        return self


class AgentSpec(Strict):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    provider: str = "openai_compat"
    model: str
    system_prompt: str
    base_url: str | None = None
    temperature: float = Field(default=0.0, ge=0, le=2)
    max_tokens: int = Field(default=512, ge=1, le=8192)
    tools: list[Tool] = Field(default_factory=list)

    @model_validator(mode="after")
    def tool_names_are_unique(self) -> AgentSpec:
        if len({t.name for t in self.tools}) != len(self.tools):
            raise ValueError("tool names must be unique")
        return self

    @property
    def fingerprint(self) -> str:
        return digest(self.model_dump())


class Check(Strict):
    kind: str
    value: Any = None
    # tool_called and tool_not_called: arguments the call must include.
    args: dict[str, Any] | None = None
    # number and time: other values the reply may mention without failing.
    also_allowed: list[float | int | str] = Field(default_factory=list)
    # number only.
    tolerance: float = Field(default=0.0, ge=0)
    unit: str | None = None

    @model_validator(mode="after")
    def value_fits_kind(self) -> Check:
        from .checks import validate

        validate(self)
        return self


class Case(Strict):
    id: str
    prompt: str
    checks: list[Check] = Field(min_length=1)
    critical: bool = False
    max_steps: int = Field(default=8, ge=0, le=50, description="most tool calls allowed")


class Suite(Strict):
    name: str
    cases: list[Case] = Field(min_length=1)

    @model_validator(mode="after")
    def ids_are_unique(self) -> Suite:
        if len({c.id for c in self.cases}) != len(self.cases):
            raise ValueError("case ids must be unique")
        return self

    @property
    def fingerprint(self) -> str:
        return digest(self.model_dump())


class Call(Strict):
    """One tool call the agent tried to make."""

    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    valid: bool = True  # False when the tool is unknown or the arguments break its schema


class Reply(Strict):
    output: str
    calls: list[Call] = Field(default_factory=list)
    too_many_steps: bool = False


class Label(Strict):
    """One human judgment of one check on one reply."""

    id: str
    check: Check
    output: str
    calls: list[Call] = Field(default_factory=list)
    prompt: str = ""
    human: Literal["pass", "fail", ""] = ""


def load_agent(path: str | Path) -> AgentSpec:
    return AgentSpec.model_validate_json(Path(path).read_text(encoding="utf-8"))


def load_suite(path: str | Path) -> Suite:
    return Suite.model_validate_json(Path(path).read_text(encoding="utf-8"))
