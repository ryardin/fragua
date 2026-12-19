"""Enmascara secretos antes de persistir o devolver texto."""

import re
from typing import Final, cast

_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
    ),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_.-]{20,}|github_pat_\w{20,})")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("google_key", re.compile(r"\bAIza[A-Za-z0-9_-]{35}")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+")),
    ("bearer", re.compile(r"(?i)(?<=bearer )[A-Za-z0-9._~+/=-]{12,}")),
    ("url_password", re.compile(r"(?<=://)[^\s/:@\[]*:[^\s/@\[]+(?=@)")),
    (
        "assignment",
        re.compile(
            r"(?i)(?<![a-z])((?:[a-z0-9]+[_-])*(?:password|passwd|secret|token|api_?key)"
            r"[\"']?\s*[=:]\s*[\"']?)(?!\[REDACTED)([^\s\"',;]{8,})"
        ),
    ),
)


def redact_text(text: str) -> tuple[str, tuple[str, ...]]:
    """Devuelve el texto enmascarado y los tipos de secreto encontrados."""
    found: list[str] = []
    for kind, pattern in _PATTERNS:
        prefix = r"\1" if pattern.groups else ""
        text, count = pattern.subn(f"{prefix}[REDACTED:{kind}]", text)
        if count:
            found.append(kind)
    return text, tuple(found)


def redact(value: object) -> tuple[object, tuple[str, ...]]:
    """Versión recursiva para datos JSON; también enmascara claves de mapas."""
    if isinstance(value, str):
        return redact_text(value)
    found: list[str] = []
    if isinstance(value, dict):
        result: dict[str, object] = {}
        for key, item in cast(dict[object, object], value).items():
            clean_key, key_kinds = redact_text(str(key))
            clean_item, item_kinds = redact(item)
            result[clean_key] = clean_item
            found += [*key_kinds, *item_kinds]
        return result, tuple(found)
    if isinstance(value, list | tuple):
        items: list[object] = []
        for item in cast(list[object], value):
            clean_item, item_kinds = redact(item)
            items.append(clean_item)
            found += item_kinds
        return items, tuple(found)
    return value, ()
