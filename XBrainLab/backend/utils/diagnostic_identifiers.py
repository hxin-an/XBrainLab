"""Redact paths and participant names for public display."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import unicodedata
from urllib.parse import unquote

from . import diagnostic_text as clean

REDACTED_PATH_MARKER = "[REDACTED_PATH]"
_REFERENCE_KEY = secrets.token_bytes(32)
_IDENTITY_ENTITY_LABEL = r"(?:subjects?|participants?|patients?|clients?)"
_IDENTITY_LABEL = (
    rf"{_IDENTITY_ENTITY_LABEL}"
    r"(?:(?:[\s_-]+)(?:ids?|names?|codes?|identit(?:y|ies)))?"
)
_CJK_IDENTITY_LABEL = r"(?:受試者|受试者|參與者|参与者|病人|病患|患者|客戶|客户)"
IDENTITY_KEY = re.compile(
    rf"(?i)^(?:{_IDENTITY_LABEL}|{_CJK_IDENTITY_LABEL})"
    r"(?:(?:[\s_-]+)by(?:[\s_-]+)[a-z0-9_-]+)?$"
)
IDENTITY_BY_CONTAINER = re.compile(r"(?i)(?:_|-)by(?:_|-)")
_PRIVATE_FILE_EXTENSION_PATTERN = (
    r"(?:bdf|bin|brainvision|cfg|cnt|conf|csv|edf|eeg|fif|gdf|gguf|gz|"
    r"h5|hdf5|ini|json|lock|log|mat|mff|npy|npz|nwb|pkl|pt|pth|"
    r"safetensors|set|toml|tsv|txt|vhdr|vmrk|xdf|xml|yaml|yml|zip)"
)
_PRIVATE_FILE_BASENAME_PATTERN = re.compile(
    rf".+\.{_PRIVATE_FILE_EXTENSION_PATTERN}$",
    re.IGNORECASE,
)
_SAFE_PUBLIC_PATH_BASENAMES = frozenset(
    {
        "channels.tsv",
        "config.ini",
        "coordsystem.json",
        "dataset_description.json",
        "events.tsv",
        "f.gdf",
        "participants.tsv",
        "recording.gdf",
        "session.edf",
    }
)
_PRIVATE_URI_PREFIXES = ("file://", "ftp://", "sftp://", "smb://")
_GENERIC_PUBLIC_PATH_DISPLAY_PATTERN = re.compile(
    rf"^file \(\.(?:{_PRIVATE_FILE_EXTENSION_PATTERN})\)$",
    re.IGNORECASE,
)
_PUBLIC_SLASH_COMMANDS = frozenset({"/reset"})
_QUOTED_PATH_PREFIX = (
    r"(?:[A-Za-z]:[\\/]|\\\\|//|/|\$HOME[\\/]|%USERPROFILE%[\\/]|"
    r"(?:file|ftp|sftp|smb)://)"
)
_QUOTED_PATH_PATTERNS = (
    re.compile(
        rf"""(?P<quote>")(?P<path>{_QUOTED_PATH_PREFIX}"""
        r"""(?:\\.|"(?![\s,;:.)\]}!?]|$)|[^"\r\n])*)(?P=quote)""",
    ),
    re.compile(
        rf"""(?P<quote>')(?P<path>{_QUOTED_PATH_PREFIX}"""
        r"""(?:\\.|'(?![\s,;:.)\]}!?]|$)|[^'\r\n])*)(?P=quote)""",
    ),
    re.compile(
        rf"""(?P<quote>`)(?P<path>{_QUOTED_PATH_PREFIX}"""
        r"""(?:\\.|`(?![\s,;:.)\]}!?]|$)|[^`\r\n])*)(?P=quote)""",
    ),
)
_UNQUOTED_PRIVATE_FILE_PATH_PATTERN = re.compile(
    r"""(?P<path>
        (?<![\w:/.\-])
        (?:
            [A-Za-z]:[\\/]
            |
            \\\\[^\\/\r\n,;]+[\\/]
            |
            //[^\\/\r\n,;]+[\\/]
            |
            /(?!/)
            |
            \$HOME[\\/]
            |
            %USERPROFILE%[\\/]
            |
            file://(?:localhost)?/
        )
        [^\r\n,;:)\]}]*?
        \."""
    + _PRIVATE_FILE_EXTENSION_PATTERN
    + r"""
    )
    (?=$|[\s,;:.)\]}!?])
    """,
    re.IGNORECASE | re.VERBOSE,
)
_RELATIVE_PRIVATE_FILE_PATH_PATTERN = re.compile(
    r"""(?ix)
    (?P<path>
        (?<![\w:/.\-])
        (?=
            [^\r\n,;:)\]}]*
            (?:private|clinical|subjects?|participants?|patients?|sub-[A-Za-z0-9]+)
            [\\/]
        )
        (?:
            \.{1,2}[\\/]
            |
            [A-Za-z0-9._-]+[\\/]
        )
        [^\r\n,;:)\]}]*?
        \."""
    + _PRIVATE_FILE_EXTENSION_PATTERN
    + r"""
    )
    (?=$|[\s,;:.)\]}!?])
    """,
    re.IGNORECASE | re.VERBOSE,
)
_RELATIVE_FILE_PATH_PATTERN = re.compile(
    r"""(?ix)
    (?P<path>
        (?<![\w:/.\-])
        (?:\.{1,2}[\\/])?
        [A-Z0-9._~-]+[\\/]
        [^\r\n,;:)\]}]*?
        \."""
    + _PRIVATE_FILE_EXTENSION_PATTERN
    + r"""
    )
    (?=$|[\s,;:.)\]}!?])
    """
)
_RELATIVE_PRIVATE_DIRECTORY_START_PATTERN = re.compile(
    r"""(?ix)
    (?<![\w:/.\-])
    (?:\.{1,2}[\\/])?
    (?:[A-Z0-9._~-]+[\\/])*
    (?:
        private
        |
        clinical(?:[\s_-]+records?)?
        |
        subjects?
        |
        participants?
        |
        patients?
        |
        sub-[A-Z0-9]+
    )
    [\\/]
    """
)
_PATH_PROSE_BOUNDARIES = (
    " because ",
    " after ",
    " before ",
    " while ",
    " when ",
    " but ",
    " therefore ",
    " so that ",
    " is unavailable",
    " was rejected",
    " encountered ",
)
_FILE_URI_PATTERN = re.compile(
    r"""(?ix)
    (?P<uri>
        (?<![\w])
        file://
        (?:[A-Z0-9._~-]+)?
        /
        [^"'`\r\n,;)\]}]*?
        \."""
    + _PRIVATE_FILE_EXTENSION_PATTERN
    + r""")
    (?P<trailing>[.!?]?)
    (?=$|[\s,;:)\]}!?'"`])
    """
)
_ENV_PATH_PATTERN = re.compile(
    r"""(?ix)
    (?P<path>
        (?:
            \$HOME
            |
            %USERPROFILE%
        )
        [\\/][^\s,;:)\]}]+
    )
    """,
)
_UNC_PATH_PATTERN = re.compile(
    r"(?P<path>(?<![\w:])(?:\\\\|//)[^\\/\s,;]+[\\/][^\s,;)\]}]+)"
)
_WINDOWS_PATH_PATTERN = re.compile(r"(?P<path>(?<![\w])(?:[A-Za-z]:[\\/])[^\s,;)\]}]+)")
_POSIX_PATH_PATTERN = re.compile(r"(?P<path>(?<![\w:/])/(?!/)[^\s,;:)\]}]+)")
_IDENTITY_INTERNAL_PERIOD_FRAGMENT = (
    r"(?:(?i:\b(?:dr|jr|mr|mrs|ms|mx|prof|sr|st)\.)|"
    r"(?:\b[^\W\d_]\.))(?=\s+\S)"
)
_QUOTED_IDENTITY_ASSIGNMENT_PATTERN = re.compile(
    rf"""(?ix)
    \b(?P<label>{_IDENTITY_LABEL})
    (?P<separator>\s*(?:=|:)\s*)
    (?P<quote>["'])
    (?P<identifier>(?:\\.|(?!(?P=quote))[^\r\n])+)
    (?P=quote)
    """
)
_IDENTITY_ASSIGNMENT_PATTERN = re.compile(
    rf"""(?x)
    \b(?P<label>(?i:{_IDENTITY_LABEL}))
    (?P<separator>\s*(?:=|:)\s*)
    (?!["'])
    (?P<identifier>
        (?:
            """
    + _IDENTITY_INTERNAL_PERIOD_FRAGMENT
    + r"""
            |
            \.(?!\s+\S)
            |
            [^\r\n;.!?\u3002\uFF01\uFF1F]
        )+?
    )
    (?=
        ;
        |
        \r?\n
        |
        $
        |
        [.!?](?=\s+\S|\s*$)
        |
        [\u3002\uFF01\uFF1F](?=\s*\S|\s*$)
    )
    """
)
# Only the start of the action matters. Keep punctuation before bare status
# matches so recovery instructions survive projection in the original order.
_IDENTITY_ACTION_PATTERNS = (
    re.compile(
        r"(?i),\s*(?:retry|choose|select|continue|review|update|open|fix)\b.*\Z"
    ),
    re.compile(r"\uFF0C\s*(?:請|请|重新|選擇|选择|重試|重试|檢查|检查|繼續|继续).*\Z"),
    re.compile(
        r"(?i)\s+(?:failed\s+validation|was\s+rejected|loaded\s+successfully|"
        r"is\s+(?:invalid|missing))\b.*\Z"
    ),
)

