from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from pydantic import BaseModel

from tracpilot import db, secrets
from tracpilot.config import Settings
from tracpilot.drafting.backends import anthropic_api, claude_code
from tracpilot.drafting.backends.base import (
    BackendError,
    FailureKind,
    FallbackBackend,
    Generation,
    generate_validated,
    make_backend,
)

SCHEMA = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}


class City(BaseModel):
    city: str


class ScriptedBackend:
    """Returns the given answers in order (or raises them)."""

    name = "scripted"

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []

    def generate_json(self, system, user, schema, *, model=None) -> Generation:
        self.prompts.append(user)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Generation(data=answer, backend=self.name, model=model or "m")


# --------------------------------------------------------------------------- base


def test_generate_validated_retries_once_with_the_error() -> None:
    backend = ScriptedBackend({"town": "Leeds"}, {"city": "Leeds"})
    seen: list[Generation] = []
    result, _ = generate_validated(backend, "sys", "user", City, on_usage=seen.append)
    assert result == City(city="Leeds")
    assert len(seen) == 2
    assert "did not match the schema" in backend.prompts[1]


def test_generate_validated_gives_up_after_two() -> None:
    backend = ScriptedBackend({"town": "A"}, {"town": "B"})
    with pytest.raises(BackendError) as exc:
        generate_validated(backend, "sys", "user", City)
    assert exc.value.kind is FailureKind.BAD_OUTPUT


def test_fallback_used_only_for_recoverable_failures() -> None:
    fb = FallbackBackend(
        ScriptedBackend(BackendError(FailureKind.USAGE_LIMIT)), ScriptedBackend({"city": "York"})
    )
    assert fb.generate_json("s", "u", SCHEMA).data == {"city": "York"}

    fb = FallbackBackend(
        ScriptedBackend(BackendError(FailureKind.REFUSED)), ScriptedBackend({"city": "York"})
    )
    with pytest.raises(BackendError):
        fb.generate_json("s", "u", SCHEMA)


def test_make_backend_follows_settings() -> None:
    assert make_backend(Settings(backend="claude_code")).name == "claude_code"
    assert make_backend(Settings(backend="anthropic_api")).name == "anthropic_api"
    both = make_backend(Settings(backend="claude_code", fallback_backend="anthropic_api"))
    assert both.name == "claude_code+anthropic_api"


# --------------------------------------------------------------------------- Claude Code


def cli_output(**overrides) -> str:
    payload = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": '{"city":"Paris"}',
        "structured_output": {"city": "Paris"},
        "total_cost_usd": 0.007,
        "usage": {
            "input_tokens": 2,
            "output_tokens": 74,
            "cache_read_input_tokens": 10,
            "cache_creation_input_tokens": 1592,
        },
    }
    payload.update(overrides)
    return json.dumps(payload)


def test_parse_success_uses_structured_output() -> None:
    gen = claude_code.parse_output(0, cli_output(), "", "claude-sonnet-5-5")
    assert gen.data == {"city": "Paris"}
    assert (gen.input_tokens, gen.output_tokens, gen.cache_write_tokens) == (2, 74, 1592)
    assert gen.backend == "claude_code"


def test_parse_falls_back_to_result_text() -> None:
    gen = claude_code.parse_output(0, cli_output(structured_output=None), "", "m")
    assert gen.data == {"city": "Paris"}


@pytest.mark.parametrize(
    ("message", "kind"),
    [
        ("Claude AI usage limit reached|1766300000", FailureKind.USAGE_LIMIT),
        ("Not logged in · Please run /login", FailureKind.AUTH),
        ("API Error: 429 rate_limit_error", FailureKind.RATE_LIMIT),
        ("Something odd", FailureKind.OTHER),
    ],
)
def test_parse_errors_are_classified(message: str, kind: FailureKind) -> None:
    out = cli_output(is_error=True, subtype="error_during_execution", result=message)
    with pytest.raises(BackendError) as exc:
        claude_code.parse_output(1, out, "", "m")
    assert exc.value.kind is kind


def test_parse_non_json_output() -> None:
    with pytest.raises(BackendError) as exc:
        claude_code.parse_output(1, "", "Invalid API key · Please run /login", "m")
    assert exc.value.kind is FailureKind.AUTH


