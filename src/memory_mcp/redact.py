"""Lightweight secret redactor applied before indexing or returning transcripts."""

from __future__ import annotations

import re

REDACTED = "[REDACTED]"

# Each rule is (compiled_regex, replacement). All patterns avoid nested quantifiers.
_REDACTION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # PEM private keys
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED PRIVATE KEY]",
    ),
    # Authorization Bearer / Token headers
    (
        re.compile(
            r"(?i)(\bAuthorization\s*:\s*(?:Bearer|Token)\s+)([A-Za-z0-9._~+/=-]{16,})"
        ),
        rf"\1{REDACTED}",
    ),
    # Anthropic / OpenAI API keys
    (
        re.compile(r"\bsk-(?:ant|proj|live|test)-[A-Za-z0-9_-]{16,}\b"),
        REDACTED,
    ),
    (
        re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
        REDACTED,
    ),
    # GitHub personal access tokens & fine-grained PATs
    (
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        REDACTED,
    ),
    # AWS access key IDs
    (
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        REDACTED,
    ),
    # Google API keys
    (
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
        REDACTED,
    ),
    # Slack tokens
    (
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
        REDACTED,
    ),
    # Stripe secret keys
    (
        re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}\b"),
        REDACTED,
    ),
    # Credentials embedded in database/service URLs: scheme://user:pass@host
    (
        re.compile(
            r"(\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|amqp|https?)://[^/\s:@]+:)([^/\s@]{6,})(@)"
        ),
        rf"\1{REDACTED}\3",
    ),
    # .env-style assignments for obviously sensitive variable names (keep variable name searchable)
    (
        re.compile(
            r"(?im)^(\s*(?:export\s+)?[A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_KEY|CLIENT_SECRET|PASSWORD|PASSWD)\s*=\s*)(['\"]?)([^\s'\"#]{8,})(\2)"
        ),
        rf"\1\2{REDACTED}\4",
    ),
)


def redact_secrets(text: str) -> str:
    """Replace common API keys, tokens and credentials with [REDACTED]."""
    if not text:
        return text
    result = text
    for pattern, replacement in _REDACTION_RULES:
        result = pattern.sub(replacement, result)
    return result