# The identifier is the only span that is replaced. Prefixes and status
# clauses establish its bounds without reconstructing any surrounding text.
_NATURAL_IDENTITY = (
    rf"{_IDENTITY_LABEL}"
    r"\s+(?P<identifier>[^\r\n;.!?\u3002\uFF01\uFF1F]{1,160}?)"
)
_IDENTITY_END = r"(?=$|[;.!?\u3002\uFF01\uFF1F])"
_NATURAL_IDENTITY_STATUS_PATTERN = re.compile(
    rf"""(?ix)
    \b{_NATURAL_IDENTITY}\s+
    (?:
        (?:failed|completed)\s+(?:preprocessing|pre-processing|validation|import|loading)
        | was\s+(?:rejected|accepted|completed|successful)
        | (?:loaded|imported|processed)\s+successfully
        | encountered\s+an?\s+(?:import|loading|validation)\s+error
    )\b
    """
)
_NATURAL_IDENTITY_FAILURE_PREFIX_PATTERN = re.compile(
    rf"""(?ix)
    (?:
        (?:could\s+not|failed\s+to)\s+(?:load|import|process)
        | training\s+failed\s+for
    )\s+{_NATURAL_IDENTITY}{_IDENTITY_END}
    """
)
_NATURAL_IDENTITY_CONTEXT_PATTERN = re.compile(
    rf"(?i)\b{_NATURAL_IDENTITY}\s+(?:at|because|from|in|during)(?=\s+\S)"
)
_NATURAL_IDENTITY_TERMINAL_PATTERN = re.compile(
    rf"(?i)\b{_NATURAL_IDENTITY}{_IDENTITY_END}"
)
_CJK_NAME = r"[\u3400-\u9fff]{2,6}"
_NATURAL_CJK_IDENTITY = rf"{_CJK_IDENTITY_LABEL}(?P<identifier>{_CJK_NAME}?)"
_CJK_OPERATIONS_TRADITIONAL = r"(?:匯入|載入|前處理|預處理)"
_CJK_OPERATIONS_SIMPLIFIED = r"(?:导入|加载|前处理|预处理)"
_NATURAL_CJK_IDENTITY_STATUS_PATTERN = re.compile(
    rf"""(?x)
    {_NATURAL_CJK_IDENTITY}
    (?:
        (?:前處理|預處理)?失敗
        | (?:前处理|预处理)?失败
        | 已完成(?:{_CJK_OPERATIONS_TRADITIONAL}|{_CJK_OPERATIONS_SIMPLIFIED})
        | 已接受
        | (?:匯入|导入|載入|加载)成功
        | 發生{_CJK_OPERATIONS_TRADITIONAL}錯誤
        | 发生{_CJK_OPERATIONS_SIMPLIFIED}错误
        | 無法完成{_CJK_OPERATIONS_TRADITIONAL}
        | 无法完成{_CJK_OPERATIONS_SIMPLIFIED}
    )
    """
)
_NATURAL_CJK_IDENTITY_FAILURE_PREFIX_PATTERN = re.compile(
    rf"(?:無法(?:匯入|載入|完成|處理)|无法(?:导入|加载|完成|处理))"
    rf"{_CJK_IDENTITY_LABEL}(?P<identifier>{_CJK_NAME})"
)
_NATURAL_CJK_IDENTITY_CONTEXT_PATTERN = re.compile(
    rf"{_NATURAL_CJK_IDENTITY}(?:因為|因为|於|于|在|從|从)"
)
_NON_IDENTITY_INSTRUCTION_PATTERN = re.compile(
    r"""(?ix)^
    (?:choose|click|close|continue|fix|move|open|press|reset|retry|review|
    select|update|use)\b
    """
)
_BIDS_SUBJECT_PATTERN = re.compile(
    r"(?i)(?<![A-Za-z0-9])sub-(?P<identifier>[A-Za-z0-9]+)"
)
_PREFIXED_IDENTITY_PATTERN = re.compile(
    r"(?i)\b(?P<label>subject|participant|patient|client)"
    r"(?P<separator>[-_])(?!(?:ids?|ref)\b)(?P<identifier>[A-Za-z0-9]+)"
)
_NON_IDENTITY_PREFIX_TOKENS = frozenset(
    {
        "based",
        "centered",
        "centred",
        "dependent",
        "facing",
        "focused",
        "grouped",
        "independent",
        "level",
        "matched",
        "matter",
        "oriented",
        "reported",
        "related",
        "specific",
        "specificity",
        "stratified",
        "wise",
    }
)
_NON_IDENTITY_ASSIGNMENT_TOKENS = frozenset(
    {
        "missing",
        "n/a",
        "none",
        "not set",
        "not-set",
        "optional",
        "required",
        "unknown",
        "unavailable",
        "unset",
    }
)
_NON_IDENTITY_NATURAL_CJK_TOKENS = frozenset(
    {
        "\u8cc7\u6599",
        "\u6570\u636e",
        "\u8a18\u9304",
        "\u8bb0\u5f55",
        "\u6b04\u4f4d",
        "\u5b57\u6bb5",
        "\u5c0d\u6620",
        "\u6620\u5c04",
        "\u6d41\u7a0b",
    }
)
_NON_IDENTITY_BIDS_TOKENS = frozenset(
    {
        "band",
        "bands",
        "gaussian",
        "harmonic",
        "nyquist",
        "sample",
        "second",
        "sampling",
        "threshold",
        "thresholds",
    }
)
_NON_IDENTITY_BIDS_UNIT_PATTERN = re.compile(r"(?i)^\d+(?:\.\d+)?(?:hz|khz|ms|s)$")
_SUBJECT_REFERENCE_PATTERN = re.compile(r"^\[SUBJECT_REF:[0-9a-f]{12}\]$")
_SUBJECT_REFERENCE_SEARCH_PATTERN = re.compile(r"\[SUBJECT_REF:[0-9a-f]{12}\]")
_PUBLIC_PATH_REFERENCE_PATTERN = re.compile(
    r"^(?P<display>.+) \[REDACTED_PATH\] "
    r"\[PATH_REF:(?P<reference>[0-9a-f]{12}):(?P<signature>[0-9a-f]{12})\]$"
)


