"""Resolve and verify PR review threads filed in earlier rounds."""

from __future__ import annotations

import logging

from mira.core.change_context import mentions_in, render_changes
from mira.llm.prompts.verify_fixes import (
    VerifyFixesResult,
    build_verify_fixes_prompt,
    fixed_thread_ids,
)
from mira.llm.provider import LLMProvider
from mira.models import PRInfo, ThreadDecision, UnresolvedThread
from mira.providers.base import BaseProvider

logger = logging.getLogger(__name__)

_MAX_FULL_FILE_LINES = 500
_LARGE_FILE_CONTEXT_LINES = 50  # ±50 lines = 100-line window
# The rest of the pull request's diff, for fixes that live outside the file a
# thread is on. Bounded: this runs on every push with open threads.
_MAX_OTHER_CHANGES_CHARS = 12_000


def short_thread_description(body: str) -> str:
    """One-line description of a bot review comment for 'already addressed' context.

    Strips badge/category lines and returns the first bold title; falls back
    to the first non-empty line.
    """
    body = body or ""
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith(("⚠️", "🐛", "💡", "🔒", "⚡", "🛑", "🔵", "🟡", "🟠", "🔴")):
            continue
        if s.startswith("**") and s.endswith("**") and len(s) > 4:
            return s.strip("* ")[:160]
        return s[:160]
    return ""


def _number_lines(content: str) -> str:
    lines = content.splitlines()
    width = len(str(len(lines)))
    return "\n".join(f"{i + 1:>{width}}| {line}" for i, line in enumerate(lines))


def _extract_sections(
    lines: list[str],
    threads: list[UnresolvedThread],
    context_lines: int,
) -> str:
    """Extract and merge ±context_lines windows around each thread's line."""
    total = len(lines)
    width = len(str(total))
    ranges: list[tuple[int, int]] = []
    for t in threads:
        start = max(0, t.line - 1 - context_lines)
        end = min(total, t.line - 1 + context_lines + 1)
        ranges.append((start, end))

    if not ranges:
        return ""
    ranges.sort()
    merged: list[tuple[int, int]] = [ranges[0]]
    for start, end in ranges[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))

    parts: list[str] = []
    for start, end in merged:
        numbered = [f"{i + 1:>{width}}| {lines[i]}" for i in range(start, end)]
        parts.append("\n".join(numbered))
    return "\n...\n".join(parts)


