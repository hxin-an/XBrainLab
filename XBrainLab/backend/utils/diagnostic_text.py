"""Bound text and remove credentials and email addresses in every disclosure mode."""

from __future__ import annotations

import ipaddress
import re
import unicodedata

REDACTED_SECRET_MARKER = "[REDACTED_SECRET]"  # noqa: S105 - redaction sentinel
REDACTED_EMAIL_MARKER = "[REDACTED_EMAIL]"
TRUNCATED_INPUT_MARKER = " [TRUNCATED]"
ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[@-_])")
_SECRET_NAME = (
    r"(?:[a-z0-9]+[_-])*"  # noqa: S105 - secret-field matching regex
    r"(?:api[\s_-]*key|access[\s_-]*token|"
    r"access[\s_-]*key[\s_-]*id|"
    r"secret[\s_-]*access[\s_-]*key|aws[\s_-]*session[\s_-]*token|"
    r"x[\s_-]*amz[\s_-]*(?:credential|signature)|"
    r"auth(?:entication|orization)?[\s_-]*token|authorization|"
    r"bearer[\s_-]*token|hf[\s_-]*token|client[\s_-]*secret|"
    r"private[\s_-]*key|secret[\s_-]*key|"
    r"pass[\s_-]*word|pass[\s_-]*wd|token|secret)"
)
_JSON_SECRET_ASSIGNMENT_PATTERN = re.compile(
    rf"""(?ix)
    (?P<key_escape>\\?)
    (?P<quote>["'])
    {_SECRET_NAME}
    (?P=key_escape)
    (?P=quote)
    \s*:\s*
    (?:bearer\s+)?
    (?:
        (?P<value_escape>\\?)
        (?P<value_quote>["'])
        [^"'\r\n]*
        (?P=value_escape)
        (?P=value_quote)
        |
        [^\s,;}}\]]+
    )
    """,
)
_SECRET_ASSIGNMENT_PATTERN = re.compile(
    rf"""(?ix)
    (?<![\w])
    {_SECRET_NAME}
    \s*(?::|=|%3d)\s*
    (?:(?:bearer|basic)\s+)?
    (?:
        "[^"\r\n]*"
        |
        '[^'\r\n]*'
        |
        [^\r\n,;&}}\]]+?
        (?=
            $
            |
            \r?\n
            |
            [,;&}}\]]
            |
            [.!?\u3002\uFF01\uFF1F](?=\s+\S|\s*$)
        )
    )
    """,
)
_URL_USERINFO_PATTERN = re.compile(
    r"(?i)(?P<scheme>[a-z][a-z0-9+.-]{0,31}://)"
    r"(?P<userinfo>[^/@\s]{1,512})@"
)
_AUTH_PARAMETER_VALUE = r"""(?:"(?:\\.|[^"\r\n])*"|'(?:\\.|[^'\r\n])*'|[^,\s;\r\n]+)"""
_AUTH_PARAMETER_SEQUENCE = (
    rf"(?:[a-z][a-z0-9_-]*\s*=\s*{_AUTH_PARAMETER_VALUE}\s*(?:,\s*)?)+"
)
_DIGEST_AUTH_PATTERN = re.compile(
    rf"(?i)(?P<prefix>authorization\s*:\s*)?"
    rf"\bdige[\s_-]*st\s+{_AUTH_PARAMETER_SEQUENCE}"
)
_AWS_AUTH_PATTERN = re.compile(
    rf"(?i)(?P<prefix>authorization\s*:\s*)?"
    rf"\baws4-hmac(?:[\s_-]*sha)?[\s_-]*256\s+{_AUTH_PARAMETER_SEQUENCE}"
)
_DIGEST_CREDENTIAL_PARAMETER_PATTERN = re.compile(
    r"(?i)\b(?:algorithm|charset|cnonce|nc|nonce|opaque|qop|realm|response|"
    r"uri|userhash|username)\s*="
)
_BEARER_SECRET_PATTERN = re.compile(
    r"(?i)(?<![\w])bearer\s+[a-z0-9._~+/=-]+",
)
_TOKEN_LITERAL_PATTERN = re.compile(
    r"(?i)(?<![\w])(?:hf_[a-z0-9_-]{8,}|sk-[a-z0-9_-]{8,}|"
    r"github_pat_[a-z0-9_]{8,}|gh[pousr]_[a-z0-9]{8,})(?![\w])",
)
_CLI_SECRET_OPTION_PATTERN = re.compile(
    rf"""(?ix)
    (?<![\w-])
    --(?:api[-_]?key|access[-_]?token|auth[-_]?token|client[-_]?secret|
    password|passwd|private[-_]?key|secret[-_]?key|token|secret)
    (?:\s+|=)
    {_AUTH_PARAMETER_VALUE}
    """
)
_ENV_SECRET_SPACE_PATTERN = re.compile(
    rf"""(?x)
    (?<![\w])
    (?:ANTHROPIC_API_KEY|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|
    AWS_SESSION_TOKEN|AZURE_CLIENT_SECRET|GITHUB_TOKEN|GITLAB_TOKEN|
    GOOGLE_API_KEY|HF_TOKEN|HUGGINGFACE_TOKEN|OPENAI_API_KEY)
    [ \t]+
    {_AUTH_PARAMETER_VALUE}
    """
)
_MULTILINE_SECRET_HEADER_PATTERN = re.compile(
    rf"""(?ix)
    (?<![\w])
    {_SECRET_NAME}
    \s*(?::|=|%3d)\s*$
    """
)
SECRET_KEY = re.compile(rf"(?i)^{_SECRET_NAME}$")


