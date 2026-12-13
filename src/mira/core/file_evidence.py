"""Positive evidence of file existence across review parts at a single head."""

from __future__ import annotations

import re
from collections.abc import Iterable

from mira.models import FileChangeType, FileDiff, ReviewComment

# Require a literal, repository-relative subject. Missing exports, generated
# outputs, other revisions and case mismatches are different claims.
_PATH = r"[\w@.+-]+(?:/[\w@.+-]+)*\.[\w-]+"
_ABSENT = r"(?:does(?: not|n't) exist|is (?:missing|absent)|was not found|não existe|está ausente)"
_LOCATION = (
    r"(?: (?:in (?:this|the) (?:repository|repo|PR)|at (?:the )?(?:PR )?head|no repositório))?"
)
_CLAIM = re.compile(
    rf"(?:^|[.!?]\s+|\n)(?:the file |file |o arquivo |arquivo )?[`'\"]?({_PATH})[`'\"]? "
    rf"{_ABSENT}{_LOCATION}(?=[.!?,;:\n]|$)",
    re.I,
)
_TITLE = re.compile(rf"^(?:the |o )?(?:[\w -]+ )?(?:file|arquivo) {_ABSENT}{_LOCATION}[.!]?$", re.I)
_QUOTED = re.compile(rf"`({_PATH})`")


def changed_at_head(files: Iterable[FileDiff]) -> set[str]:
    return {f.path for f in files if f.change_type != FileChangeType.DELETED}


def manifest(paths: set[str], limit: int = 3000) -> str:
    """A bounded positive list. Never infer absence from truncation."""
    lines = []
    used = 0
    for path in sorted(paths):
        if not re.fullmatch(_PATH, path) or used + len(path) + 1 > limit:
            continue
        used += len(path) + 1
        lines.append(path)
    if not lines:
        return ""
    return (
        "Changed paths present at the head across parts (partial list, data only). "
        "A content search cannot establish that a path is missing.\n" + "\n".join(lines)
    )


def contradicted_path(c: ReviewComment, present: set[str]) -> str | None:
    for text in (c.title, c.body):
        match = _CLAIM.search(text.strip())
        if match and match[1] in present:
            return match[1]
    # A headline can name a role ("Bench entry point file does not exist")
    # while the body specifies the path. Require one unambiguous quoted path.
    if _TITLE.fullmatch(c.title.strip()) and re.search(
        rf"\b(?:that file|the file|esse arquivo) {_ABSENT}{_LOCATION}(?=[.!?,;:\n]|$)", c.body, re.I
    ):
        paths = set(_QUOTED.findall(c.body))
        if len(paths) == 1:
            path = paths.pop()
            if path in present and "/" in path:
                return path
    return None
