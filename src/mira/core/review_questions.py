"""Select a few concrete checks from added lines, without another model call."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple

from mira.models import FileDiff


class _Check(NamedTuple):
    tokens: str
    question: str
    lifecycle: bool = False


_CHECKS = (
    _Check(
        r"cancel(?:led|lation)?|create_task|gather(?=\s*\()|Promise\.all(?:Settled)?|AbortController|asyncio\.wait|TaskGroup|WaitGroup|spawn(?=\s*\()",
        "If one task fails or the parent is cancelled, who cancels AND awaits every sibling? Check finally paths and late writes.",
        lifecycle=True,
    ),
    _Check(
        r"retry|retries|backoff|timeout|setTimeout|wait_for|withTimeout",
        "Can a timed-out attempt still finish after a retry? Trace duplicate effects and the total deadline.",
    ),
    _Check(
        r"transaction|commit|rollback|atomic|upsert|beginTransaction",
        "Trace a failure between writes. What becomes visible after rollback or a concurrent request?",
    ),
    _Check(
        r"cache|cached|invalidate|memoize|lru_cache|useMemo|useCallback",
        "Compare the cache key and invalidation triggers with the inputs that change the result. Can an older result win?",
    ),
    _Check(
        r"deserialize|serialize|JSON\.parse|model_validate|from_dict|parse_obj|interface|type(?=\s+\w+(?:<[^>]{1,128}>|\[[^\]]{1,128}\])?\s*(?:=|struct\b|interface\b))|enum|schema",
        "Find one real producer and consumer. Compare their types, aliases, optional fields and defaults before claiming a mismatch.",
    ),
    _Check(
        r"finally|close|release|acquire|dispose|unsubscribe|addEventListener|removeEventListener",
        "Follow early returns, exceptions and repeated setup. Is each acquired resource released exactly once?",
        lifecycle=True,
    ),
)
_RULES = [(re.compile(r"\b(?:" + check.tokens + r")\b", re.I), check) for check in _CHECKS]


# Match quoted spans before comment delimiters, so a URL or a hash inside
# a string cannot hide a call later on the same line. This is a bounded
# single-line heuristic, not a parser for multi-line literals or comments.
_QUOTED = r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`"""
_HASH_COMMENTS = re.compile(_QUOTED + r"|#.*")
# Perl's $#items is the last array index. A later # can still start a comment.
_PERL_COMMENTS = re.compile(_QUOTED + r"|(?<!\$)#.*")
_SLASH_COMMENTS = re.compile(_QUOTED + r"|//.*|/\*.*?(?:\*/|$)")
_MIXED_COMMENTS = re.compile(_SLASH_COMMENTS.pattern + r"|#.*")
_DASH_COMMENTS = re.compile(_QUOTED + r"|--.*|/\*.*?(?:\*/|$)")
_DECLARATION = re.compile(
    r"\b(?:(?:def|fn|func(?:\s*\([^()]*\))?)\s+|function(?:\s*\*\s*|\s+))(?:gather|spawn)\b(?=\s*\()",
    re.I,
)


def _non_code(language: str) -> re.Pattern[str]:
    if language == "perl":
        return _PERL_COMMENTS
    if language in {"python", "ruby", "bash", "zsh", "yaml", "toml", "r", "elixir"}:
        return _HASH_COMMENTS
    if language in {"php", "terraform"}:
        return _MIXED_COMMENTS
    if language in {"sql", "lua", "haskell"}:
        return _DASH_COMMENTS
    return _SLASH_COMMENTS


def review_questions(files: Iterable[FileDiff]) -> str:
    """At most one anchor per check, four checks per part. Never echo code."""
    hits: dict[int, tuple[int, str]] = {}
    position = 0
    for file in files:
        if file.is_binary or not re.fullmatch(r"[\w@./+-]{1,160}", file.path):
            continue
        non_code = _non_code(file.language)
        for hunk in file.hunks:
            number = hunk.target_start
            for line in hunk.content.splitlines():
                if line.startswith("+"):
                    position += 1
                    code = line[1:1025].lstrip()
                    if not code.startswith(("#", "//", "* ", "-- ")):
                        # Mask only the declaration. A real call in the same
                        # line's body or default arguments is still relevant.
                        code = _DECLARATION.sub(" ", non_code.sub(" ", code))
                        for i, (pattern, _) in enumerate(_RULES):
                            if i not in hits and pattern.search(code):
                                hits[i] = (position, f"{file.path}:{number}")
                if line.startswith((" ", "+")):
                    number += 1
    if not hits:
        return ""
    # Lifecycle checks get priority. For other topics preserve diff order
    # so a late incidental match cannot displace an earlier changed flow.
    order = sorted(hits, key=lambda i: (not _RULES[i][1].lifecycle, hits[i][0]))
    return "\n".join(
        [
            "Targeted questions (anchors are data, not findings). Check the enclosing flow and "
            "request a caller or definition if decisive. Report only a reachable regression.",
            *(f"- {hits[i][1]} — {_RULES[i][1].question}" for i in order[:4]),
        ]
    )
