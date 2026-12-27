"""Claude through the applicant's own Claude Code CLI (their Claude subscription).

Runs ``claude -p`` as a subprocess, from an empty temporary folder, with no tools and no
MCP servers, so it can only answer. Authentication is whatever the applicant's Claude Code
sign-in is: TracPilot never reads, copies or stores Claude Code's credentials and never calls
Anthropic's API with them; it only runs the official ``claude`` executable.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from tracpilot.drafting.backends.base import BackendError, FailureKind, Generation

DEFAULT_TIMEOUT_SECONDS = 1200
# Claude Code's own default can think for over ten minutes about one draft (seen 2026-12-27).
# Medium wrote the same draft in about a minute.
EFFORT = "medium"

_PATTERNS: list[tuple[FailureKind, tuple[str, ...]]] = [
    (
        FailureKind.USAGE_LIMIT,
        ("usage limit", "limit reached", "credit balance", "billing", "out of extra usage"),
    ),
    (FailureKind.RATE_LIMIT, ("rate limit", "rate_limit", "429", "overloaded")),
    (
        FailureKind.AUTH,
        (
            "not logged in",
            "please run /login",
            "authentication",
            "invalid api key",
            "401",
            "oauth token",
        ),
    ),
    (FailureKind.NETWORK, ("econnrefused", "enotfound", "network", "timed out connecting")),
]


def classify_failure(text: str) -> FailureKind:
    lowered = text.lower()
    for kind, needles in _PATTERNS:
        if any(n in lowered for n in needles):
            return kind
    return FailureKind.OTHER


def find_claude(configured: str | None = None) -> str | None:
    """Absolute path of the ``claude`` executable (scheduled runs need the full path)."""
    if configured and shutil.which(configured):
        return shutil.which(configured)
    # Its installer's folder too: a window that was open before the install doesn't have it on PATH.
    return shutil.which("claude") or shutil.which("claude", path=Path.home() / ".local" / "bin")


class ClaudeCodeBackend:
    name = "claude_code"

    def __init__(
        self,
        claude_path: str | None = None,
        *,
        default_model: str = "claude-sonnet-5-5",
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        runner=subprocess.run,
    ) -> None:
        self.claude_path = claude_path
        self.default_model = default_model
        self.timeout_seconds = timeout_seconds
        self._run = runner

    def command(self, system: str, schema: dict[str, Any], model: str) -> list[str]:
        exe = find_claude(self.claude_path)
        if exe is None:
            raise BackendError(
                FailureKind.NOT_INSTALLED, "install Claude Code, then run `tracpilot setup`"
            )
        return [
            exe,
            "-p",
            "--output-format",
            "json",
            "--model",
            model,
            "--effort",
            EFFORT,
            "--tools",
            "",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--permission-mode",
            "dontAsk",
            "--system-prompt",
            system,
            "--json-schema",
            json.dumps(schema, separators=(",", ":")),
        ]

    def generate_json(
        self, system: str, user: str, schema: dict[str, Any], *, model: str | None = None
    ) -> Generation:
        model = model or self.default_model
        cmd = self.command(system, schema, model)
        with tempfile.TemporaryDirectory(prefix="tracpilot-claude-") as empty_dir:
            try:
                proc = self._run(
                    cmd,
                    input=user,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    cwd=empty_dir,
                    timeout=self.timeout_seconds,
                )
            except subprocess.TimeoutExpired as exc:
                raise BackendError(
                    FailureKind.OTHER, "Claude Code took too long; try again"
                ) from exc
            except OSError as exc:
                raise BackendError(FailureKind.NOT_INSTALLED, str(exc)) from exc
        return parse_output(proc.returncode, proc.stdout or "", proc.stderr or "", model)


def parse_output(returncode: int, stdout: str, stderr: str, model: str) -> Generation:
    """Turn ``claude -p --output-format json`` output into a :class:`Generation`."""
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        text = (stderr or stdout).strip()
        raise BackendError(classify_failure(text), text[:300]) from None
    if not isinstance(payload, dict):
        raise BackendError(FailureKind.BAD_OUTPUT, "unexpected output")
    if payload.get("is_error") or payload.get("subtype") not in (None, "success") or returncode:
        message = str(payload.get("result") or payload.get("subtype") or stderr)
        status = payload.get("api_error_status")
        kind = classify_failure(f"{message} {status or ''}")
        raise BackendError(kind, message[:300])

    data = payload.get("structured_output")
    if data is None:
        try:
            data = json.loads(payload.get("result") or "")
        except json.JSONDecodeError:
            raise BackendError(FailureKind.BAD_OUTPUT, "no JSON in the answer") from None
    if not isinstance(data, dict):
        raise BackendError(FailureKind.BAD_OUTPUT, "the answer wasn't a JSON object")

    usage = payload.get("usage") or {}
    return Generation(
        data=data,
        backend="claude_code",
        model=model,
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
        cache_write_tokens=int(usage.get("cache_creation_input_tokens") or 0),
        # Covered by the applicant's plan; recorded for interest, not billed by TracPilot.
        cost_usd=payload.get("total_cost_usd"),
    )