def redact_paths(text: str) -> str:
    text = _FILE_URI_PATTERN.sub(_replace_file_uri, text)
    for pattern in _QUOTED_PATH_PATTERNS:
        text = pattern.sub(_replace_quoted_path, text)
    text = _UNQUOTED_PRIVATE_FILE_PATH_PATTERN.sub(_replace_path_match, text)
    text = _RELATIVE_PRIVATE_FILE_PATH_PATTERN.sub(_replace_path_match, text)
    text = _RELATIVE_FILE_PATH_PATTERN.sub(_replace_path_match, text)
    text = _redact_unquoted_paths(text, relative=True)
    text = _redact_unquoted_paths(text, relative=False)
    for pattern in (
        _ENV_PATH_PATTERN,
        _UNC_PATH_PATTERN,
        _WINDOWS_PATH_PATTERN,
        _POSIX_PATH_PATTERN,
    ):
        text = pattern.sub(_replace_path_match, text)
    return text


def _redact_unquoted_paths(text: str, *, relative: bool) -> str:
    """Process one path class per pass, preserving following recovery prose."""
    rendered: list[str] = []
    cursor = 0
    while True:
        match = None
        if relative:
            match = _RELATIVE_PRIVATE_DIRECTORY_START_PATTERN.search(text, cursor)
            start = match.start() if match else None
        else:
            start = _next_unquoted_path_start(text, cursor)
        if start is None:
            rendered.append(text[cursor:])
            return "".join(rendered)
        end = _unquoted_path_end(text, start)
        path = text[start:end].rstrip(" \t")
        if not path or (not relative and _is_public_slash_command(path)):
            skip_to = match.end() if match else start + 1
            rendered.append(text[cursor:skip_to])
            cursor = skip_to
            continue
        rendered.append(text[cursor:start])
        rendered.append(path_reference(path, force=True))
        cursor = start + len(path)


