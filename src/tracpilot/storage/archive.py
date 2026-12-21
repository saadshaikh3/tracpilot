"""The human-readable application archive in the data folder (§8.5)."""

from __future__ import annotations

import re
import unicodedata
from datetime import date

MAX_SLUG = 40


def slugify(text: str | None, max_len: int = MAX_SLUG) -> str:
    """Lower-case ASCII words joined by hyphens, safe in file names on every OS."""
    if not text:
        return "unknown"
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return (slug[:max_len].rstrip("-")) or "unknown"


def application_folder_name(
    day: date | str | None, trust: str | None, title: str | None, ref: str | None
) -> str:
    """<YYYY-MM-DD>_<trust-slug>_<job-title-slug>_<trac-ref> (§8.5)."""
    if isinstance(day, date):
        stamp = day.isoformat()
    elif day and re.match(r"^\d{4}-\d{2}-\d{2}", day):
        stamp = day[:10]
    else:
        stamp = date.today().isoformat()
    return "_".join([stamp, slugify(trust), slugify(title), slugify(ref, 30) if ref else "noref"])


def safe_filename(name: str, default: str = "document") -> str:
    """A file name without path separators or characters Windows refuses."""
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(" .")
    if not name:
        return default
    stem, dot, ext = name.rpartition(".")
    if dot and len(ext) <= 5:
        return f"{stem[:80]}.{ext}"
    return name[:90]
