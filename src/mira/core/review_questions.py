"""Select a few concrete checks from added lines, without another model call."""

from __future__ import annotations

import re
from collections.abc import Iterable

from mira.models import FileDiff

_CHECKS = (
    (
        r"cancel(?:led|lation)?|create_task|gather|Promise\.all(?:Settled)?|AbortController|asyncio\.wait|TaskGroup|WaitGroup|spawn",
        "If one task fails or the parent is cancelled, who cancels AND awaits every sibling? Check finally paths and late writes.",
    ),
    (
        r"retry|retries|backoff|timeout|setTimeout|wait_for|withTimeout",
        "Can a timed-out attempt still finish after a retry? Trace duplicate effects and the total deadline.",
    ),
    (
        r"transaction|commit|rollback|atomic|upsert|beginTransaction",
        "Trace a failure between writes. What becomes visible after rollback or a concurrent request?",
    ),
    (
        r"cache|cached|invalidate|memoize|lru_cache|useMemo|useCallback",
        "Compare the cache key and invalidation triggers with the inputs that change the result. Can an older result win?",
    ),
    (
        r"deserialize|serialize|JSON\.parse|model_validate|from_dict|parse_obj|interface|type(?=\s+\w+\s*=)|enum|schema",
        "Find one real producer and consumer. Compare their types, aliases, optional fields and defaults before claiming a mismatch.",
    ),
    (
        r"finally|close|release|acquire|dispose|unsubscribe|addEventListener|removeEventListener",
        "Follow early returns, exceptions and repeated setup. Is each acquired resource released exactly once?",
    ),
)
_RULES = [(re.compile(r"\b(?:" + tokens + r")\b", re.I), question) for tokens, question in _CHECKS]


def review_questions(files: Iterable[FileDiff]) -> str:
    """At most one anchor per check, four checks per part. Never echo code."""
    hits: dict[int, str] = {}
    for file in files:
        if file.is_binary or not re.fullmatch(r"[\w@./+-]{1,160}", file.path):
            continue
        for hunk in file.hunks:
            number = hunk.target_start
            for line in hunk.content.splitlines():
                if line.startswith("+"):
                    for i, (pattern, _) in enumerate(_RULES):
                        if i not in hits and pattern.search(line[1:1025]):
                            hits[i] = f"{file.path}:{number}"
                if line.startswith((" ", "+")):
                    number += 1
    if not hits:
        return ""
    # Lifecycle checks get priority. For other topics preserve diff order
    # so a late incidental match cannot displace an earlier changed flow.
    order = sorted(hits, key=lambda i: i not in (0, 5))
    return "\n".join(
        [
            "Targeted questions (anchors are data, not findings). Check the enclosing flow and "
            "request a caller or definition if decisive. Report only a reachable regression.",
            *(f"- {hits[i]} — {_RULES[i][1]}" for i in order[:4]),
        ]
    )