def _next_unquoted_path_start(text: str, offset: int) -> int | None:
    for index in range(offset, len(text)):
        if _is_unquoted_path_start(text, index):
            return index
    return None


def _is_unquoted_path_start(text: str, index: int) -> bool:
    previous = text[index - 1] if index else ""
    boundary = not previous or not (previous.isalnum() or previous == "_")
    for prefix in _PRIVATE_URI_PREFIXES:
        offset = index + len(prefix)
        if text[index:offset].casefold() == prefix:
            return boundary and (
                text.find("/", offset) >= 0 or text.find("\\", offset) >= 0
            )
    if text.startswith(
        ("$HOME/", "$HOME\\", "%USERPROFILE%/", "%USERPROFILE%\\"), index
    ):
        return boundary
    if text[index : index + 1].isalpha() and text.startswith((":\\", ":/"), index + 1):
        return boundary
    if text.startswith(("\\\\", "//"), index):
        return previous != ":"
    if text.startswith("/", index):
        return not previous or not (previous.isalnum() or previous in ":/")
    return False


def _unquoted_path_end(text: str, start: int) -> int:
    hard_end = len(text)
    for index in range(start + 1, len(text)):
        character = text[index]
        if character in "\r\n,;)]}":
            if (
                character == "]"
                and text[
                    max(start, index - len(clean.REDACTED_SECRET_MARKER) + 1) : index
                    + 1
                ]
                == clean.REDACTED_SECRET_MARKER
            ):
                continue
            hard_end = index
            break
        if character in ".!?" and (index + 1 == len(text) or text[index + 1].isspace()):
            hard_end = index
            break

    candidate = text[start:hard_end]
    folded = candidate.casefold()
    # Favor privacy when a path component itself contains prose-like words. The
    # first recovery boundary after the final separator is safe unless another
    # prose-like token follows without an intervening sentence boundary.
    last_separator = max(candidate.rfind("/"), candidate.rfind("\\"))
    prose_boundary_positions: set[int] = set()
    for boundary in _PATH_PROSE_BOUNDARIES:
        search_from = last_separator + 1
        while (index := folded.find(boundary, search_from)) > last_separator:
            prose_boundary_positions.add(index)
            search_from = index + len(boundary)
    prose_boundaries = sorted(prose_boundary_positions)
    prose_end = len(candidate)
    for position, boundary_index in enumerate(prose_boundaries):
        later_boundary = (
            prose_boundaries[position + 1]
            if position + 1 < len(prose_boundaries)
            else None
        )
        if later_boundary is None:
            prose_end = boundary_index
            break
        between = candidate[boundary_index:later_boundary]
        if any(character in between for character in ".!?\u3002\uff01\uff1f"):
            prose_end = boundary_index
            break
    return start + prose_end