def truncate_text(text: str, budget: int) -> str:
    if budget <= 0:
        return ""
    candidate = text if len(text) <= budget else text[:budget]
    encoded = candidate.encode("utf-8", errors="replace")
    if candidate is text and len(encoded) <= budget:
        return text
    marker = TRUNCATED_INPUT_MARKER.encode("utf-8")
    if budget <= len(marker):
        return marker[:budget].decode("utf-8", errors="ignore")
    prefix = encoded[: budget - len(marker)].decode("utf-8", errors="ignore")
    return f"{prefix}{TRUNCATED_INPUT_MARKER}"


def remove_controls(
    text: str,
    *,
    preserve_lines: bool = True,
) -> str:
    text = ANSI_ESCAPE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    characters: list[str] = []
    for character in text:
        category = unicodedata.category(character)
        if category in {"Cc", "Cf", "Cs"}:
            if character == "\n" and preserve_lines:
                characters.append(character)
            elif category == "Cc":
                characters.append(" ")
            continue
        characters.append(character)
    rendered = "".join(characters)
    if not preserve_lines:
        return " ".join(rendered.split())
    return rendered


def redact_emails(text: str) -> str:
    """Redact ASCII, Unicode, and IDNA email identities without regex backtracking."""
    rendered: list[str] = []
    cursor = 0
    search_from = 0
    while True:
        at_index = text.find("@", search_from)
        if at_index < 0:
            rendered.append(text[cursor:])
            return "".join(rendered)

        quoted_start = _quoted_email_local_start(text, cursor, at_index)
        if quoted_start is not None:
            start = quoted_start
        else:
            start = at_index
            while start > cursor and _is_email_local_character(text[start - 1]):
                start -= 1

        end = at_index + 1
        if end < len(text) and text[end] == "[":
            literal_end = text.find("]", end + 1)
            if literal_end >= 0:
                end = literal_end + 1
        else:
            while end < len(text) and _is_email_domain_character(text[end]):
                end += 1
            while end > at_index + 1 and text[end - 1] == ".":
                end -= 1

        candidate = text[start:end]
        if _is_email_identity(candidate):
            rendered.append(text[cursor:start])
            rendered.append(REDACTED_EMAIL_MARKER)
            cursor = end
            search_from = end
            continue
        search_from = at_index + 1


def _quoted_email_local_start(text: str, lower_bound: int, at_index: int) -> int | None:
    if at_index <= lower_bound or text[at_index - 1] != '"':
        return None
    index = at_index - 2
    while index >= lower_bound:
        if text[index] != '"':
            index -= 1
            continue
        preceding_backslashes = 0
        lookbehind = index - 1
        while lookbehind >= lower_bound and text[lookbehind] == "\\":
            preceding_backslashes += 1
            lookbehind -= 1
        if preceding_backslashes % 2 == 0:
            return index
        index = lookbehind
    return None


def _is_email_local_character(character: str) -> bool:
    return bool(
        character in "._%+-" or unicodedata.category(character)[:1] in {"L", "M", "N"}
    )


def _is_email_domain_character(character: str) -> bool:
    return bool(
        character in ".-" or unicodedata.category(character)[:1] in {"L", "M", "N"}
    )


def _is_email_identity(candidate: str) -> bool:
    if candidate.count("@") != 1:
        return False
    local, domain = candidate.split("@", maxsplit=1)
    if not _is_valid_email_local_part(local) or len(domain) > 253:
        return False
    if domain.startswith("[") and domain.endswith("]"):
        address = domain[1:-1]
        if address.casefold().startswith("ipv6:"):
            address = address[5:]
        try:
            ipaddress.ip_address(address)
        except ValueError:
            return False
        return True
    labels = domain.split(".")
    if len(labels) < 2 or any(
        not label or label.startswith("-") or label.endswith("-") for label in labels
    ):
        return False
    final_label = labels[-1]
    if not (
        final_label.casefold().startswith("xn--")
        or (
            len(final_label) >= 2
            and all(
                unicodedata.category(character)[:1] in {"L", "M"}
                for character in final_label
            )
        )
    ):
        return False
    try:
        domain.encode("idna")
    except UnicodeError:
        return False
    return True


