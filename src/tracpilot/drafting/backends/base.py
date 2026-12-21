"""One interface for every Claude call TracPilot makes (§7.0).

A backend takes a system prompt, a user prompt and a JSON schema and returns a dict that
matches the schema. :func:`generate_validated` adds pydantic validation and one retry that
shows Claude the validation error.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable

    from tracpilot.config import Settings

M = TypeVar("M", bound=BaseModel)


class FailureKind(StrEnum):
    AUTH = "auth"  # not signed in / bad API key
    RATE_LIMIT = "rate_limit"  # try again shortly
    USAGE_LIMIT = "usage_limit"  # plan allowance, credits or spend cap used up: try next run
    NOT_INSTALLED = "not_installed"
    REFUSED = "refused"
    BAD_OUTPUT = "bad_output"
    NETWORK = "network"
    OTHER = "other"


FRIENDLY = {
    FailureKind.AUTH: (
        "Claude sign-in failed. Run `tracpilot setup --only claude` to sign in again."
    ),
    FailureKind.RATE_LIMIT: "Claude is rate-limiting requests right now; the run will retry later.",
    FailureKind.USAGE_LIMIT: (
        "Your Claude allowance or spend cap has been reached. Remaining jobs stay queued for "
        "the next run."
    ),
    FailureKind.NOT_INSTALLED: "Claude Code isn't installed or can't be found.",
    FailureKind.REFUSED: "Claude declined this request.",
    FailureKind.BAD_OUTPUT: "Claude's answer wasn't in the expected format.",
    FailureKind.NETWORK: "Couldn't reach Claude (network problem).",
    FailureKind.OTHER: "The Claude request failed.",
}


class BackendError(RuntimeError):
    def __init__(self, kind: FailureKind, detail: str = "") -> None:
        self.kind = kind
        self.detail = detail
        super().__init__(FRIENDLY[kind] + (f" ({detail})" if detail else ""))


@dataclass
class Generation:
    data: dict[str, Any]
    backend: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class DraftingBackend(Protocol):
    name: str

    def generate_json(
        self, system: str, user: str, schema: dict[str, Any], *, model: str | None = None
    ) -> Generation: ...


def generate_validated(
    backend: DraftingBackend,
    system: str,
    user: str,
    model_cls: type[M],
    *,
    model: str | None = None,
    on_usage: Callable[[Generation], None] | None = None,
) -> tuple[M, Generation]:
    """Ask for JSON matching ``model_cls``; on a validation error, retry once with it."""
    schema = model_cls.model_json_schema()
    prompt = user
    for attempt in (1, 2):
        gen = backend.generate_json(system, prompt, schema, model=model)
        if on_usage:
            on_usage(gen)
        try:
            return model_cls.model_validate(gen.data), gen
        except ValidationError as exc:
            if attempt == 2:
                raise BackendError(FailureKind.BAD_OUTPUT, _short(exc)) from exc
            prompt = (
                f"{user}\n\nYour previous answer did not match the schema:\n{_short(exc)}\n"
                f"Previous answer:\n{json.dumps(gen.data)[:20000]}\n"
                "Return the corrected JSON only."
            )
    raise AssertionError("unreachable")


def _short(exc: ValidationError, limit: int = 2000) -> str:
    return str(exc)[:limit]


class FallbackBackend:
    """Use ``primary``; when it fails for a reason another backend could avoid, try
    ``fallback`` (configured with ``fallback_backend``)."""

    RETRY_ON = frozenset(
        {
            FailureKind.AUTH,
            FailureKind.USAGE_LIMIT,
            FailureKind.NOT_INSTALLED,
            FailureKind.RATE_LIMIT,
        }
    )

    def __init__(self, primary: DraftingBackend, fallback: DraftingBackend) -> None:
        self.primary = primary
        self.fallback = fallback
        self.name = f"{primary.name}+{fallback.name}"

    def generate_json(
        self, system: str, user: str, schema: dict[str, Any], *, model: str | None = None
    ) -> Generation:
        try:
            return self.primary.generate_json(system, user, schema, model=model)
        except BackendError as exc:
            if exc.kind not in self.RETRY_ON:
                raise
            return self.fallback.generate_json(system, user, schema, model=model)


def make_backend(
    settings: Settings,
    *,
    spent_this_month: Callable[[], float] | None = None,
) -> DraftingBackend:
    """Build the configured backend (with its fallback, if one is set)."""

    def build(name: str) -> DraftingBackend:
        if name == "claude_code":
            from tracpilot.drafting.backends.claude_code import ClaudeCodeBackend

            return ClaudeCodeBackend(settings.claude_path, default_model=settings.models.drafter)
        from tracpilot.drafting.backends.anthropic_api import AnthropicApiBackend

        return AnthropicApiBackend(
            default_model=settings.models.drafter,
            monthly_cap_usd=settings.monthly_spend_cap_usd,
            spent_this_month=spent_this_month,
        )

    primary = build(settings.backend)
    if settings.fallback_backend:
        return FallbackBackend(primary, build(settings.fallback_backend))
    return primary