def _replace_quoted_path(match: re.Match[str]) -> str:
    quote = match.group("quote")
    if _is_public_slash_command(match.group("path")):
        return match.group(0)
    return f"{quote}{path_reference(match.group('path'))}{quote}"


def _replace_file_uri(match: re.Match[str]) -> str:
    return f"{path_reference(match.group('uri'), force=True)}{match.group('trailing')}"


def _replace_path_match(match: re.Match[str]) -> str:
    path, trailing = _split_trailing_punctuation(match.group("path"))
    if _is_public_slash_command(path):
        return f"{path}{trailing}"
    return f"{path_reference(path, force=True)}{trailing}"


def _split_trailing_punctuation(value: str) -> tuple[str, str]:
    path = value.rstrip(".!?")
    return path, value[len(path) :]


def path_reference(
    value: str,
    *,
    force: bool = False,
) -> str:
    if _is_authenticated_path_reference(value):
        return value
    if not force and not _looks_like_private_path(value):
        return redact_subjects(value)
    normalized = value.replace("\\", "/").rstrip("/")
    basename = normalized.rsplit("/", maxsplit=1)[-1] if normalized else ""
    display = _public_path_display(basename)
    subject_reference = _path_subject_reference(value)
    if subject_reference is not None:
        display = f"{display} {subject_reference}"
    reference = _private_reference(value, namespace="path")
    signature = _path_reference_signature(display, reference)
    return f"{display} {REDACTED_PATH_MARKER} [PATH_REF:{reference}:{signature}]"