def _is_valid_email_local_part(local: str) -> bool:
    if not 1 <= len(local) <= 128:
        return False
    if local.startswith('"') and local.endswith('"'):
        inner = local[1:-1]
        if not inner:
            return False
        escaped = False
        for character in inner:
            if escaped:
                escaped = False
                continue
            if character == "\\":
                escaped = True
                continue
            if character in "\r\n" or unicodedata.category(character) in {
                "Cc",
                "Cs",
            }:
                return False
        return not escaped
    return not (
        local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or any(not _is_email_local_character(character) for character in local)
    )


def redact_secrets(text: str) -> str:
    text = _redact_private_key_blocks(text)
    text = _redact_multiline_secret_assignments(text)
    text = _URL_USERINFO_PATTERN.sub(
        lambda match: f"{match.group('scheme')}{REDACTED_SECRET_MARKER}@",
        text,
    )
    text = _AWS_AUTH_PATTERN.sub(
        lambda match: (
            f"{match.group('prefix') or ''}AWS4-HMAC-SHA256 {REDACTED_SECRET_MARKER}"
        ),
        text,
    )
    text = _DIGEST_AUTH_PATTERN.sub(_replace_digest_auth, text)
    text = _CLI_SECRET_OPTION_PATTERN.sub(REDACTED_SECRET_MARKER, text)
    text = _ENV_SECRET_SPACE_PATTERN.sub(REDACTED_SECRET_MARKER, text)
    text = _JSON_SECRET_ASSIGNMENT_PATTERN.sub(REDACTED_SECRET_MARKER, text)
    text = _SECRET_ASSIGNMENT_PATTERN.sub(REDACTED_SECRET_MARKER, text)
    text = _BEARER_SECRET_PATTERN.sub(REDACTED_SECRET_MARKER, text)
    return _TOKEN_LITERAL_PATTERN.sub(REDACTED_SECRET_MARKER, text)


def _redact_private_key_blocks(text: str) -> str:
    if "-----BEGIN " not in text:
        return text
    lines = iter(text.splitlines(keepends=True))
    rendered = []
    for line in lines:
        label = _private_key_pem_label(line)
        if label is None:
            rendered.append(line)
            continue
        rendered.append(REDACTED_SECRET_MARKER + _split_line_ending(line)[1])
        for following in lines:
            if following.strip() == f"-----END {label}-----":
                break
    return "".join(rendered)


def _private_key_pem_label(value: str) -> str | None:
    stripped = value.strip()
    prefix = "-----BEGIN "
    suffix = "-----"
    if not stripped.startswith(prefix) or not stripped.endswith(suffix):
        return None
    label = stripped[len(prefix) : -len(suffix)]
    if label == "PRIVATE KEY" or label.endswith(" PRIVATE KEY"):
        return label
    return None


def _redact_multiline_secret_assignments(text: str) -> str:
    lines = text.splitlines(keepends=True)
    rendered: list[str] = []
    index = 0
    while index < len(lines):
        body, newline = _split_line_ending(lines[index])
        match = _MULTILINE_SECRET_HEADER_PATTERN.search(body)
        if match is None:
            rendered.append(lines[index])
            index += 1
            continue

        rendered.append(f"{body[: match.start()]}{REDACTED_SECRET_MARKER}{newline}")
        assignment_indent = _leading_whitespace_width(body)
        index += 1
        if index == len(lines):
            break
        first, ending = _split_line_ending(lines[index])
        if not first.strip() or _leading_whitespace_width(first) <= assignment_indent:
            rendered.append(ending)
            index += 1
            continue
        while index < len(lines):
            candidate, ending = _split_line_ending(lines[index])
            if (
                candidate.strip()
                and _leading_whitespace_width(candidate) <= assignment_indent
            ):
                break
            rendered.append(ending)
            index += 1
    return "".join(rendered)


def _split_line_ending(value: str) -> tuple[str, str]:
    body = value.rstrip("\r\n")
    return body, value[len(body) :]


def _leading_whitespace_width(value: str) -> int:
    return len(value) - len(value.lstrip(" \t"))


def _replace_digest_auth(match: re.Match[str]) -> str:
    if (
        match.group("prefix") is None
        and _DIGEST_CREDENTIAL_PARAMETER_PATTERN.search(match.group(0)) is None
    ):
        return match.group(0)
    return f"{match.group('prefix') or ''}Digest {REDACTED_SECRET_MARKER}"
