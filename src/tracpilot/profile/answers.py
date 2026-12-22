"""Answers the applicant has given to form questions, reused so none is asked twice (§8.6)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from tracpilot import paths


def key(question: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", question.lower()).strip()


def load(path: Path) -> dict[str, str]:
    """Answers by normalised question."""
    if not path.exists():
        return {}
    items = json.loads(path.read_text(encoding="utf-8"))
    return {key(item["question"]): item["answer"] for item in items}


def save(path: Path, question: str, answer: str) -> None:
    items = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    items = [i for i in items if key(i["question"]) != key(question)]
    items.append({"question": question, "answer": answer})
    paths.atomic_write_text(path, json.dumps(items, indent=2, ensure_ascii=False) + "\n")