def _looks_like_private_path(value: str) -> bool:
    candidate = value.strip()
    folded = candidate.casefold()
    return bool(
        candidate.startswith(("/", "\\\\", "//", "$HOME/", "$HOME\\"))
        or candidate.upper().startswith("%USERPROFILE%")
        or re.match(r"^[A-Za-z]:[\\/]", candidate)
        or folded.startswith(_PRIVATE_URI_PREFIXES)
    )


def _looks_like_file_basename(value: str) -> bool:
    return bool(_PRIVATE_FILE_BASENAME_PATTERN.fullmatch(value))


def _public_path_display(basename: str) -> str:
    if not basename:
        return "private location"
    normalized = basename.casefold()
    if (
        unquote(basename) == basename
        and _public_basename_text(basename) == basename
        and normalized in _SAFE_PUBLIC_PATH_BASENAMES
    ):
        return normalized
    if _looks_like_file_basename(basename):
        extension = basename.rsplit(".", maxsplit=1)[-1].casefold()
        return f"file (.{extension})"
    return "private location"


def _is_public_slash_command(value: str) -> bool:
    return value.casefold() in _PUBLIC_SLASH_COMMANDS


def _path_subject_reference(value: str) -> str | None:
    redacted = redact_subjects(unquote(value))
    match = _SUBJECT_REFERENCE_SEARCH_PATTERN.search(redacted)
    return match.group(0) if match is not None else None


