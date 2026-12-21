"""Claude through the Anthropic API with the applicant's own API key (billed separately from
any Claude subscription).

The key is read from the OS keychain at call time and never written anywhere else. Output
is constrained to the requested JSON schema (structured outputs). The system prompt is
marked for prompt caching, so repeated calls with the same instructions cost less. A
monthly spend cap, if set, is checked before every call from recorded token counts.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from tracpilot.drafting.backends.base import BackendError, FailureKind, Generation

if TYPE_CHECKING:
    from collections.abc import Callable

# USD per million tokens: input, output, cache read. Cache writes cost 1.25x input.
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-fable-5-2": (8.00, 40.00, 0.20),
}
# Models that accept server-side refusal fallbacks ("default" routing).
FALLBACK_MODELS = frozenset({"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2"})
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16000


def estimate_cost(
    model: str, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0
) -> float | None:
    prices = PRICES.get(model)
    if prices is None:
        return None
    p_in, p_out, p_read = prices
    return (
        input_tokens * p_in
        + output_tokens * p_out
        + cache_read * p_read
        + cache_write * p_in * 1.25
    ) / 1_000_000


class AnthropicApiBackend:
    name = "anthropic_api"

    def __init__(
        self,
        *,
        default_model: str = "claude-sonnet-5-5",
        monthly_cap_usd: float | None = None,
        spent_this_month: Callable[[], float] | None = None,
        api_key: Callable[[], str | None] | None = None,
        client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self.default_model = default_model
        self.monthly_cap_usd = monthly_cap_usd
        self.spent_this_month = spent_this_month
        self._api_key = api_key or _keychain_key
        self._client_factory = client_factory or _make_client

    def generate_json(
        self, system: str, user: str, schema: dict[str, Any], *, model: str | None = None
    ) -> Generation:
        import anthropic

        model = model or self.default_model
        if self.monthly_cap_usd is not None and self.spent_this_month is not None:
            spent = self.spent_this_month()
            if spent >= self.monthly_cap_usd:
                raise BackendError(
                    FailureKind.USAGE_LIMIT,
                    f"monthly spend cap ${self.monthly_cap_usd:.2f} reached (${spent:.2f} used)",
                )
        key = self._api_key()
        if not key:
            raise BackendError(FailureKind.AUTH, "no Anthropic API key saved")
        client = self._client_factory(key)

        request: dict[str, Any] = {
            "model": model,
            "max_tokens": MAX_TOKENS,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": user}],
            "output_config": {
                "format": {"type": "json_schema", "schema": anthropic.transform_schema(schema)}
            },
        }
        try:
            if model in FALLBACK_MODELS:
                response = client.beta.messages.create(
                    betas=[FALLBACK_BETA], fallbacks="default", **request
                )
            else:
                response = client.messages.create(**request)
        except anthropic.AuthenticationError as exc:
            raise BackendError(FailureKind.AUTH, "the API key was rejected") from exc
        except anthropic.PermissionDeniedError as exc:
            raise BackendError(FailureKind.AUTH, "the API key can't use this model") from exc
        except anthropic.RateLimitError as exc:
            raise BackendError(FailureKind.RATE_LIMIT) from exc
        except anthropic.BadRequestError as exc:
            message = str(getattr(exc, "message", exc))
            kind = (
                FailureKind.USAGE_LIMIT
                if "credit balance" in message.lower()
                else FailureKind.OTHER
            )
            raise BackendError(kind, message[:300]) from exc
        except anthropic.APIStatusError as exc:
            raise BackendError(FailureKind.OTHER, f"HTTP {exc.status_code}") from exc
        except anthropic.APIConnectionError as exc:
            raise BackendError(FailureKind.NETWORK) from exc

        if response.stop_reason == "refusal":
            raise BackendError(FailureKind.REFUSED)
        if response.stop_reason == "max_tokens":
            raise BackendError(FailureKind.BAD_OUTPUT, "the answer was cut off")
        text = next((b.text for b in response.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise BackendError(FailureKind.BAD_OUTPUT, "no JSON in the answer") from exc

        usage = response.usage
        used_model = getattr(response, "model", model) or model
        tokens = {
            "input_tokens": usage.input_tokens or 0,
            "output_tokens": usage.output_tokens or 0,
            "cache_read_tokens": getattr(usage, "cache_read_input_tokens", 0) or 0,
            "cache_write_tokens": getattr(usage, "cache_creation_input_tokens", 0) or 0,
        }
        return Generation(
            data=data,
            backend=self.name,
            model=used_model,
            cost_usd=estimate_cost(
                used_model,
                tokens["input_tokens"],
                tokens["output_tokens"],
                tokens["cache_read_tokens"],
                tokens["cache_write_tokens"],
            ),
            **tokens,
        )


def _keychain_key() -> str | None:
    from tracpilot import secrets

    return secrets.get_secret(secrets.SecretKey.ANTHROPIC_API_KEY)


def _make_client(key: str):
    import anthropic

    return anthropic.Anthropic(api_key=key)