async def _other_changes(
    provider: BaseProvider, pr_info: PRInfo, threads: list[UnresolvedThread]
) -> str:
    """The pull request's changes outside the threads' files, most relevant first.

    The verdicts used to see only the file each thread is on, so a fix in a
    helper, a caller or another package left its thread open forever. Files
    the threads name (by path, or by a symbol on their changed lines) come
    first; every changed file is listed. "" when the diff cannot be read.
    """
    try:
        diff_text = await provider.get_pr_diff(pr_info)
    except Exception as exc:  # noqa: BLE001 — verify against the files alone
        logger.debug("Could not read the diff of %s to verify fixes: %s", pr_info.url, exc)
        return ""
    if not isinstance(diff_text, str) or not diff_text.strip():
        return ""
    try:
        return render_changes(
            diff_text,
            mentions=mentions_in(*(t.body for t in threads)),
            budget=_MAX_OTHER_CHANGES_CHARS,
            exclude_paths={t.path for t in threads},
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not render the diff of %s to verify fixes: %s", pr_info.url, exc)
        return ""


async def verify_fixes(
    llm: LLMProvider,
    file_groups: list[tuple[str, str, list[UnresolvedThread]]],
    other_changes: str = "",
) -> list[str]:
    """Ask the LLM which previously-filed review issues are now fixed."""
    prompt = build_verify_fixes_prompt(file_groups, other_changes=other_changes)
    logger.debug("Verify-fixes prompt:\n%s", prompt[1]["content"])
    result = await llm.generate_object(
        prompt, VerifyFixesResult, name="submit_fix_verdicts", temperature=0.0
    )
    logger.debug("Verify-fixes response: %s", result)
    # Only a thread that was asked about can be resolved. An id the model
    # invented — or copied from somewhere in the file — would otherwise be
    # handed to the platform and close an unrelated thread.
    asked = {t.thread_id for _path, _content, threads in file_groups for t in threads}
    fixed = fixed_thread_ids(result)
    unknown = [thread_id for thread_id in fixed if thread_id not in asked]
    if unknown:
        logger.warning("Ignoring verify-fixes verdicts for unknown thread ids: %s", unknown)
    return [thread_id for thread_id in fixed if thread_id in asked]


async def resolve_verified_threads(
    provider: BaseProvider,
    llm: LLMProvider,
    pr_info: PRInfo,
    bot_name: str | None,
    dry_run: bool,
) -> tuple[int, int, list[UnresolvedThread], list[ThreadDecision]]:
    """Resolve unresolved bot threads the LLM confirms as fixed.

    Returns (threads_checked, threads_resolved, remaining_unresolved, decisions).
    """
    threads = await provider.get_unresolved_bot_threads(pr_info, bot_name)
    if not threads:
        logger.debug("No unresolved bot threads found for PR %s", pr_info.url)
        return 0, 0, [], []

    logger.info(
        "Found %d unresolved bot thread(s) to verify on PR %s",
        len(threads),
        pr_info.url,
    )

    threads_by_path: dict[str, list[UnresolvedThread]] = {}
    for t in threads:
        threads_by_path.setdefault(t.path, []).append(t)

    file_groups: list[tuple[str, str, list[UnresolvedThread]]] = []
    for path, path_threads in threads_by_path.items():
        try:
            content = await provider.get_file_content(
                pr_info, path, pr_info.head_sha or pr_info.head_branch
            )
        except Exception as exc:
            logger.warning("Unable to verify threads on %s: %s", path, exc)
            continue
        if not isinstance(content, str) or not content:
            # Some providers also return empty text for a failed request.
            logger.warning("Unable to verify threads on %s: empty or invalid file content", path)
            continue
        lines = content.splitlines()
        if len(lines) <= _MAX_FULL_FILE_LINES:
            file_groups.append((path, _number_lines(content), path_threads))
        else:
            has_unknown_lines = any(t.line <= 0 for t in path_threads)
            if has_unknown_lines:
                file_groups.append((path, _number_lines(content), path_threads))
            else:
                snippet = _extract_sections(lines, path_threads, _LARGE_FILE_CONTEXT_LINES)
                file_groups.append((path, snippet, path_threads))

    if not file_groups:
        return 0, 0, threads, []
    checked_paths = {path for path, _, _ in file_groups}
    checked = [t for t in threads if t.path in checked_paths]
    other_changes = await _other_changes(provider, pr_info, checked)
    verified_ids = await verify_fixes(llm, file_groups, other_changes)
    verified_set = set(verified_ids)

    decisions = [
        ThreadDecision(
            thread_id=t.thread_id,
            path=t.path,
            line=t.line,
            body=t.body,
            fixed=t.thread_id in verified_set,
        )
        for t in checked
    ]

    resolved = 0
    if verified_ids:
        if dry_run:
            resolved = len(verified_ids)
            logger.info("Dry run: would resolve %d thread(s): %s", resolved, verified_ids)
        else:
            resolved = await provider.resolve_threads(pr_info, verified_ids)
            if resolved < len(verified_ids):
                logger.error(
                    "Failed to resolve %d/%d verified-fixed thread(s) on PR %s",
                    len(verified_ids) - resolved,
                    len(verified_ids),
                    pr_info.url,
                )

    logger.info(
        "LLM verification: checked %d thread(s), %d confirmed fixed, %d resolved",
        len(checked),
        len(verified_ids),
        resolved,
    )

    remaining = [t for t in threads if t.thread_id not in verified_set]
    return len(checked), resolved, remaining, decisions