def redact_subjects(text: str) -> str:
    for pattern, replace in (
        (_NATURAL_IDENTITY_FAILURE_PREFIX_PATTERN, _replace_natural_identity),
        (_NATURAL_CJK_IDENTITY_FAILURE_PREFIX_PATTERN, _replace_cjk_identity),
        (_NATURAL_IDENTITY_CONTEXT_PATTERN, _replace_natural_identity),
        (_NATURAL_CJK_IDENTITY_CONTEXT_PATTERN, _replace_cjk_identity),
        (_NATURAL_IDENTITY_STATUS_PATTERN, _replace_natural_identity),
        (_NATURAL_IDENTITY_TERMINAL_PATTERN, _replace_natural_identity),
        (_NATURAL_CJK_IDENTITY_STATUS_PATTERN, _replace_cjk_identity),
        (_QUOTED_IDENTITY_ASSIGNMENT_PATTERN, _replace_quoted_identity),
        (_IDENTITY_ASSIGNMENT_PATTERN, _replace_assigned_identity),
        (_BIDS_SUBJECT_PATTERN, _replace_bids_subject),
        (_PREFIXED_IDENTITY_PATTERN, _replace_prefixed_identity),
    ):
        text = pattern.sub(replace, text)
    return text


def _replace_natural_identity(match: re.Match[str]) -> str:
    identifier = match.group("identifier").strip()
    if not _is_narrow_natural_identity(identifier):
        return match.group(0)
    if match.re in (
        _NATURAL_IDENTITY_CONTEXT_PATTERN,
        _NATURAL_IDENTITY_TERMINAL_PATTERN,
    ) and is_subject_reference(identifier):
        return match.group(0)
    return _replace_identifier_span(match, identifier)


def _replace_cjk_identity(match: re.Match[str]) -> str:
    identifier = match.group("identifier")
    if identifier in _NON_IDENTITY_NATURAL_CJK_TOKENS:
        return match.group(0)
    return _replace_identifier_span(match, identifier)


def _replace_identifier_span(match: re.Match[str], identifier: str) -> str:
    """Keep the original label, spacing and action around a recognized subject."""
    start, end = match.span("identifier")
    return (
        match.string[match.start() : start]
        + subject_marker(identifier)
        + match.string[end : match.end()]
    )


def _is_narrow_natural_identity(value: str) -> bool:
    words = value.split()
    if not 1 <= len(words) <= 6:
        return False
    if len(words) == 1:
        return bool(
            any(character.isdigit() or character.isupper() for character in value)
            or _is_compact_non_ascii_identity(value)
        )
    connectors = {"da", "de", "del", "der", "di", "la", "van", "von"}
    title_cased = all(
        word.casefold() in connectors
        or next(
            (character.isupper() for character in word if character.isalpha()),
            False,
        )
        for word in words
    )
    return title_cased or _is_lowercase_multilingual_identity(words)


def _is_lowercase_multilingual_identity(words: list[str]) -> bool:
    if not any(ord(character) > 127 for word in words for character in word):
        return False
    return all(
        word
        and all(
            unicodedata.category(character)[:1] in {"L", "M"}
            or character in {"-", "'", "\u2019"}
            for character in word
        )
        for word in words
    )


def _is_compact_non_ascii_identity(value: str) -> bool:
    characters = [
        character
        for character in value
        if unicodedata.category(character)[:1] in {"L", "M"}
    ]
    return bool(
        2 <= len(characters) <= 32
        and any(ord(character) > 127 for character in characters)
        and all(
            unicodedata.category(character)[:1] in {"L", "M"}
            or character in {"-", "'", "\u2019"}
            for character in value
        )
    )


def _replace_quoted_identity(match: re.Match[str]) -> str:
    identifier = match.group("identifier")
    if is_non_identity_assignment(identifier) or is_subject_reference(identifier):
        return match.group(0)
    return _replace_identifier_span(match, identifier)


def _replace_assigned_identity(match: re.Match[str]) -> str:
    identifier, action = _split_identity_action(match.group("identifier"))
    identifier, trailing = _split_trailing_punctuation(identifier)
    if is_non_identity_assignment(identifier) or is_subject_reference(identifier):
        return match.group(0)
    return (
        f"{match.group('label')}{match.group('separator')}"
        f"{subject_marker(identifier)}{trailing}{action}"
    )


def _replace_bids_subject(match: re.Match[str]) -> str:
    identifier = match.group("identifier")
    if _is_non_identity_bids_token(
        identifier
    ) or not _is_high_confidence_prefixed_identity(match, label="sub"):
        return match.group(0)
    return f"sub-{subject_marker(identifier)}"


