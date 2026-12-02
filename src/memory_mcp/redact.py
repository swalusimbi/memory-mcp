"""Lightweight secret redactor applied before indexing or returning transcripts."""

from __future__ import annotations

import re
from collections.abc import Callable

REDACTED = "[REDACTED]"

# A digit-free (possibly dotted) name, optionally followed by a subscript or call. The
# value capture stops at "]", "," and whitespace, so "Optional[str]" arrives as
# "Optional[str" and "constr(min_length=8, ...)" as "constr(min_length=8".
_CODE_SHAPE = re.compile(r"([A-Za-z_][A-Za-z_.]*)(?:\[[A-Za-z_.\[]*|\([^()]*\)?)?")
_LOWERCASE_TYPE_NAMES = frozenset(
    {
        "bytearray", "callable", "conbytes", "condecimal", "confloat", "conint",
        "conlist", "conset", "constr", "datetime", "frozenset", "memoryview",
    }
)


def _reads_as_code(value: str) -> bool:
    """True when an unquoted value is shaped like a type annotation or call."""
    match = _CODE_SHAPE.fullmatch(value)
    if match is None:
        return False
    name = match.group(1)
    last = name.rsplit(".", 1)[-1]
    return "." in name or last[:1].isupper() or last in _LOWERCASE_TYPE_NAMES


def _redact_field_value(match: re.Match[str]) -> str:
    """Redact a sensitive YAML/JSON field's value unless it reads as code.

    Quoted values are always redacted. Unquoted ones are kept only when the whole
    value is shaped like a type annotation or call (password: Optional[str],
    api_key: SecretStr, password: constr(min_length=8)), since agent transcripts are
    mostly code and a redacted annotation can no longer be searched. Values with
    digits, symbols or a lowercase non-type name are redacted.
    """
    prefix, quote, value = match.group(1), match.group(2), match.group(3)
    if not quote and _reads_as_code(value):
        return match.group(0)
    return f"{prefix}{quote}{REDACTED}{quote}"


# Each rule is (compiled_regex, replacement). All patterns avoid nested quantifiers.
_REDACTION_RULES: tuple[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = (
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
    # Hugging Face access tokens
    (
        re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
        REDACTED,
    ),
    # JSON Web Tokens (header.payload.signature)
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        REDACTED,
    ),
    # Credentials embedded in database/service URLs: scheme://user:pass@host
    (
        re.compile(
            r"(\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|amqp|https?)://[^/\s:@]+:)([^/\s@]{6,})(@)"
        ),
        rf"\1{REDACTED}\3",
    ),
    # Sensitive query string parameters (?token=..., &api_key=...)
    (
        re.compile(
            r"(?i)([?&](?:token|access_token|api_key|apikey|client_secret|secret)=)([^&\s'\"#]{12,})"
        ),
        rf"\1{REDACTED}",
    ),
    # .env-style assignments for obviously sensitive variable names (keep variable name searchable)
    (
        re.compile(
            r"(?im)^(\s*(?:export\s+)?[A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_KEY|CLIENT_SECRET|PASSWORD|PASSWD)\s*=\s*)(['\"]?)([^\s'\"#]{8,})(\2)"
        ),
        rf"\1\2{REDACTED}\4",
    ),
    # YAML / JSON key-value pairs for obviously sensitive field names
    (
        re.compile(
            r"(?im)(['\"]?(?:api_key|secret_key|access_token|auth_token|private_key|client_secret|password|passwd)['\"]?\s*:\s*)(['\"]?)([^\s'\",}#\]]{8,})(\2)"
        ),
        _redact_field_value,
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
