"""Strip credentials and sign-in data from anything shown, copied or exported."""

from __future__ import annotations

import re

_RULES = (
    (re.compile(r"(?i)\b(api[_ ]?hash|password|passwd|2fa|phone_code_hash|verification code|login code|"
                r"session[_ ]string|secret|token)(\s*[=:]\s*|\s+is\s+)(\"[^\"]*\"|'[^']*'|[^\s,;]+)"),
     r"\1\2[hidden]"),
    (re.compile(r"\b[0-9a-fA-F]{32}\b"), "[hidden]"),
    (re.compile(r"(?<![\w-])\+\d[\d ]{7,17}\d\b"), "[phone hidden]"),
    (re.compile(r"\b1[A-Za-z0-9+/_-]{200,}={0,2}"), "[hidden]"),
)


def redact(text: str) -> str:
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text