def _replace_prefixed_identity(match: re.Match[str]) -> str:
    if (
        match.group("identifier").casefold() in _NON_IDENTITY_PREFIX_TOKENS
        or not _is_high_confidence_prefixed_identity(
            match,
            label=match.group("label"),
        )
    ):
        return match.group(0)
    return _replace_identifier_span(match, match.group("identifier"))


def is_non_identity_assignment(value: str) -> bool:
    normalized = re.sub(r"[\s._-]+", " ", value.strip()).strip().casefold()
    return bool(
        normalized in _NON_IDENTITY_ASSIGNMENT_TOKENS
        or _NON_IDENTITY_INSTRUCTION_PATTERN.match(normalized)
    )


def _is_high_confidence_prefixed_identity(
    match: re.Match[str],
    *,
    label: str,
) -> bool:
    identifier = match.group("identifier")
    if any(character.isdigit() or character.isupper() for character in identifier):
        return True
    text = match.string
    next_character = text[match.end() : match.end() + 1]
    if next_character == "_":
        return True
    if label.casefold() == "sub" and re.match(
        rf"^\.{_PRIVATE_FILE_EXTENSION_PATTERN}\b",
        text[match.end() :],
        flags=re.IGNORECASE,
    ):
        return True
    context = text[max(0, match.start() - 64) : match.start()].casefold()
    return label.casefold() == "sub" and "bids" in context


def _split_identity_action(value: str) -> tuple[str, str]:
    for pattern in _IDENTITY_ACTION_PATTERNS:
        match = pattern.search(value)
        if match is not None:
            return value[: match.start()], value[match.start() :]
    return value, ""


def _public_basename_text(value: str) -> str:
    text = clean.remove_controls(
        value,
        preserve_lines=False,
    )
    text = clean.redact_secrets(text)
    text = clean.redact_emails(text)
    text = redact_subjects(text)
    return clean.remove_controls(
        text,
        preserve_lines=False,
    )


def is_subject_reference(value: str) -> bool:
    return bool(_SUBJECT_REFERENCE_PATTERN.fullmatch(value.strip()))


def _is_non_identity_bids_token(value: str) -> bool:
    normalized = value.casefold()
    return bool(
        normalized in _NON_IDENTITY_BIDS_TOKENS
        or _NON_IDENTITY_BIDS_UNIT_PATTERN.fullmatch(normalized)
    )


def subject_marker(identifier: str) -> str:
    """Use the same opaque reference for free text and structured values."""
    return f"[SUBJECT_REF:{_private_reference(identifier, namespace='subject')}]"


def _private_reference(value: str, *, namespace: str) -> str:
    safe_value = clean.truncate_text(value, 4096)
    encoded = f"{namespace}\0{safe_value}".encode(
        "utf-8",
        errors="surrogatepass",
    )
    return hmac.new(_REFERENCE_KEY, encoded, hashlib.sha256).hexdigest()[:12]


def _path_reference_signature(display: str, reference: str) -> str:
    return _private_reference(f"{display}\0{reference}", namespace="path-marker")


def _is_authenticated_path_reference(value: str) -> bool:
    match = _PUBLIC_PATH_REFERENCE_PATTERN.fullmatch(value)
    if match is None:
        return False
    display = match.group("display")
    if not _is_safe_public_path_display(display):
        return False
    expected = _path_reference_signature(display, match.group("reference"))
    return hmac.compare_digest(expected, match.group("signature"))


def _is_safe_public_path_display(value: str) -> bool:
    base_display = value
    maybe_base, separator, maybe_reference = value.rpartition(" ")
    if separator and _SUBJECT_REFERENCE_PATTERN.fullmatch(maybe_reference):
        base_display = maybe_base
    if unquote(value) != value or _public_basename_text(value) != value:
        return False
    return bool(
        base_display == "private location"
        or base_display in _SAFE_PUBLIC_PATH_BASENAMES
        or _GENERIC_PUBLIC_PATH_DISPLAY_PATTERN.fullmatch(base_display)
    )