def test_command_has_no_tools_and_runs_in_empty_dir(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(claude_code, "find_claude", lambda configured=None: "C:/bin/claude.exe")
    calls = {}

    def runner(cmd, **kwargs):
        calls["cmd"], calls["kwargs"] = cmd, kwargs
        from pathlib import Path

        assert list(Path(kwargs["cwd"]).iterdir()) == []
        return subprocess.CompletedProcess(cmd, 0, cli_output(), "")

    backend = claude_code.ClaudeCodeBackend(
        "claude", default_model="claude-sonnet-5-5", runner=runner
    )
    gen = backend.generate_json("system text", "the prompt", SCHEMA)
    cmd = calls["cmd"]
    assert gen.data == {"city": "Paris"}
    assert cmd[0] == "C:/bin/claude.exe" and "-p" in cmd
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--effort") + 1] == "medium"  # the default can take over 10 minutes
    assert "--strict-mcp-config" in cmd and "--no-session-persistence" in cmd
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5-5"
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == SCHEMA
    assert calls["kwargs"]["input"] == "the prompt"  # the prompt goes on stdin


def test_missing_claude(monkeypatch) -> None:
    monkeypatch.setattr(claude_code, "find_claude", lambda configured=None: None)
    with pytest.raises(BackendError) as exc:
        claude_code.ClaudeCodeBackend().generate_json("s", "u", SCHEMA)
    assert exc.value.kind is FailureKind.NOT_INSTALLED


def test_timeout(monkeypatch) -> None:
    monkeypatch.setattr(claude_code, "find_claude", lambda configured=None: "claude")

    def runner(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1)

    with pytest.raises(BackendError):
        claude_code.ClaudeCodeBackend(runner=runner).generate_json("s", "u", SCHEMA)


# --------------------------------------------------------------------------- Anthropic API


class FakeMessages:
    def __init__(self, response=None, error=None) -> None:
        self.response, self.error = response, error
        self.kwargs: dict = {}

    def create(self, **kwargs):
        self.kwargs = kwargs
        if self.error:
            raise self.error
        return self.response


def fake_client(messages: FakeMessages):
    return SimpleNamespace(messages=messages, beta=SimpleNamespace(messages=messages))


def response(text='{"city": "Rome"}', stop="end_turn", model="claude-sonnet-5-5"):
    return SimpleNamespace(
        stop_reason=stop,
        model=model,
        content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(
            input_tokens=1000,
            output_tokens=500,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )


def api_backend(messages: FakeMessages, **kwargs) -> anthropic_api.AnthropicApiBackend:
    return anthropic_api.AnthropicApiBackend(
        api_key=lambda: "sk-test", client_factory=lambda key: fake_client(messages), **kwargs
    )


def test_api_success_request_shape() -> None:
    messages = FakeMessages(response())
    gen = api_backend(messages).generate_json("system", "prompt", SCHEMA)
    assert gen.data == {"city": "Rome"}
    assert gen.cost_usd == pytest.approx((1000 * 2 + 500 * 10) / 1_000_000)
    kw = messages.kwargs
    assert kw["model"] == "claude-sonnet-5-5"
    assert kw["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert kw["output_config"]["format"]["type"] == "json_schema"
    assert kw["fallbacks"] == "default" and kw["betas"] == [anthropic_api.FALLBACK_BETA]
    assert kw["messages"] == [{"role": "user", "content": "prompt"}]


def test_api_key_read_from_keychain_at_call_time() -> None:
    messages = FakeMessages(response())
    used = {}
    backend = anthropic_api.AnthropicApiBackend(
        client_factory=lambda key: used.setdefault("key", key) and fake_client(messages)
    )
    with pytest.raises(BackendError) as exc:
        backend.generate_json("s", "u", SCHEMA)
    assert exc.value.kind is FailureKind.AUTH
    secrets.set_secret(secrets.SecretKey.ANTHROPIC_API_KEY, "sk-from-keychain")
    backend.generate_json("s", "u", SCHEMA)
    assert used["key"] == "sk-from-keychain"


def test_api_refusal_and_truncation() -> None:
    with pytest.raises(BackendError) as exc:
        api_backend(FakeMessages(response(stop="refusal"))).generate_json("s", "u", SCHEMA)
    assert exc.value.kind is FailureKind.REFUSED
    with pytest.raises(BackendError) as exc:
        api_backend(FakeMessages(response(stop="max_tokens"))).generate_json("s", "u", SCHEMA)
    assert exc.value.kind is FailureKind.BAD_OUTPUT


def _status_error(cls, status: int, message: str):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(message, response=httpx2.Response(status, request=request), body=None)


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (lambda: _status_error(anthropic.AuthenticationError, 401, "bad key"), FailureKind.AUTH),
        (lambda: _status_error(anthropic.RateLimitError, 429, "slow down"), FailureKind.RATE_LIMIT),
        (
            lambda: _status_error(anthropic.BadRequestError, 400, "Your credit balance is too low"),
            FailureKind.USAGE_LIMIT,
        ),
    ],
)
def test_api_errors_are_classified(error, kind) -> None:
    with pytest.raises(BackendError) as exc:
        api_backend(FakeMessages(error=error())).generate_json("s", "u", SCHEMA)
    assert exc.value.kind is kind
    assert "sk-test" not in str(exc.value)


def test_api_spend_cap_blocks_before_calling() -> None:
    messages = FakeMessages(response())
    backend = api_backend(messages, monthly_cap_usd=5.0, spent_this_month=lambda: 5.01)
    with pytest.raises(BackendError) as exc:
        backend.generate_json("s", "u", SCHEMA)
    assert exc.value.kind is FailureKind.USAGE_LIMIT
    assert messages.kwargs == {}


def test_usage_recorded_and_month_spend(tmp_path) -> None:
    with db.open_db(tmp_path / "t.db") as conn:
        db.record_usage(conn, Generation({}, "anthropic_api", "m", 10, 5, cost_usd=0.25), "cv")
        db.record_usage(conn, Generation({}, "anthropic_api", "m", 10, 5, cost_usd=0.5), "draft")
        db.record_usage(conn, Generation({}, "claude_code", "m", 10, 5, cost_usd=9.0), "draft")
        assert db.api_spend_this_month(conn) == pytest.approx(0.75)


def test_claude_is_found_right_after_it_was_installed(tmp_path, monkeypatch) -> None:
    """The window setup runs in keeps its old PATH, so its install folder is checked too."""
    import sys

    from tracpilot.drafting.backends import claude_code

    monkeypatch.setattr(claude_code.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert claude_code.find_claude() is None
    exe = tmp_path / ".local" / "bin" / ("claude.exe" if sys.platform == "win32" else "claude")
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    exe.chmod(0o755)
    found = claude_code.find_claude()
    assert found and found.lower() == str(exe).lower()
