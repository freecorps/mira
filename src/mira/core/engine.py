"""Main review orchestration engine."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mira.llm.base import LLMProviderProtocol

from mira.analysis.severity import classify_severity
from mira.config import MiraConfig
from mira.core.chunker import chunk_files
from mira.core.commit_status import ReviewStatusReporter
from mira.core.context import expand_context
from mira.core.dependencies import discover_dependencies
from mira.core.diff_parser import parse_diff
from mira.core.enclosing import build_enclosing_context
from mira.core.ensemble import merge_ensemble_runs
from mira.core.file_evidence import changed_at_head, contradicted_path, manifest
from mira.core.file_filter import filter_files
from mira.core.grouping import cap_comments, prune_group
from mira.core.multipass import (
    drop_unproven,
    pass_seed,
    pass_temperature,
    passes_per_part,
    reading_order_note,
    run_passes,
    vote,
    vote_audit,
    with_reading_order,
)
from mira.core.noise_filter import (
    confidence_floor,
    consolidate_verified,
    drop_already_posted,
    filter_noise,
)
from mira.core.passes import (
    CLEAN_SUMMARIES,
    NO_FILES_SUMMARY,
    NO_ISSUES_SUMMARY,
    agentic_review_loop,
    dependency_review_pass,
    regenerate_summary,
    security_review_pass,
    self_critique,
)
from mira.core.patch_id import file_patch_ids
from mira.core.pr_summary import strip_summary_section
from mira.core.priority import rank_files
from mira.core.review_instructions import (
    InstructionReader,
    changed_instruction_files,
    load_repo_instructions,
    provider_reader,
)
from mira.core.review_questions import review_questions
from mira.core.staged_review import (
    CRITIQUE_FRACTION,
    FOLLOWUP_RESERVE_TOKENS,
    PARTS_FRACTION,
    PartOutcome,
    ReviewBudget,
    StagedSettings,
    build_context_pack,
    render_evidence,
    review_part,
    within,
)
from mira.core.system_pass import system_review_pass
from mira.core.threads import resolve_verified_threads, short_thread_description
from mira.core.verdict import decide_verdict
from mira.exceptions import MiraError, ResponseParseError
from mira.feedback.exposure import (
    ExposedRule,
    ReviewScope,
    exposed_rules_from_rows,
    record_review_exposures,
)
from mira.feedback.models import ReviewFinding
from mira.feedback.provenance import finding_fingerprint, new_finding_id
from mira.feedback.retrieval import render_rule, split_rules
from mira.gate.policy import resolve_policy
from mira.index._store_shared import IndexMatch
from mira.index.code_graph import (
    BlastRadius,
    CodeGraph,
    added_lines,
    build_blast_radius,
    render_blast_radius,
)
from mira.index.context import SnapshotSourceFetcher, build_code_context, snapshot_budget
from mira.index.manifests import _is_lockfile_path, is_manifest
from mira.index.store import IndexStore
from mira.llm import accounting, concurrency
from mira.llm.prompts.review import (
    build_review_prompt,
    build_walkthrough_prompt,
)
from mira.llm.response_parser import (
    convert_to_review_comments,
    convert_to_walkthrough_result,
    parse_llm_response,
    parse_walkthrough_response,
)
from mira.logs import current_trace_id, log_context, set_log_target
from mira.models import (
    WALKTHROUGH_MARKER,
    FileChangeStat,
    FileChangeType,
    FileDiff,
    KeyIssue,
    OverlapFinding,
    PartialDiff,
    PRFingerprint,
    PRInfo,
    ReviewChunk,
    ReviewComment,
    ReviewResult,
    Severity,
    ThreadDecision,
    UnresolvedThread,
    WalkthroughResult,
    build_review_stats,
)
from mira.providers.base import BaseProvider
from mira.verify.session import VerifySession

logger = logging.getLogger(__name__)
ReviewPartResult = tuple[list[ReviewComment], list[KeyIssue], str]

# Room an agentic part keeps free for its tool output (the executor caps it at
# 50 KB per part), so optional context never crowds the loop out of its window.
_AGENTIC_OUTPUT_TOKENS = 13_000
# What a staged part's hard bound allows past its deadline and its degraded
# read's floor: the context pack and the parse, never a model call.
_STAGED_GRACE_SECONDS = 15.0
# How long a part's passes after the first wait for pass 0's first reply to
# start arriving, which is when its prompt is in the endpoint's cache (see
# core/multipass.py). The first streamed event follows the prompt's prefill
# by moments; the cap bounds what a slow or non-streaming endpoint costs.
_PASS_STAGGER_SECONDS = 20.0


def _streams(llm: Any) -> bool:
    """Whether ``llm`` reads its replies as a stream (so a silent call can be hedged)."""
    providers = getattr(llm, "providers", None)
    if isinstance(providers, list) and providers:
        llm = providers[0]
    profile = getattr(llm, "profile", None)
    return bool(profile.get("stream")) if isinstance(profile, dict) else False


def _lookup_effort(config: MiraConfig) -> str | None:
    """``review.lookup_reasoning_effort`` as the agentic loop takes it."""
    effort = config.review.lookup_reasoning_effort
    return None if effort == "inherit" else effort


def _build_review_finding(
    pr_info: PRInfo,
    comment: ReviewComment,
    *,
    prompt_model: str,
    presentation: str = "inline",
    primary_finding_id: str = "",
) -> ReviewFinding:
    finding_id = comment.finding_id or new_finding_id()
    comment.finding_id = finding_id
    detector = comment.source_pass or "main"
    severity = (
        comment.severity.name.lower()
        if isinstance(comment.severity, Severity)
        else str(comment.severity)
    )
    return ReviewFinding(
        id=finding_id,
        fingerprint=finding_fingerprint(
            owner=pr_info.owner,
            repo=pr_info.repo,
            pr_number=pr_info.number,
            base_sha=pr_info.base_sha,
            head_sha=pr_info.head_sha,
            path=comment.path,
            symbol="",
            category=comment.category,
            detector=detector,
            problem=f"{comment.title}\n{comment.body}",
        ),
        review_id=0,
        platform=pr_info.platform,
        owner=pr_info.owner,
        repo=pr_info.repo,
        pr_number=pr_info.number,
        pr_url=pr_info.url,
        base_sha=pr_info.base_sha,
        head_sha=pr_info.head_sha,
        path=comment.path,
        start_line=comment.line,
        end_line=comment.end_line or comment.line,
        symbol="",
        category=comment.category,
        severity=severity,
        confidence=comment.confidence,
        title=comment.title,
        body=comment.body,
        suggestion=comment.suggestion or "",
        detector=detector,
        prompt_model=prompt_model,
        presentation=presentation,
        primary_finding_id=primary_finding_id,
        votes=comment.votes,
        vote_passes=comment.vote_passes,
        verification=comment.verification.outcome if comment.verification else "",
        verification_detail=(comment.verification.reason[:500] if comment.verification else ""),
    )


def _finding_records(
    pr_info: PRInfo, result: ReviewResult, *, prompt_model: str
) -> list[ReviewFinding]:
    """Every finding of a review as a row: posted, grouped under one, or overflowed.

    The cap and the grouping decide how a finding is shown, never whether it
    is recorded: analytics, the merge gate and the feedback loop read these
    rows, and a finding missing from them would be one nobody can learn from.
    A grouped occurrence points at the finding whose comment lists it.
    """
    records: list[ReviewFinding] = []
    shown = [(c, "inline") for c in result.comments]
    shown += [(c, "summary") for c in result.overflow_comments]
    for comment, presentation in shown:
        primary = _build_review_finding(
            pr_info, comment, prompt_model=prompt_model, presentation=presentation
        )
        records.append(primary)
        records.extend(
            _build_review_finding(
                pr_info,
                other,
                prompt_model=prompt_model,
                presentation="grouped",
                primary_finding_id=primary.id,
            )
            for other in comment.occurrences
        )
    return records


def _partial_summary(note: str, summary: str) -> str:
    """Keep useful findings and prior coverage warnings, never a clean placeholder."""
    text = summary.strip()
    if not text or text in CLEAN_SUMMARIES:
        return note
    return note + "\n\n" + text


def _audit_drop(c: ReviewComment, stage: str, reason: str = "") -> dict:
    """Audit entry for a comment removed by a pipeline stage."""
    return {
        "stage": stage,
        "path": c.path,
        "line": c.line,
        "title": c.title,
        "severity": c.severity.name,
        "category": c.category,
        "confidence": c.confidence,
        "reason": reason,
    }


def _audit_stage(audit: list[dict], stage: str, before: list, after: list) -> None:
    """Record comments present before a stage but gone after it (identity-based)."""
    kept = {id(c) for c in after}
    audit.extend(_audit_drop(c, stage) for c in before if id(c) not in kept)


def _clamp_confidence_to_findings(
    walkthrough: WalkthroughResult,
    comments: list[ReviewComment],
) -> None:
    """Tighten the walkthrough confidence score based on actual review findings.

    The LLM rates confidence before chunked review runs, so it hasn't yet seen
    blockers or warnings discovered later. This never *raises* the score — it
    only lowers it when the findings contradict an optimistic initial read.

    Rubric (1=major concerns, 5=safe to merge):
      - ≥1 blocker → score ≤ 2
      - ≥3 warnings (and no blocker) → score ≤ 3
    """
    cs = walkthrough.confidence_score
    if cs is None:
        return

    blockers = sum(1 for c in comments if c.severity == Severity.BLOCKER)
    warnings = sum(1 for c in comments if c.severity == Severity.WARNING)
    original = cs.score

    if blockers > 0 and cs.score > 2:
        cs.score = 2
        cs.label = "Do not merge"
        cs.reason = (
            f"Found {blockers} blocker{'s' if blockers != 1 else ''} "
            "that must be fixed before merge."
        )
    elif warnings >= 3 and cs.score > 3:
        cs.score = 3
        cs.label = "Needs review"
        cs.reason = f"Found {warnings} warnings that need attention before merge."

    if cs.score != original:
        logger.info(
            "Clamped walkthrough confidence from %d to %d (%d blocker(s), %d warning(s))",
            original,
            cs.score,
            blockers,
            warnings,
        )


# Paths excluded from the dedicated security pass — see core/passes.py.
# Keep conservative: anything that might house auth/crypto/origin/injection logic stays in.
_SECURITY_PASS_SKIP_PATTERNS = (
    # Tests: assertions about behavior, not the behavior itself.
    "spec/",
    "/__tests__/",
    "/__fixtures__/",
    "/fixtures/",
    # Docs and changelogs.
    ".md",
    ".rst",
    ".txt",
    "CHANGELOG",
    "LICENSE",
    # Pure styles: extremely rare attack surface; XSS through CSS would
    # show up in the embedded JS or template, not the .scss.
    ".css",
    ".scss",
    ".less",
    ".sass",
    # Lockfiles: package manager output, not application code.
    ".lock",
    "package-lock.json",
    "yarn.lock",
    "Pipfile.lock",
    # Common build / vendor output, in case file_filter let it through.
    "/dist/",
    "/build/",
    "/vendor/",
    "/node_modules/",
)

_SECURITY_TEST_SUFFIXES = (
    "_test.go",
    "_test.py",
    "_spec.rb",
    "_spec.js",
    "_spec.ts",
    ".test.js",
    ".test.jsx",
    ".test.ts",
    ".test.tsx",
    ".spec.js",
    ".spec.jsx",
    ".spec.ts",
    ".spec.tsx",
)


def _security_relevant_files(files: list) -> list:
    """Return the subset of files plausibly containing security findings.

    The dedicated security pass runs as one LLM call across the entire
    diff. When the diff is dominated by specs / lockfiles,
    those non-code files dilute attention away from the actual vulnerable
    code. This filter trims the obvious-no-finding cases so the model can
    focus.
    """
    keep = []
    for f in files:
        path = f.path
        lower = path.lower()
        if any(p in lower for p in _SECURITY_PASS_SKIP_PATTERNS):
            continue
        if any(lower.endswith(s) for s in _SECURITY_TEST_SUFFIXES):
            continue
        keep.append(f)
    return keep


def _manifest_files(files: list) -> list:
    """Return changed dependency-manifest files for the dependency pass.

    Keeps package.json / pyproject.toml / requirements.txt / go.mod / Dockerfile
    that were added or modified. Lockfiles are excluded — they record resolved
    transitive deps that churn constantly and would only add noise; we only care
    about human-declared dependencies. Deleted manifests add nothing to check.
    """
    keep = []
    for f in files:
        if (
            f.change_type in (FileChangeType.ADDED, FileChangeType.MODIFIED)
            and is_manifest(f.path)
            and not _is_lockfile_path(f.path)
        ):
            keep.append(f)
    return keep


def _select_files_by_priority(
    files: list,
    max_total_size: int,
    max_per_file_size: int,
    only_paths: set[str] | None = None,
) -> tuple[list, list[tuple[str, str]]]:
    """Rank-and-select files for a single review pass.

    Returns ``(selected, skipped)``. ``selected`` is the list of FileDiff
    objects to actually review. ``skipped`` is a list of ``(path, reason)``
    pairs explaining what was dropped — surfaced to the user in the walkthrough.

    Selection rule:
      1. Drop files whose individual diff text exceeds ``max_per_file_size``
         (typically lockfiles, generated SDKs).
      2. If ``only_paths`` is set, drop everything not in it (used by the
         ``review-rest`` command to target previously-skipped files only).
      3. Rank remaining files by priority, then take from the top until the
         total size exceeds ``max_total_size``.
    """
    selected: list = []
    skipped: list[tuple[str, str]] = []

    candidates: list = []
    for f in files:
        if only_paths is not None and f.path not in only_paths:
            continue
        file_diff_text_len = sum(len(h.content) for h in f.hunks)
        if file_diff_text_len > max_per_file_size:
            skipped.append((f.path, f"file diff too large ({file_diff_text_len} chars)"))
            continue
        candidates.append((f, file_diff_text_len))

    ranked = rank_files([f for f, _ in candidates])
    sizes = {f.path: size for f, size in candidates}

    running_size = 0
    for f, _priority in ranked:
        size = sizes.get(f.path, 0)
        if running_size + size > max_total_size:
            skipped.append((f.path, "diff size limit reached"))
            continue
        selected.append(f)
        running_size += size

    return selected, skipped


_ORPHAN_LINE_TOLERANCE = 3


def _drop_orphan_key_issues(
    key_issues: list[KeyIssue],
    final_comments: list[ReviewComment],
) -> list[KeyIssue]:
    """Drop key_issues whose inline comment didn't survive filtering.

    The LLM emits ``key_issues`` and ``comments`` as independent arrays in
    ``submit_review``, so a key_issue can outlive the comment it points to
    after noise filtering or self-critique drops the inline. Keep only
    key_issues that point near a surviving comment so the Walkthrough's
    "Key Issues" table stays in sync with what actually got posted.

    A small ±_ORPHAN_LINE_TOLERANCE line tolerance is applied because the
    LLM sometimes picks the function/header line for a key_issue while
    filing the inline at the actual problem line a few lines below.
    """
    by_path: dict[str, list[tuple[int, int]]] = {}
    for c in final_comments:
        start = c.line - _ORPHAN_LINE_TOLERANCE
        end = (c.end_line or c.line) + _ORPHAN_LINE_TOLERANCE
        by_path.setdefault(c.path, []).append((start, end))

    def _matches(ki: KeyIssue) -> bool:
        return any(start <= ki.line <= end for start, end in by_path.get(ki.path, ()))

    return [ki for ki in key_issues if _matches(ki)]


def _diff_line_map(diff_text: str) -> dict[str, set[int]]:
    """New-side line numbers covered by each file's hunks.

    These are the only lines GitHub will anchor an inline review comment to;
    anything outside gets a 422 at posting time.
    """
    lines: dict[str, set[int]] = {}
    try:
        patch = parse_diff(diff_text)
    except Exception:
        return lines
    for f in patch.files:
        covered = lines.setdefault(f.path, set())
        for h in f.hunks:
            covered.update(range(h.target_start, h.target_start + h.target_length))
    return lines


def _drop_unanchorable_comments(
    comments: list[ReviewComment],
    line_map: dict[str, set[int]],
) -> tuple[list[ReviewComment], list[ReviewComment]]:
    """Split comments into (anchorable, dropped) against the PR's base diff.

    A round-2 review of a merge commit can produce findings on mainline code
    that isn't part of the PR's own diff — GitHub rejects those inlines.
    """
    dropped: list[ReviewComment] = []

    def _anchorable(c: ReviewComment) -> bool:
        covered = line_map.get(c.path, set())
        anchor = c.end_line if (c.end_line and c.end_line > c.line) else c.line
        if c.line in covered and anchor in covered:
            return True
        dropped.append(c)
        return False

    # Occurrences of a grouped finding are held to the same rule: an "Also at"
    # link to a line the pull request did not change points at nothing it did.
    kept: list[ReviewComment] = []
    for c in comments:
        survivor = prune_group(c, _anchorable)
        if survivor is not None:
            kept.append(survivor)
    return kept, dropped


_DIFF_HEADER_RE = re.compile(r"^diff --git \"?a/.*?\"? \"?b/(.*?)\"?$")


def _patches_read(
    full_diff_text: str, previous: dict[str, str], result: ReviewResult
) -> dict[str, str]:
    """``{path: patch id}`` to record as read by this review.

    Every file of the pull request at its current patch — what was not in
    this round's diff is unchanged since the last one read it — except the
    files this review left unread (a failed part, a size cap), which keep the
    patch the last review read, or none: the next round reviews them.
    """
    unread = set(result.skipped_paths or [])
    current = file_patch_ids(full_diff_text)
    out = {path: pid for path, pid in current.items() if path not in unread}
    out.update({path: previous[path] for path in unread if path in previous and path in current})
    return out


def _restrict_diff_to_paths(diff_text: str, paths: set[str]) -> str:
    """Keep only the per-file sections of a unified diff whose new path is in ``paths``.

    Used to trim a round-2 incremental (compare) diff down to the PR's own
    files: a merge commit's compare diff includes everything the base branch
    brought in, which isn't this PR's code to review.
    """
    sections = re.split(r"(?m)^(?=diff --git )", diff_text)
    kept: list[str] = []
    for section in sections:
        header = section.split("\n", 1)[0]
        m = _DIFF_HEADER_RE.match(header)
        if m is None or m.group(1) in paths:
            kept.append(section)
    return "".join(kept)


def filter_blast_radius_for_visibility(
    dependents: list[dict],
    reviewed_private: bool | None,
    dependent_private: Callable[[str], bool | None],
) -> list[dict]:
    """Keep blast-radius dependents safe to name in the reviewed repo's review.

    A public review is world-readable, so it must only name repos already
    known to be public. If the reviewed repo is *known* private, keep all
    dependents; otherwise (public or unknown) keep only dependents that are
    *known* public. ``dependent_private`` maps "owner/repo" → True/False/None,
    where None (unknown) is treated as private.
    """
    if reviewed_private is True:
        return dependents
    return [d for d in dependents if dependent_private(d["repo"]) is False]


def _timed_out(exc: BaseException) -> bool:
    """Whether a failure was, somewhere down its cause chain, a timeout."""
    import httpx

    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    # Both links: ``raise ... from err`` inside a handler sets a cause and a
    # context, and the timeout can sit behind either.
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (TimeoutError, httpx.TimeoutException)):
            return True
        pending.extend(link for link in (current.__cause__, current.__context__) if link)
    return False


class ReviewEngine:
    """Orchestrates the full PR review pipeline."""

    def __init__(
        self,
        config: MiraConfig,
        llm: LLMProviderProtocol,
        provider: BaseProvider | None = None,
        bot_name: str = "miracodeai",
        dry_run: bool = False,
        indexing_llm: LLMProviderProtocol | None = None,
        security_llm: LLMProviderProtocol | None = None,
        *,
        full_review: bool = False,
    ) -> None:
        self.config = config
        # `@mira full review`: review the whole pull request as a first pass
        # would — the full diff and round-1 thresholds — even when earlier
        # passes left threads behind and a compare base is stored.
        self.full_review = full_review
        self.llm = llm
        self.indexing_llm = indexing_llm or llm
        self.security_llm = security_llm or llm
        # The review client with thinking off, for a staged part that ran out
        # of time (see `_degraded_llm`). Built on first use.
        self._degraded_client: LLMProviderProtocol | None = None
        self.provider = provider
        self.bot_name = bot_name
        self.dry_run = dry_run
        # `_jit_needed` (per-PR: index has no summaries for *this PR's* files)
        # is not the same as `_index_was_empty` (whole-repo: no data at all).
        # Only the latter drives the user-visible "your repo isn't indexed" nudge.
        self._jit_needed = False
        self._index_was_empty = False
        # Whether this review saw an index with files in it, which is what
        # `grep_index` searches. Set while the review context is built.
        self._index_searchable = False
        self._agentic_source_fetcher: object | None = None
        self._agentic_repo_tree: list[str] = []
        # The review's one reader of the reviewed commit (see
        # SnapshotSourceFetcher). Built per review, closed when it ends.
        self._source: SnapshotSourceFetcher | None = None
        # Rules retrieval put in front of this review. Recorded as Phase 3
        # evaluations once the review has been posted and has an id.
        self._exposed_rules: list[ExposedRule] = []
        self._review_scope = ReviewScope()
        # Row id of the review this pass recorded, so the Phase 4 gate decision
        # can point back at the review it was decided from.
        self._review_event_id = 0
        # The commit status announcing this review. Built here rather than per
        # call so a caller that catches a failure can still report it — see
        # `report_review_failure`.
        self._status = ReviewStatusReporter(provider, config, dry_run=dry_run)
        self._pr_info: PRInfo | None = None
        # Read by the PR-summary writer once `review_pr` returns: the whole
        # pull request's diff, whether this review's walkthrough covered all
        # of it (an incremental round's covers only the new commits), and
        # whether there was anything new to review at all.
        self.last_full_diff = ""
        self.last_walkthrough_covers_pr = False
        self.last_review_had_changes = True
        # Dependency release notes (mira.dependency_updates): the lookup for the
        # review in progress, and how it reads manifests when there is no
        # provider to ask — set by local review only when the repository opted in.
        self._dependency_updates_task: asyncio.Task | None = None
        # Callers of the symbols this review's diff changes (core/code_graph),
        # looked up alongside the walkthrough; cancelled with the review.
        self._blast_radius_task: asyncio.Task | None = None
        self.dependency_reader: Callable[[str, str], Awaitable[str | None]] | None = None
        # Reads `.mira/REVIEW.md` at the review's base. The local CLI sets a
        # git-backed one; a pull request review builds one over its provider.
        # Never pointed at the head: see mira.core.review_instructions.
        self.instructions_reader: InstructionReader | None = None
        self._instructions_task: asyncio.Task | None = None
        # The review's sandboxed workspace (mira.verify), when the repository
        # has verification configured. Built per review, closed when it ends.
        self._verify: VerifySession | None = None

    def _instruction_reader(self) -> InstructionReader | None:
        """Where `.mira/REVIEW.md` is read from for this review: always its base."""
        if self.instructions_reader is not None:
            return self.instructions_reader
        pr_info = getattr(self, "_pr_info", None)
        if pr_info is None or self.provider is None:
            return None
        return provider_reader(self.provider, pr_info)

    def _cap(
        self, comments: list[ReviewComment]
    ) -> tuple[list[ReviewComment], list[ReviewComment]]:
        """``(posted, overflow)`` under ``filter.max_comments``.

        Idempotent over its own output, so the review can cap once when the
        findings are final and again after dropping comments it cannot anchor:
        a slot freed there goes to the strongest overflowed finding.
        """
        exempt = Severity.from_str(self.config.review.cap_exempt_severity)
        return cap_comments(comments, self.config.filter.max_comments, exempt_severity=exempt)

    def _output_reserve(self) -> int:
        """Context left free for the answer when sizing a review prompt.

        Read from the client, not from the config file: the dashboard can
        raise the output budget above ``llm.max_tokens``, and a prompt sized
        against the file's value would then leave the model less room than
        it was promised. "Unlimited" (0) still needs room to answer in — the
        model's own output cap from the registry, held to a quarter of the
        context window so the diff is never squeezed out by it.
        """
        from mira.config import LLMConfig
        from mira.llm import registry

        config = getattr(self.llm, "config", None)
        if not isinstance(config, LLMConfig):
            config = self.config.llm
        if config.max_tokens:
            return config.max_tokens
        profile = getattr(self.llm, "profile", None)
        endpoint = str(profile.get("name") or "") if isinstance(profile, dict) else ""
        return min(
            registry.max_output_tokens(config.model, default=16384, endpoint=endpoint or None),
            self.config.llm.max_context_tokens // 4,
        )

    def _degraded_llm(self) -> LLMProviderProtocol:
        """The review model with thinking off, for a staged part's degraded read.

        A separate client built from the review client's own configuration,
        so nothing it does changes the thinking calls. `none` is what an
        OpenAI-compatible endpoint takes to switch thinking off (DeepSeek on
        OpenDesign honours nothing else); a provider that only knows a
        thinking budget (Bedrock) is asked with thinking `off`. With
        `review.degraded_reasoning_effort: inherit`, or a client with no
        configuration to copy (a test double), the review client itself.
        """
        if self._degraded_client is not None:
            return self._degraded_client
        client: LLMProviderProtocol = self.llm
        if self.config.review.degraded_reasoning_effort == "none":
            from mira.config import LLMConfig
            from mira.llm import create_llm
            from mira.llm.base import OpenAICompatibleProvider

            primary = self.llm
            providers = getattr(primary, "providers", None)
            if isinstance(providers, list) and providers:
                primary = providers[0]
            config = getattr(primary, "config", None)
            effort = config.reasoning_effort if isinstance(config, LLMConfig) else None
            if isinstance(config, LLMConfig) and effort and effort not in ("off", "none"):
                off = "none" if isinstance(primary, OpenAICompatibleProvider) else "off"
                try:
                    client = create_llm(
                        config.model_copy(update={"reasoning_effort": off, "fallbacks": []})
                    )
                except Exception as exc:  # noqa: BLE001 — the review client still reads it
                    logger.info("No thinking-off client for degraded reads: %s", exc)
                    client = self.llm
        self._degraded_client = client
        return client

    def _usage(self) -> dict[str, int | float]:
        """Tokens spent by every model this review called, not only the reviewer.

        The critique, the summary and the dependency pass run on the indexing
        client and the security pass on its own; counting the review client
        alone left all of them out of the dashboard's token figure. A client
        serving two purposes is counted once.
        """
        totals: dict[str, int | float] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            # The part of the prompt served from the provider's cache, and
            # what all of it is estimated to have cost (see llm.accounting).
            "cached_tokens": 0,
            "reasoning_tokens": 0,
            "cost_usd": 0.0,
            "credits": 0.0,
            "unpriced_calls": 0,
        }
        seen: set[int] = set()
        for client in (self.llm, self.indexing_llm, self.security_llm, self._degraded_client):
            if client is None or id(client) in seen:
                continue
            seen.add(id(client))
            usage = getattr(client, "usage", None)
            if not isinstance(usage, dict):
                continue
            for key in totals:
                value = usage.get(key, 0)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    totals[key] += value
        return totals

    async def report_review_failure(self, exc: BaseException) -> None:
        """Turn a review that raised into a status saying so. Never raises.

        Called by whoever caught the exception, because that is who knows the
        review stopped: the engine cannot report a failure it is being unwound
        by. Does nothing when the review had already published its result, when
        it never got as far as a pull request, or when the status is off — in
        each of those cases there is no pending status of Mira's left hanging.
        """
        await self._status.failed(self._pr_info, exc)

    @property
    def status_settled(self) -> bool:
        """Whether this review's terminal `mira/review` state reached the platform."""
        return self._status.settled

    def _record_verdict(self, pr_info: PRInfo, full_diff_text: str) -> None:
        """Remember what was decided, and on which diff, for the review queue.

        A later push whose diff against the base has the same patch id — a
        rebase that moved nothing — gets this verdict carried over instead of
        a second review. Never raises: it is bookkeeping after the fact.
        """
        status = self._status.last_status
        if self.dry_run or status is None or not pr_info.head_sha:
            return
        # An incremental round with nothing new to read decided nothing about
        # the pull request; it must not replace the verdict that did.
        if not self.last_review_had_changes:
            return
        try:
            from mira.core.patch_id import diff_patch_id
            from mira.dashboard.api import _app_db
            from mira.dashboard.db import PRReviewVerdict

            _app_db.set_pr_review_verdict(
                PRReviewVerdict(
                    owner=pr_info.owner,
                    repo=pr_info.repo,
                    pr_number=pr_info.number,
                    platform=pr_info.platform,
                    head_sha=pr_info.head_sha,
                    patch_id=diff_patch_id(full_diff_text),
                    state=status.state,
                    title=status.title,
                    summary=status.summary,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed to record the review verdict: %s", exc)

    async def _submit_verdict(self, pr_info: PRInfo, result: ReviewResult) -> None:
        """Submit an approve / request-changes review event, when opted in."""
        if self.provider is None or self.config.review.verdict.mode == "off":
            return

        try:
            human_states = await self.provider.get_review_states(pr_info)
        except Exception as exc:
            # Providers raise rather than reporting "{}" here, because an empty
            # mapping reads as "nobody objected". Not knowing is a reason to
            # stay quiet, which is the same thing this method does with every
            # other doubt.
            logger.warning("Skipping the verdict on %s — review states: %s", pr_info.url, exc)
            return
        verdict = decide_verdict(
            result,
            self.config,
            pr_info,
            self.bot_name,
            human_states=human_states,
        )
        if verdict is None:
            return

        if self.dry_run:
            logger.info(
                "Dry run: would submit %s on %s (%s)", verdict.event, pr_info.url, verdict.reason
            )
            return

        submitted = await self.provider.submit_verdict(pr_info, verdict.event, verdict.body)
        logger.info(
            "Verdict %s on %s: %s (%s)",
            verdict.event,
            pr_info.url,
            "submitted" if submitted else "refused by platform",
            verdict.reason,
        )

    async def _post_placeholder_comment(self, pr_info: PRInfo) -> int | None:
        """Post an immediate 'Reviewing this PR...' comment and return its ID.

        Uses the walkthrough marker so subsequent updates can swap in the
        real walkthrough + review stats in place.
        """
        if not self.provider:
            return None
        placeholder = f"{WALKTHROUGH_MARKER}\n## Mira PR Walkthrough\n\n*🔍 Reviewing this PR…*\n"
        existing_id = await self.provider.find_bot_comment(pr_info, WALKTHROUGH_MARKER)
        if existing_id is not None:
            await self.provider.update_comment(pr_info, existing_id, placeholder)
            return existing_id
        await self.provider.post_comment(pr_info, placeholder)
        return await self.provider.find_bot_comment(pr_info, WALKTHROUGH_MARKER)

    @staticmethod
    def _format_failure_notice(exc: BaseException) -> str:
        """Format a user-safe failure notice without model names or internal errors.

        The trace id is the one detail here that is not about the error: it is
        the handle for the full story. The safe message is deliberately thin —
        it goes on a public pull request, so it names no model and carries no
        internal error — and without a pointer, "LLM tool-call failed" is where
        the investigation stops. With one, it is a filter on the Logs page that
        returns every line the review emitted, including the ones the safe
        message had to leave out.
        """
        message = exc.safe_message if isinstance(exc, MiraError) else type(exc).__name__
        parts = [
            "The code review failed to complete due to an unexpected error.\n",
            "**Stage:** Code review",
            f"**Error type:** `{type(exc).__name__}`",
            f"**Message:** {message}",
        ]
        trace_id = current_trace_id()
        if trace_id:
            parts.append(
                f"**Trace ID:** `{trace_id}` — search this on the Logs page of "
                f"your Mira dashboard for the full diagnostics."
            )
        return "\n".join(parts)

    async def _detect_overlaps_safe(
        self,
        pr_info: PRInfo,
        diff_text: str,
    ) -> list[OverlapFinding]:
        """Detect other open PRs stepping on this one. Best-effort; never raises.

        Also caches this PR's change fingerprint so later reviews of *other*
        PRs can compare against it without re-fetching its files. Runs in
        parallel with the main review (see review_pr).
        """
        if not self.config.review.overlap.enabled or self.dry_run:
            return []
        provider = self.provider
        if provider is None or not hasattr(provider, "list_open_prs"):
            return []
        try:
            from mira.core.overlap import detect_overlaps

            patch = parse_diff(diff_text)
            filtered = filter_files(patch.files, self.config.filter)
            current_paths = sorted({f.path for f in filtered})
            if not current_paths:
                return []

            store = IndexStore.open(pr_info.owner, pr_info.repo, platform=pr_info.platform)
            try:
                symbols: set[str] = set()
                for path in current_paths:
                    summary = store.get_summary(path)
                    if summary:
                        symbols.update(s.name for s in summary.symbols)
                current_fp = PRFingerprint(
                    pr_number=pr_info.number,
                    head_sha=pr_info.head_sha,
                    title=pr_info.title,
                    body=pr_info.description,
                    paths=current_paths,
                    symbols=sorted(symbols),
                )
                store.upsert_pr_fingerprint(current_fp)
                cached = {
                    fp.pr_number: fp
                    for fp in store.list_pr_fingerprints()
                    if fp.pr_number != pr_info.number
                }

                cfg = self.config.review.overlap
                candidates = await provider.list_open_prs(
                    pr_info.owner, pr_info.repo, limit=cfg.max_candidates
                )
                bot = (self.bot_name or "").removesuffix("[bot]").lower()
                candidates = [
                    c
                    for c in candidates
                    if c.number != pr_info.number
                    and not c.draft
                    and c.author.removesuffix("[bot]").lower() != bot
                ]
                if not candidates:
                    return []

                return await detect_overlaps(
                    provider=provider,
                    llm=self.llm,
                    config=self.config,
                    pr_info=pr_info,
                    current=current_fp,
                    cached=cached,
                    candidates=candidates,
                    save_fp=store.upsert_pr_fingerprint,
                )
            finally:
                store.close()
        except Exception as exc:
            logger.warning("Overlap detection failed, continuing: %s", exc)
            return []

    def _reset_exposures(self) -> None:
        """Drop the previous review's rule snapshot.

        A ReviewEngine is reused across reviews. If retrieval fails or a later
        review returns early, a stale snapshot would be recorded against the
        wrong PR -- and the evaluation key is built from the *new* review's
        identity, so it would look entirely legitimate.
        """
        self._exposed_rules = []
        self._review_scope = ReviewScope()

    async def review_pr(self, pr_url: str) -> ReviewResult:
        """Full pipeline: fetch PR -> review -> post results.

        A thin wrapper that opens a log context, so every line this review
        emits — including the ones from the LLM client and the providers, which
        know nothing about pull requests — carries the same trace id. The id is
        printed on the failure notice, which is what turns "Review failed" on a
        pull request into one filter on the dashboard's Logs page rather than a
        timestamp hunt through the output of every review running at once.
        """
        # Background work for the endpoint's concurrency limit: a chat reply
        # arriving mid-review keeps the slots reviews leave free.
        with log_context() as trace_id, concurrency.background_lane():
            logger.info("Review starting for %s (trace %s)", pr_url, trace_id)
            started = time.monotonic()
            result = await self._review_pr_traced(pr_url)
            # Inside the trace, so it closes the story `mira_get_trace` tells;
            # logged by the caller, it carried no trace id at all.
            logger.info(
                "Review complete for %s (trace %s): %d comment(s), %d tokens "
                "(%d cached), ~$%.4f, %.1fs",
                pr_url,
                trace_id,
                len(result.comments),
                result.token_usage.get("total_tokens", 0),
                result.token_usage.get("cached_tokens", 0),
                result.token_usage.get("cost_usd", 0.0),
                time.monotonic() - started,
            )
            return result

    async def _review_pr_traced(self, pr_url: str) -> ReviewResult:
        """Fetch PR -> review -> post results.

        Runs thread resolution and diff fetching in parallel to reduce latency.
        """
        self._reset_exposures()
        import asyncio as _asyncio
        import time as _time

        _review_start = _time.monotonic()

        if not self.provider:
            raise RuntimeError("A provider is required for PR review")

        # A fresh review: forget whether the *last* one settled its status, or
        # this one's failure would be dropped as already reported — and, until
        # `get_pr_info` returns, reported against the previous pull request.
        self._pr_info = None
        self._status.reset()

        pr_info = await self.provider.get_pr_info(pr_url)
        self._pr_info = pr_info
        # Now that the pull request is known, name it on every subsequent line.
        # The outer log_context still owns the reset, so this cannot leak into
        # whatever runs next.
        set_log_target(repo=f"{pr_info.owner}/{pr_info.repo}", pr_number=pr_info.number)

        # Say that the review is running before anything slow starts. Until the
        # first comment lands there is nothing on the pull request to say Mira
        # is here at all, and "no status" and "nothing to flag" look identical.
        await self._status.start(pr_info)

        async def _resolve_threads() -> tuple[
            int, int, list[UnresolvedThread], list[ThreadDecision]
        ]:
            # When auto-resolve is off we skip the thread-resolution path
            # entirely — no fetch, no verify, no resolve. Round detection is
            # unaffected; it runs off the separate get_all_bot_threads call below.
            if not self.bot_name or not self.config.review.auto_resolve_conversations:
                return 0, 0, [], []
            try:
                assert self.provider is not None
                return await resolve_verified_threads(
                    self.provider, self.llm, pr_info, self.bot_name, self.dry_run
                )
            except Exception as exc:
                logger.warning("Thread resolution failed, continuing: %s", exc)
                return 0, 0, [], []

        async def _all_bot_threads() -> list | None:
            # Round detection: any thread of Mira's on the pull request means
            # this is a follow-up pass. None when the platform would not say.
            if not self.bot_name or self.provider is None:
                return []
            try:
                return await self.provider.get_all_bot_threads(pr_info, self.bot_name)
            except Exception as exc:
                logger.warning("Failed to compute review round: %s", exc)
                return None

        # Thread verification is an LLM call. It used to hold the review until
        # it answered; now it runs alongside the diff fetch, the snapshot and
        # the context build, and the review waits for it only where it needs
        # the answer — right before the review prompt is written.
        thread_task = _asyncio.create_task(accounting.staged("threads", _resolve_threads()))
        try:
            diff_text, all_bot_threads = await _asyncio.gather(
                self.provider.get_pr_diff(pr_info),
                _all_bot_threads(),
            )
        except BaseException:
            thread_task.cancel()
            raise

        _lines_changed = sum(
            1 for line in diff_text.splitlines() if line.startswith("+") or line.startswith("-")
        )

        async def _placeholder() -> int | None:
            if self.dry_run:
                return None
            try:
                return await self._post_placeholder_comment(pr_info)
            except Exception as exc:
                logger.warning("Failed to post walkthrough placeholder: %s", exc)
                return None

        # Posted while the incremental diff and the conventions are read; it
        # only has to be there before the walkthrough is.
        placeholder_task = _asyncio.create_task(_placeholder())
        placeholder_id: int | None = None

        _walkthrough_result: list[WalkthroughResult | None] = [None]

        async def _on_walkthrough_ready(wt: WalkthroughResult | None) -> None:
            if self.dry_run or wt is None or placeholder_id is None:
                return
            try:
                markdown = wt.to_markdown(
                    bot_name=self.bot_name or "miracodeai",
                    in_progress=True,
                )
                await self.provider.update_comment(pr_info, placeholder_id, markdown)
                _walkthrough_result[0] = wt
            except Exception as exc:
                logger.warning("Failed to post in-progress walkthrough: %s", exc)

        # Round 2+ raises the comment threshold so we converge instead of
        # dripping new findings on every push. review-rest is a continuation of
        # round 1 onto never-reviewed files, so it stays round 1 (full
        # thresholds, full diff) even though the first pass left threads behind.
        # A requested full review stays round 1 for the same reason, which is
        # also what keeps it off the incremental (compare) diff below.
        review_round = 1
        is_review_rest = getattr(self, "_review_only_paths", None) is not None
        resolved_thread_dicts: list[dict] = []
        if all_bot_threads:
            if not is_review_rest and not self.full_review:
                review_round = 2
            resolved_thread_dicts = [
                {
                    "path": t.path,
                    "line": t.line,
                    "description": short_thread_description(t.body),
                }
                for t in all_bot_threads
                if t.is_resolved
            ]

        async def _threads_for_review() -> tuple[list[UnresolvedThread], list[dict]]:
            """The open threads, and the settled ones, once verification has answered.

            The thread list above was read while verification was still
            running, so a thread it has just found fixed reads as open there.
            It is counted among the settled ones here, where the review sees it.
            """
            _checked, _resolved, unresolved, decisions = await _asyncio.shield(thread_task)
            fixed = {d.thread_id for d in decisions if d.fixed}
            settled = list(resolved_thread_dicts)
            settled.extend(
                {
                    "path": t.path,
                    "line": t.line,
                    "description": short_thread_description(t.body),
                }
                for t in all_bot_threads or []
                if t.thread_id in fixed and not t.is_resolved
            )
            return unresolved, settled

        # Round 2+ uses incremental diff to avoid re-flagging untouched files.
        # Overlap detection keeps the full diff — its fingerprint must cover the
        # whole PR, not just the latest commits.
        full_diff_text = diff_text
        last_sha = ""
        reviewed_patches: dict[str, str] = {}
        if pr_info.head_sha and not is_review_rest and not self.full_review:
            try:
                from mira.dashboard.api import _app_db

                recorded_sha = _app_db.get_last_reviewed_sha(
                    pr_info.owner,
                    pr_info.repo,
                    pr_info.number,
                    platform=pr_info.platform,
                )
                last_sha = recorded_sha if isinstance(recorded_sha, str) else ""
                recorded = _app_db.get_reviewed_patches(
                    pr_info.owner,
                    pr_info.repo,
                    pr_info.number,
                    platform=pr_info.platform,
                )
                reviewed_patches = recorded if isinstance(recorded, dict) else {}
            except Exception as exc:
                logger.debug("Could not read the last review of this PR: %s", exc)
        if review_round == 1 and last_sha and last_sha != pr_info.head_sha:
            # A review is on record for an earlier head. Bot threads were the
            # only sign of a follow-up before, so a pull request Mira found
            # clean was reviewed in full again on every push.
            review_round = 2
        # Files whose own change is what the last review read (same patch id):
        # nothing in them to review again, however the branch got here.
        changed_paths: set[str] | None = None
        if reviewed_patches:
            current_patches = file_patch_ids(full_diff_text)
            changed_paths = {
                p for p, pid in current_patches.items() if reviewed_patches.get(p) != pid
            }
        if review_round >= 2 and pr_info.head_sha:
            try:
                if last_sha and last_sha != pr_info.head_sha:
                    try:
                        incremental = await self.provider.get_compare_diff(
                            pr_info,
                            last_sha,
                            pr_info.head_sha,
                        )
                    except Exception as exc:
                        if changed_paths is None:
                            raise
                        # The last reviewed commit is gone (a force-push) or
                        # the compare failed: the files whose patch moved are
                        # still known, so review those rather than everything.
                        logger.info(
                            "Round %d: compare from %s failed (%s); reviewing the %d file(s) "
                            "whose change moved since the last review",
                            review_round,
                            last_sha[:8],
                            exc,
                            len(changed_paths),
                        )
                        incremental = full_diff_text
                    if incremental.strip() and changed_paths is not None:
                        narrowed = _restrict_diff_to_paths(incremental, changed_paths)
                        if len(narrowed) != len(incremental):
                            logger.info(
                                "Round %d: %d file(s) changed since the last review by patch id; "
                                "kept those of the compare diff (%d -> %d chars)",
                                review_round,
                                len(changed_paths),
                                len(incremental),
                                len(narrowed),
                            )
                        incremental = narrowed
                    if incremental.strip():
                        # A merge commit's compare diff includes everything the
                        # base branch brought in — not this PR's code. Review
                        # only the files the PR itself changes.
                        pr_paths = {f.path for f in parse_diff(full_diff_text).files}
                        restricted = _restrict_diff_to_paths(incremental, pr_paths)
                        if len(restricted) != len(incremental):
                            logger.info(
                                "Round %d: restricted incremental to PR files (%d -> %d chars)",
                                review_round,
                                len(incremental),
                                len(restricted),
                            )
                        incremental = restricted
                    if incremental.strip():
                        logger.info(
                            "Round %d incremental diff %s..%s on PR %s (was %d chars, now %d)",
                            review_round,
                            last_sha[:8],
                            pr_info.head_sha[:8],
                            pr_info.url,
                            len(diff_text),
                            len(incremental),
                        )
                        diff_text = incremental
                    else:
                        logger.info(
                            "Round %d: no new commits since %s on PR %s (or none that change "
                            "the PR's own diff), skipping review",
                            review_round,
                            last_sha[:8],
                            pr_info.url,
                        )
                        diff_text = ""
            except Exception as exc:
                logger.warning(
                    "Incremental diff fetch failed, falling back to full diff: %s",
                    exc,
                )

        team_conventions = ""
        try:
            from mira.dashboard.api import _app_db

            repo_record = _app_db.get_repo(pr_info.owner, pr_info.repo)
            if repo_record and repo_record.conventions:
                team_conventions = repo_record.conventions
        except Exception:
            pass

        # Cross-PR overlap detection runs alongside the main review — it only
        # needs the diff + GitHub, not the review output. Skipped when the
        # review itself is skipped (empty incremental diff): findings only
        # surface in the walkthrough, which won't be posted.
        overlap_task = None
        if diff_text.strip():
            overlap_task = _asyncio.create_task(self._detect_overlaps_safe(pr_info, full_diff_text))

        try:
            placeholder_id = await placeholder_task
        except BaseException:
            thread_task.cancel()
            raise

        # An incremental comparison must not hide holes in the full PR.
        if isinstance(full_diff_text, PartialDiff) and diff_text is not full_diff_text:
            diff_text = PartialDiff(diff_text, full_diff_text.omitted)
        self.last_full_diff = full_diff_text
        self.last_walkthrough_covers_pr = diff_text == full_diff_text and not is_review_rest
        self.last_review_had_changes = bool(diff_text.strip())

        try:
            result = await self._review_diff_internal(
                diff_text,
                pr_title=pr_info.title,
                # Mira's own summary section is not the author's intent.
                pr_description=strip_summary_section(pr_info.description),
                on_walkthrough_ready=_on_walkthrough_ready,
                review_round=review_round,
                resolved_threads=resolved_thread_dicts or None,
                team_conventions=team_conventions,
                threads_source=_threads_for_review,
            )
            threads_checked, llm_resolved, unresolved_threads, thread_decisions = await thread_task
        except BaseException as exc:
            if isinstance(exc, Exception):
                # Verification resolves threads on the platform; let a review
                # that failed for its own reasons still finish that.
                with contextlib.suppress(Exception):
                    await thread_task
            else:
                thread_task.cancel()
            # Log the full traceback here, once, at the point the review gives
            # up. Callers re-raise or swallow this at their own level, so
            # without it the captured trail ends on the last warning some inner
            # retry loop happened to emit — and the one thing the person
            # reading the failure notice needs is the stack that produced it.
            if isinstance(exc, Exception):
                logger.exception(
                    "Review failed for %s (trace %s): %s: %s",
                    pr_info.url,
                    current_trace_id(),
                    type(exc).__name__,
                    exc,
                )
            else:
                # Cancellation and shutdown are not review failures, and
                # logging them with a traceback teaches whoever reads this page
                # to skip the entries that are.
                logger.warning(
                    "Review for %s was interrupted (trace %s): %s",
                    pr_info.url,
                    current_trace_id(),
                    type(exc).__name__,
                )
            if overlap_task is not None:
                overlap_task.cancel()

            # Await the in-progress walkthrough notification BEFORE updating the
            # comment. If the walkthrough LLM call resolved but the callback
            # hasn't run yet, this lets it post the in-progress content and
            # store the result so we can re-render it below. If it fails or
            # times out, we suppress and fall back to the bare failure notice.
            notify_task = getattr(self, "_walkthrough_notify_task", None)
            if notify_task is not None:
                with contextlib.suppress(Exception):
                    await notify_task
                self._walkthrough_notify_task = None

            # Update placeholder so the user knows the review failed.
            # If the walkthrough already landed, re-render it without the
            # in-progress banner and append the failure notice — preserves
            # walkthrough content while removing the stuck "in progress" state.
            if placeholder_id is not None:
                try:
                    wt = _walkthrough_result[0]
                    if wt is not None:
                        failure_body = wt.to_markdown(
                            bot_name=self.bot_name or "miracodeai",
                            in_progress=False,
                            failure_notice=self._format_failure_notice(exc),
                        )
                    else:
                        failure_body = (
                            f"{WALKTHROUGH_MARKER}\n"
                            "## Mira PR Walkthrough\n\n"
                            "---\n\n"
                            "<details>\n"
                            "<summary><b>❌ Review failed</b> — click for details</summary>\n\n"
                            f"{self._format_failure_notice(exc)}\n\n"
                            "</details>\n"
                        )
                    await self.provider.update_comment(pr_info, placeholder_id, failure_body)
                except Exception as comment_exc:
                    logger.warning(
                        "Failed to update placeholder on review failure: %s", comment_exc
                    )

            raise

        # The final walkthrough must land after the in-progress one, or it gets
        # overwritten on fast PRs and stays stuck on "in progress".
        notify_task = getattr(self, "_walkthrough_notify_task", None)
        if notify_task is not None:
            with contextlib.suppress(Exception):
                await notify_task

        overlaps: list[OverlapFinding] = []
        if overlap_task is not None:
            with contextlib.suppress(Exception):
                overlaps = await overlap_task

        # Inline comments must anchor to lines in the PR's diff vs base, or
        # GitHub 422s them at posting time and the key-issues table ends up
        # naming findings with no inline attached. Drop them here and re-sync.
        if result.all_findings:
            # Overflowed findings too: they are listed with links, and a slot an
            # unanchorable comment frees goes back to the strongest of them.
            kept, unanchorable = _drop_unanchorable_comments(
                result.all_findings, _diff_line_map(full_diff_text)
            )
            if unanchorable:
                logger.info(
                    "Dropped %d comment(s) outside the PR diff: %s",
                    len(unanchorable),
                    ", ".join(f"{c.path}:{c.line}" for c in unanchorable),
                )
                result.comments, result.overflow_comments = self._cap(kept)
                if result.key_issues:
                    result.key_issues = _drop_orphan_key_issues(result.key_issues, result.comments)

        if result.walkthrough:
            _clamp_confidence_to_findings(result.walkthrough, result.all_findings)
            if self.dry_run:
                logger.info("Dry run: skipping walkthrough comment posting")
            else:
                try:
                    stats = build_review_stats(result.comments)

                    cross_repo_blast: list[dict] | None = None
                    if self.config.review.blast_radius:
                        try:
                            from mira.index.relationships import RelationshipStore

                            rs = RelationshipStore()
                            full_name = f"{pr_info.owner}/{pr_info.repo}"
                            edges = rs.resolve_edges()
                            dependents = [
                                {
                                    "repo": e.source_repo,
                                    "files": [{"kind": r.kind, "target": r.target} for r in e.refs],
                                }
                                for e in edges
                                if e.target_repo == full_name
                            ]
                            rs.close()

                            # Privacy: a public repo's review is world-readable,
                            # so it must not name dependents that aren't known
                            # public. Filter unless the reviewed repo is *known*
                            # private; keep only dependents known public. Unknown
                            # visibility (NULL) is treated as private — safe until
                            # a sync records the real value.
                            from mira.dashboard.api import _app_db

                            def _dep_private(name: str) -> bool | None:
                                parts = name.split("/", 1)
                                rec = _app_db.get_repo(*parts) if len(parts) == 2 else None
                                return rec.private if rec else None

                            reviewed = _app_db.get_repo(pr_info.owner, pr_info.repo)
                            kept = filter_blast_radius_for_visibility(
                                dependents,
                                reviewed.private if reviewed else None,
                                _dep_private,
                            )
                            if len(kept) != len(dependents):
                                logger.info(
                                    "Blast radius: hid %d dependent(s) not known-public from %s",
                                    len(dependents) - len(kept),
                                    full_name,
                                )
                            dependents = kept

                            if dependents:
                                cross_repo_blast = dependents
                        except Exception:
                            pass

                    import os as _os

                    markdown = result.walkthrough.to_markdown(
                        bot_name=self.bot_name,
                        review_stats=stats,
                        existing_issues=len(unresolved_threads),
                        blast_radius=cross_repo_blast,
                        reviewed_files=result.reviewed_files,
                        total_comments=len(result.comments),
                        key_issues=result.key_issues or None,
                        skipped_paths=result.skipped_paths or None,
                        total_paths=result.total_paths or None,
                        index_was_empty=getattr(self, "_index_was_empty", False),
                        dashboard_url=_os.environ.get("MIRA_DASHBOARD_URL", ""),
                        overlaps=overlaps or None,
                        overflow=(
                            result.overflow_comments
                            if self.config.review.list_overflow_findings
                            else None
                        ),
                        overflow_limit=self.config.filter.max_comments,
                        pr_url=pr_info.url,
                        head_sha=pr_info.head_sha,
                        changed_instruction_files=result.changed_instruction_files or None,
                    )
                    comment_id = placeholder_id
                    if comment_id is None:
                        comment_id = await self.provider.find_bot_comment(
                            pr_info, WALKTHROUGH_MARKER
                        )
                    if comment_id is not None:
                        await self.provider.update_comment(pr_info, comment_id, markdown)
                    else:
                        await self.provider.post_comment(pr_info, markdown)
                except Exception as exc:
                    logger.warning("Failed to post walkthrough comment: %s", exc)
        elif placeholder_id is not None:
            # No walkthrough (all files excluded, empty diff, or generation
            # failed) — finalize the placeholder so it doesn't sit on
            # "Reviewing this PR…" forever.
            reason = result.skipped_reason or "Walkthrough was not generated."
            markdown = f"{WALKTHROUGH_MARKER}\n## Mira PR Walkthrough\n\n*{reason}*\n"
            try:
                await self.provider.update_comment(pr_info, placeholder_id, markdown)
            except Exception as exc:
                logger.warning("Failed to finalize walkthrough placeholder: %s", exc)

        logger.info(
            "Thread resolution for PR %s: checked %d, resolved %d",
            pr_info.url,
            threads_checked,
            llm_resolved,
        )

        posted_comment_ids: list[int] = []
        if result.all_findings:
            if self.dry_run:
                logger.info(
                    "Dry run: would post %d comment(s) on PR %s",
                    len(result.comments),
                    pr_info.url,
                )
            else:
                # Persist every finding before the network call. This makes a
                # posted comment impossible to exist without a durable local
                # identity and lets the hidden marker survive webhook retries.
                # Grouped and overflowed findings are persisted too: they are
                # not posted as comments of their own, but they are findings.
                finding_store = IndexStore.open(
                    pr_info.owner, pr_info.repo, platform=pr_info.platform
                )
                try:
                    prompt_model = self.config.llm.review_model or self.config.llm.model
                    for record in _finding_records(pr_info, result, prompt_model=prompt_model):
                        finding_store.save_review_finding(record)
                finally:
                    finding_store.close()
            if result.comments and not self.dry_run:
                posted_comment_ids = (
                    await self.provider.post_review(pr_info, result, bot_name=self.bot_name) or []
                )
                finding_store = IndexStore.open(
                    pr_info.owner, pr_info.repo, platform=pr_info.platform
                )
                try:
                    for index, comment in enumerate(result.comments):
                        remote_id = (
                            posted_comment_ids[index] if index < len(posted_comment_ids) else 0
                        )
                        finding_store.update_review_finding_posted(
                            comment.finding_id,
                            platform_comment_id=remote_id,
                            platform_thread_id=comment.platform_thread_id,
                        )
                finally:
                    finding_store.close()
        else:
            logger.info("No code suggestions for PR %s", pr_info.url)

        # Turn the findings into a review event the merge box can read. Runs on
        # every pass — including the "nothing left to flag" pass, which posts no
        # comments at all and was previously silent. Never fatal: a verdict
        # failure must not discard the review that already landed.
        from mira.providers.formatting import parse_bot_comment_metadata

        result.open_prior_severities = [
            parse_bot_comment_metadata(thread.body or "")["severity"]
            for thread in unresolved_threads
        ]
        try:
            await self._submit_verdict(pr_info, result)
        except Exception as exc:
            logger.warning("Verdict submission failed for %s: %s", pr_info.url, exc)

        # Settle the status as soon as the review itself is out, and before the
        # checks, the gate and triage run: those publish their own contexts and
        # carry their own failures, and a review that finished should not read
        # as still running while something downstream of it works.
        await self._status.finish(pr_info, result)
        self._record_verdict(pr_info, full_diff_text)

        result.thread_decisions = thread_decisions

        try:
            import json as _json

            from mira.models import Severity

            store = IndexStore.open(pr_info.owner, pr_info.repo, platform=pr_info.platform)
            # Severity counts are of findings, overflow included; the number
            # of comments posted stays the number posted.
            findings = result.all_findings
            blocker_count = sum(1 for c in findings if c.severity == Severity.BLOCKER)
            warning_count = sum(1 for c in findings if c.severity == Severity.WARNING)
            suggestion_count = sum(
                1 for c in findings if c.severity in (Severity.SUGGESTION, Severity.NITPICK)
            )
            categories = ",".join(sorted({c.category for c in findings if c.category}))
            duration = int((_time.monotonic() - _review_start) * 1000)
            reviewed_paths_json = _json.dumps(result.reviewed_paths or [])
            review_event = store.record_review(
                pr_number=pr_info.number,
                pr_title=pr_info.title,
                pr_url=pr_info.url,
                comments_posted=len(result.comments),
                blockers=blocker_count,
                warnings=warning_count,
                suggestions=suggestion_count,
                files_reviewed=result.reviewed_files,
                lines_changed=_lines_changed,
                tokens_used=int(result.token_usage.get("total_tokens", 0)),
                # Cost per review: what the ledger records call by call,
                # summed for this one (cache hits included, estimated cost).
                prompt_tokens=int(result.token_usage.get("prompt_tokens", 0)),
                cached_tokens=int(result.token_usage.get("cached_tokens", 0)),
                completion_tokens=int(result.token_usage.get("completion_tokens", 0)),
                cost_usd=float(result.token_usage.get("cost_usd", 0.0)),
                duration_ms=duration,
                categories=categories,
                author=pr_info.author,
                author_avatar_url=pr_info.author_avatar_url,
                reviewed_paths=reviewed_paths_json,
            )
            # Persist each comment Mira posted so the dashboard can show the
            # actual review conversation, not just aggregate counts.
            store.add_review_comments(
                review_event.id,
                pr_info.number,
                pr_info.url,
                [
                    {
                        "path": c.path,
                        "line": c.line,
                        "severity": c.severity.value
                        if hasattr(c.severity, "value")
                        else str(c.severity),
                        "category": c.category,
                        "title": c.title,
                        "body": c.body,
                        "github_comment_id": posted_comment_ids[i]
                        if i < len(posted_comment_ids)
                        else 0,
                    }
                    for i, c in enumerate(result.comments)
                ],
            )
            store.link_review_findings(
                [
                    member.finding_id
                    for comment in findings
                    for member in (comment, *comment.occurrences)
                    if member.finding_id
                ],
                review_event.id,
            )
            self._review_event_id = review_event.id
            # Phase 3: record which rules were in front of this review and what
            # they decided. Runs last and never raises, so analytics cannot
            # affect a review that has already been published.
            if self.config.learning.evaluation_analytics and self._exposed_rules:
                record_review_exposures(
                    store,
                    self._exposed_rules,
                    platform=pr_info.platform,
                    owner=pr_info.owner,
                    repo=pr_info.repo,
                    pr_number=pr_info.number,
                    pr_author=pr_info.author,
                    head_sha=pr_info.head_sha,
                    findings=result.comments,
                    review_id=review_event.id,
                    scope=self._review_scope,
                )
            store.close()

            # Merge with any prior progress for this PR so @miracodeai review-rest
            # can target only the still-unreviewed paths.
            try:
                from mira.dashboard.api import _app_db
                from mira.dashboard.db import PRReviewProgress

                prior = _app_db.get_pr_review_progress(
                    pr_info.owner,
                    pr_info.repo,
                    pr_info.number,
                    platform=pr_info.platform,
                )
                prior_reviewed = set(prior.reviewed_paths) if prior else set()
                prior_skipped = set(prior.skipped_paths) if prior else set()
                new_reviewed = prior_reviewed | set(result.reviewed_paths)
                new_skipped = (prior_skipped | set(result.skipped_paths)) - new_reviewed
                _app_db.upsert_pr_review_progress(
                    PRReviewProgress(
                        owner=pr_info.owner,
                        repo=pr_info.repo,
                        pr_number=pr_info.number,
                        total_paths=result.total_paths or list(new_reviewed | new_skipped),
                        reviewed_paths=sorted(new_reviewed),
                        skipped_paths=sorted(new_skipped),
                        chunk_index=(prior.chunk_index + 1) if prior else 1,
                    ),
                    platform=pr_info.platform,
                )
            except Exception as progress_err:
                logger.debug("Failed to persist review progress: %s", progress_err)
        except Exception as exc:
            logger.debug("Failed to record review event: %s", exc)

        # Anchor the SHA even on zero-finding rounds; without it round 2 has
        # nothing to compare against and falls back to a full review.
        if pr_info.head_sha:
            try:
                from mira.dashboard.api import _app_db

                _app_db.set_last_reviewed_sha(
                    pr_info.owner,
                    pr_info.repo,
                    pr_info.number,
                    pr_info.head_sha,
                    platform=pr_info.platform,
                )
                _app_db.set_reviewed_patches(
                    pr_info.owner,
                    pr_info.repo,
                    pr_info.number,
                    _patches_read(full_diff_text, reviewed_patches, result),
                    platform=pr_info.platform,
                )
            except Exception as exc:
                logger.debug("Failed to record last reviewed SHA: %s", exc)

        # Phase 6: pre-merge checks. Before the gate, deliberately: the gate
        # reads the newest check run for this head commit, and a gate that ran
        # first would score the pull request against the previous push's answer
        # or against no answer at all.
        await self._run_pre_merge_checks(pr_info, full_diff_text)

        # Phase 4: the merge gate. Runs last, after the review has been posted
        # and recorded, and never raises — a gate failure must not discard a
        # review that already landed, and an unfinished gate never approves.
        # `full_diff_text`, never `diff_text`: round 2+ rebinds the latter to
        # the incremental diff, and a gate that only saw the newest commits
        # would stop vetoing a protected path touched two pushes ago.
        await self._run_merge_gate(pr_info, result, full_diff_text)

        # Phase 7C: reviewer triage. Last, and deliberately after the gate:
        # nothing reads its output, so nothing should wait for it. A suggestion
        # that arrives a second after the review is still a suggestion; a gate
        # decision that waited on one would be a gate that depends on a
        # ranking.
        await self._run_reviewer_triage(pr_info, full_diff_text)

        return result

    async def _run_pre_merge_checks(self, pr_info: PRInfo, full_diff_text: str) -> None:
        """Run the pre-merge checks for this pull request.

        The diff is already in hand, so it is handed over rather than fetched
        again — on the Orange Pi profile a second diff fetch per review is a
        cost with nothing to show for it.

        ``full_diff_text``, never the incremental one: a check that only saw
        the newest commits would stop objecting to a migration added two pushes
        ago, which is the same mistake the gate takes the full diff to avoid.

        Never raises. A check framework that failed must not discard a review
        that already landed, and a run that did not happen reports `not_run` —
        which the gate reads as "no evidence", not as a pass.
        """
        from mira.checks import service as checks_service
        from mira.checks.policy import resolve_policy as resolve_checks_policy

        if self.provider is None:
            return
        if not resolve_checks_policy(self.config.checks, pr_info.owner, pr_info.repo).active:
            return
        try:
            await checks_service.evaluate(
                self.provider,
                pr_info,
                config=self.config,
                signal=checks_service.ReviewSignal(
                    diff_text=full_diff_text or "",
                    review_id=self._review_event_id,
                ),
                # A dry-run review must not touch the platform at all, so the
                # checks still run and record but announce nothing.
                announce_result=not self.dry_run,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Pre-merge checks failed for %s: %s", pr_info.url, exc)

    async def _run_reviewer_triage(self, pr_info: PRInfo, full_diff_text: str) -> None:
        """Classify the change and suggest who might review it.

        The diff the review already has is handed over rather than fetched
        again, and it is the *full* one: a suggestion built from the newest
        commits alone would stop naming the person who owns the file the first
        push touched.

        Never raises, and never affects anything. Triage publishes no status,
        the merge gate does not read it, and a failure here leaves a completed
        review exactly as completed as it was.
        """
        from mira.triage import service as triage_service
        from mira.triage.policy import resolve_policy as resolve_triage_policy

        if self.provider is None:
            return
        if not resolve_triage_policy(self.config.triage, pr_info.owner, pr_info.repo).active:
            return
        try:
            await triage_service.evaluate(
                self.provider,
                pr_info,
                config=self.config,
                signal=triage_service.ReviewSignal(
                    diff_text=full_diff_text or "",
                    review_id=self._review_event_id,
                ),
                # A dry run must not touch the platform, so triage still runs
                # and records and announces nothing.
                announce_result=not self.dry_run,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Reviewer triage failed for %s: %s", pr_info.url, exc)

    async def _run_merge_gate(
        self, pr_info: PRInfo, result: ReviewResult, full_diff_text: str
    ) -> None:
        """Evaluate the risk gate for this pull request.

        The diff, the finding counts and the coverage are already in hand, so
        they are handed to the gate rather than re-fetched: on the Orange Pi
        profile the gate has to be effectively free next to the review that
        just ran.

        ``full_diff_text`` is the whole pull request, not the incremental diff a
        later round reviews. The review only needs to look at what changed since
        last time; the gate has to answer for the entire change.
        """
        from mira.gate import service as gate_service

        if self.provider is None:
            return
        if not resolve_policy(self.config.gate, pr_info.owner, pr_info.repo).active:
            return
        # The *unfiltered* diff, not `result.total_paths`. That list is what
        # Mira chose to review — deletions, binaries and excluded paths are
        # already gone from it — and whether a file was reviewed has nothing to
        # do with whether it is protected.
        #
        # `None` falls through to the provider, which is the right answer when
        # the diff is empty or unparseable: the gate then asks the platform
        # directly rather than deciding from a file list it knows is short.
        changes: list[FileChangeStat] | None = None
        try:
            changes = [
                FileChangeStat(
                    path=file.path,
                    added_lines=file.added_lines,
                    deleted_lines=file.deleted_lines,
                )
                for file in parse_diff(full_diff_text or "").files
            ] or None
        except Exception as exc:
            logger.info("Merge gate will re-fetch the file list for %s: %s", pr_info.url, exc)

        try:
            signal = gate_service.ReviewSignal(
                changes=changes,
                # A dry run never persists its findings, so the gate would
                # otherwise score this pass as though it had found nothing.
                open_blockers=sum(1 for c in result.comments if c.severity == Severity.BLOCKER),
                open_warnings=sum(1 for c in result.comments if c.severity == Severity.WARNING),
                open_security=sum(1 for c in result.comments if c.category == "security"),
                open_findings=len(result.comments),
                worst_severity=(
                    max(c.severity for c in result.comments).name.lower() if result.comments else ""
                ),
                review_complete=not result.skipped_paths,
                skipped_paths=list(result.skipped_paths),
                review_failed=result.skipped_reason or "",
                review_id=self._review_event_id,
            )
            await gate_service.evaluate(
                self.provider,
                pr_info,
                config=self.config,
                bot_name=self.bot_name,
                signal=signal,
                # A dry-run review must not touch the platform at all, so the
                # gate still evaluates and records but delivers nothing.
                deliver_side_effects=not self.dry_run,
            )
        except Exception as exc:
            logger.warning("Merge gate failed for %s: %s", pr_info.url, exc)

    def _start_blast_radius(
        self, files: list[FileDiff], source: SnapshotSourceFetcher | None, graph: CodeGraph | None
    ) -> asyncio.Task | None:
        """Start looking up the callers of the symbols ``files`` change, or None.

        Runs alongside the walkthrough and the index reads; each part awaits it
        only when its prompt has room for the result. Never fails: a lookup
        that cannot finish hands back what it found, or nothing.
        """
        config = self.config.review.code_graph
        if graph is None or source is None or config.callers_tokens <= 0:
            return None
        pr_info = getattr(self, "_pr_info", None)

        async def _dependents(paths: list[str]) -> list[str]:
            # The index's import graph, for a review without the repository
            # snapshot: the files that import the changed ones are where
            # their callers are.
            if pr_info is None:
                return []

            def _read() -> list[str]:
                store = IndexStore.open(pr_info.owner, pr_info.repo, platform=pr_info.platform)
                try:
                    return [dep for path in paths for dep in store.get_dependents(path)]
                finally:
                    store.close()

            return await asyncio.to_thread(_read)

        async def _run() -> BlastRadius:
            try:
                tree = await source.tree()
            except Exception:  # noqa: BLE001 — candidates come from the snapshot then
                tree = []
            lookup = build_blast_radius(
                files,
                source,
                repo_tree=tree or None,
                dependents=_dependents,
                graph=graph,
                max_symbols=config.max_symbols,
                max_callers=config.max_callers,
                max_files=config.max_files,
                max_file_bytes=config.max_file_kb * 1024,
                max_total_bytes=config.max_total_mb * 1024 * 1024,
                time_budget=config.time_budget_seconds,
            )
            # The budget bounds the parsing; this bounds the reads before it,
            # so a slow platform API cannot hold every part's prompt.
            try:
                return await asyncio.wait_for(lookup, config.time_budget_seconds + 5)
            except TimeoutError:
                logger.info("Callers lookup ran out of time; reviewing without it")
                return BlastRadius(complete=False)

        return asyncio.create_task(_run())

    def _index_search(self) -> Callable[[str, int], list[IndexMatch]] | None:
        """Search over this repository's index for `grep_index`, or None when it has none.

        `_index_searchable` is set while the review context is built; a
        repository that has never been indexed has nothing to search, and the
        tool is then not offered at all.
        """
        pr_info = getattr(self, "_pr_info", None)
        if pr_info is None or not getattr(self, "_index_searchable", False):
            return None
        from mira.llm.agentic_tools import index_search_for

        return index_search_for(pr_info.owner, pr_info.repo, pr_info.platform)

    async def _license_findings(self, manifest_files: list, source_fetcher: Any) -> list:
        """Findings for added dependencies whose license breaks ``licenses``. Never raises.

        Runs only on a pull request (``source_fetcher`` is set only there), so
        ``mira local review`` keeps contacting nothing but the model. The index
        store caches registry answers across reviews.
        """
        cfg = self.config.licenses
        pr_info = getattr(self, "_pr_info", None)
        if not cfg.enabled or not manifest_files or source_fetcher is None or pr_info is None:
            return []
        from mira.licenses.review import check_manifest_licenses

        store = None
        try:
            store = IndexStore.open(pr_info.owner, pr_info.repo, platform=pr_info.platform)
        except Exception as exc:  # noqa: BLE001 - the check runs without a cache
            logger.debug("License cache unavailable: %s", exc)
        try:
            return await check_manifest_licenses(manifest_files, source_fetcher, cfg, store=store)
        finally:
            if store is not None:
                store.close()

    def _start_dependency_updates(self, files: list) -> asyncio.Task | None:
        """Start the release-notes lookup for this review's bumps, or None.

        Needs a way to read each manifest at both ends of the review: the
        platform provider on a pull request, or ``dependency_reader`` when the
        caller set one (local review does, only when the repository opted in).
        With neither — ``review_diff`` with no provider — it does not run.
        """
        cfg = self.config.review.dependency_updates
        if not cfg.enabled:
            return None
        from mira.dependency_updates import collect_dependency_updates, provider_reader
        from mira.dependency_updates.bumps import candidate_manifests

        if not candidate_manifests(files):
            return None
        reader = self.dependency_reader
        pr_info = getattr(self, "_pr_info", None)
        if reader is None and self.provider is not None and pr_info is not None:
            reader = provider_reader(self.provider, pr_info)
        if reader is None:
            return None
        return asyncio.create_task(
            collect_dependency_updates(
                files,
                reader,
                cfg,
                self.indexing_llm,
                osv_scan=self.config.review.osv_scan,
            )
        )

    async def _dependency_context(self, task: asyncio.Task | None) -> str:
        """The review prompt's dependency block, if the lookup is done in time.

        Waits at most ``context_wait_seconds`` past the rest of preparation; a
        lookup still running then is left to finish for the walkthrough.
        """
        if task is None:
            return ""
        wait = self.config.review.dependency_updates.context_wait_seconds
        done, _ = await asyncio.wait({task}, timeout=wait)
        if not done:
            logger.info("Dependency updates not ready; reviewing without release notes")
            return ""
        try:
            from mira.dependency_updates import review_context

            return review_context(task.result())
        except Exception as exc:
            logger.debug("Dependency update context unavailable: %s", exc)
            return ""

    async def review_diff(
        self,
        diff_text: str,
        *,
        repo_scope: PRInfo | None = None,
        title: str = "",
        description: str = "",
    ) -> ReviewResult:
        """Review a diff with no provider attached.

        ``repo_scope`` names the repository the diff belongs to. Retrieval is
        keyed by ``(platform, owner, repo)`` — indexed code context, learned
        rules and the repository's review context all resolve against it — so a
        caller that has a repository in hand passes it and gets the same
        retrieval the server would have done. Without it the review still runs,
        on the diff alone: that is the ``--stdin`` case, where a diff arrives
        with no repository to name.

        Nothing here is written back. The scope only opens the index for
        reading; recording a review, its findings and its rule exposures
        happens in :meth:`review_pr`, after a real pull request has been posted
        to.
        """
        self._pr_info = repo_scope
        # The whole diff is all there is here; verification reads it from this.
        self.last_full_diff = diff_text
        with concurrency.background_lane():
            return await self._review_diff_internal(
                diff_text, pr_title=title, pr_description=description
            )

    async def _review_diff_internal(
        self,
        diff_text: str,
        pr_title: str = "",
        pr_description: str = "",
        existing_comments: list[UnresolvedThread] | None = None,
        on_walkthrough_ready: Callable[[WalkthroughResult | None], Awaitable[None]] | None = None,
        review_round: int = 1,
        resolved_threads: list[dict] | None = None,
        team_conventions: str = "",
        threads_source: Callable[[], Awaitable[tuple[list[UnresolvedThread], list[dict]]]]
        | None = None,
    ) -> ReviewResult:
        """Core review pipeline.

        Runs walkthrough and review in parallel where possible.

        If ``on_walkthrough_ready`` is provided, it is invoked as a fire-and-
        forget task the moment the walkthrough LLM call resolves — allowing
        callers to post the walkthrough to GitHub well before chunked review
        completes. Exceptions in the callback are logged and swallowed.

        ``threads_source``, when given, supplies the open and settled threads
        late: it is awaited only when the review prompt is about to be
        written, so whatever produces them (thread verification, an LLM call)
        runs alongside everything before that point. Its answer replaces
        ``existing_comments`` and ``resolved_threads``.
        """
        try:
            result = await self._review_diff_body(
                diff_text,
                pr_title=pr_title,
                pr_description=pr_description,
                existing_comments=existing_comments,
                on_walkthrough_ready=on_walkthrough_ready,
                review_round=review_round,
                resolved_threads=resolved_threads,
                team_conventions=team_conventions,
                threads_source=threads_source,
            )
            if isinstance(diff_text, PartialDiff):
                # Apply normal exclusions even when every patch was omitted.
                missing = filter_files(list(diff_text.omitted), self.config.filter, cap_files=False)
                paths = {f.path for f in missing}.difference(result.reviewed_paths)
                if paths:
                    result.skipped_paths = sorted(paths.union(result.skipped_paths))
                    result.total_paths = list(dict.fromkeys([*result.total_paths, *sorted(paths)]))
                    result.audit.extend(
                        {"stage": "missing_patch", "path": p} for p in sorted(paths)
                    )
                    note = f"Partial review. The provider omitted patches for {len(paths)} file(s)."
                    if not result.reviewed_paths:
                        result.skipped_reason = note
                    result.summary = _partial_summary(note, result.summary)
            return result
        finally:
            pending_updates, self._dependency_updates_task = self._dependency_updates_task, None
            if pending_updates is not None and not pending_updates.done():
                pending_updates.cancel()
            pending_radius, self._blast_radius_task = self._blast_radius_task, None
            if pending_radius is not None and not pending_radius.done():
                pending_radius.cancel()
            pending_rules, self._instructions_task = self._instructions_task, None
            if pending_rules is not None and not pending_rules.done():
                pending_rules.cancel()
            verify_session, self._verify = self._verify, None
            if verify_session is not None:
                await verify_session.aclose()
            source, self._source = self._source, None
            if source is not None:
                await source.aclose()

    async def _review_diff_body(
        self,
        diff_text: str,
        pr_title: str = "",
        pr_description: str = "",
        existing_comments: list[UnresolvedThread] | None = None,
        on_walkthrough_ready: Callable[[WalkthroughResult | None], Awaitable[None]] | None = None,
        review_round: int = 1,
        resolved_threads: list[dict] | None = None,
        team_conventions: str = "",
        threads_source: Callable[[], Awaitable[tuple[list[UnresolvedThread], list[dict]]]]
        | None = None,
    ) -> ReviewResult:
        """The pipeline behind :meth:`_review_diff_internal`, which owns its cleanup."""
        stage_started = time.monotonic()
        timings: dict[str, float] = {}
        # The staged pipeline's clock (docs/review-pipeline.md): every stage
        # after preparation takes its deadline from what is left of it.
        staged = self.config.review.pipeline == "staged"
        focused = staged and self.config.review.self_critique and self.config.review.focused_review
        # Leave room for a degraded read and a short critic before the summary.
        parts_fraction = PARTS_FRACTION - 0.15 if focused else PARTS_FRACTION
        review_budget = ReviewBudget(
            started=stage_started,
            total=float(self.config.review.time_budget_seconds) if staged else 0.0,
        )

        def _mark(stage: str) -> None:
            nonlocal stage_started
            now = time.monotonic()
            timings[stage] = now - stage_started
            stage_started = now

        # `review_diff` reaches this without going through `review_pr`, and a
        # failure before rule retrieval must not leave the last review's
        # snapshot in place.
        self._reset_exposures()
        # A reused engine must not carry another revision's source/tree cache.
        self._agentic_source_fetcher = None
        self._agentic_repo_tree = []
        self._index_searchable = False
        import asyncio as _asyncio

        # Parse the full diff (not just the priority-selected subset) so the
        # walkthrough can surface skipped files to the user.
        patch = parse_diff(diff_text)
        if not patch.files:
            return ReviewResult(summary=NO_FILES_SUMMARY)

        filtered = filter_files(
            patch.files, self.config.filter, cap_files=not self.config.review.auto_complete
        )
        if not filtered:
            return ReviewResult(
                summary="All files were filtered out.",
                skipped_reason="All files matched exclusion rules",
            )

        only_paths = getattr(self, "_review_only_paths", None)
        if self.config.review.auto_complete:
            selected = [
                f for f, _ in rank_files(filtered) if only_paths is None or f.path in only_paths
            ]
            skipped: list[tuple[str, str]] = []
        else:
            selected, skipped = _select_files_by_priority(
                filtered,
                max_total_size=self.config.review.max_diff_size,
                max_per_file_size=self.config.review.max_file_size,
                only_paths=only_paths,
            )
        if not selected:
            return ReviewResult(
                summary="No files were selected for review.",
                skipped_reason="All files exceeded size limits or were deprioritized.",
            )

        all_paths = [f.path for f in filtered]
        selected_paths = [f.path for f in selected]
        skipped_paths_only = [p for p, _reason in skipped]

        # From the whole diff, not the filtered files: an instruction file the
        # exclusion rules skip is still one this pull request changes.
        edited_instructions = changed_instruction_files(f.path for f in patch.files)
        # Read from the base while the rest of the review prepares; awaited
        # where the prompt is written.
        self._instructions_task = _asyncio.create_task(
            load_repo_instructions(self._instruction_reader(), selected_paths, self.config.review)
        )

        if skipped:
            logger.info(
                "Reviewing %d of %d files (skipped %d due to size/priority caps)",
                len(selected),
                len(filtered),
                len(skipped),
            )

        # Dependency-overlap candidates are picked *before* the size/priority
        # cull below. The pass is cheap and narrowly scoped, so a manifest that
        # loses the diff-budget race — or a big dependency bump that trips
        # max_file_size — shouldn't silently disable it. `only_paths` still
        # applies: review-rest targets a specific subset and shouldn't re-warn
        # about manifests the first pass already covered.
        manifest_candidates = (
            _manifest_files([f for f in filtered if only_paths is None or f.path in only_paths])
            if self.config.review.dependency_overlap
            else []
        )

        # Release notes for bumped dependencies: network-bound and slow, so
        # started now and awaited only where the prompt needs them.
        dependency_updates_task = self._start_dependency_updates(
            [f for f in filtered if only_paths is None or f.path in only_paths]
        )
        self._dependency_updates_task = dependency_updates_task

        filtered = selected

        # One reader of the reviewed commit for the whole review, started now
        # so the archive download overlaps the walkthrough and the index reads.
        review_pr_info = getattr(self, "_pr_info", None)
        if review_pr_info is not None and self.provider is not None:
            snapshot_budget.capacity = self.config.review.queue.snapshot_memory_mb * 1024 * 1024
            self._source = SnapshotSourceFetcher(
                self.provider,
                review_pr_info,
                review_pr_info.head_sha or review_pr_info.head_branch,
                use_snapshot=self.config.review.repo_snapshot,
                max_bytes=self.config.review.repo_snapshot_max_mb * 1024 * 1024,
            )
            self._source.start()
        source = self._source

        # ── mira.verify: execution-backed review (docs/verify.md) ──────────
        # The workspace, its setup and its tools get ready alongside everything
        # below. None unless this repository has verification configured.
        self._verify = VerifySession.maybe_start(
            self.config, review_pr_info, source, self.last_full_diff or diff_text
        )
        verify_session = self._verify
        # ── end mira.verify ───────────────────────────────────────────────
        enclosing_budget = self.config.review.enclosing_context_tokens

        # One code graph per review: the callers lookup below and every
        # part's find_usages/find_definition share its parsed files.
        graph_config = self.config.review.code_graph
        review_graph = CodeGraph() if graph_config.enabled else None
        self._blast_radius_task = self._start_blast_radius(filtered, source, review_graph)
        blast_radius_task = self._blast_radius_task

        async def _generate_walkthrough() -> WalkthroughResult | None:
            if not self.config.review.walkthrough:
                return None
            try:
                wt_messages = build_walkthrough_prompt(
                    files=filtered,
                    config=self.config,
                    pr_title=pr_title,
                    pr_description=pr_description,
                )
                wt_raw = await self.llm.walkthrough(wt_messages)
                wt_parsed = parse_walkthrough_response(wt_raw)
                return convert_to_walkthrough_result(wt_parsed)
            except Exception as exc:
                logger.warning("Walkthrough generation failed, skipping: %s", exc)
                return None

        # Set by `_build_context` for `_part_context`: whether the index covers
        # this pull request's files, and the repository tree JIT context needs.
        part_context_on = False
        part_context_jit = False
        part_context_tree: set[str] | None = None

        async def _build_context() -> str:
            """What every part shares: the repository's review docs and cross-repo impact.

            The index and JIT context used to be built here too, once for the
            whole pull request, and pasted into every part — so a part of UI
            files carried the imports of the Python files another part had,
            and a 29-file PR spread one 8k-token budget over all of them. Those
            are built per part now (see `_part_context`).
            """
            nonlocal part_context_on, part_context_jit, part_context_tree
            if not self.config.review.code_context:
                return ""
            try:
                pr_info = getattr(self, "_pr_info", None)
                if pr_info is not None:
                    store = IndexStore.open(pr_info.owner, pr_info.repo, platform=pr_info.platform)
                    source_fetcher = source
                    changed_paths = [f.path for f in filtered]
                    ctx = ""
                    doc_context = store.get_all_review_context_text()
                    if doc_context:
                        ctx = doc_context

                    # `_jit_needed` and `_index_was_empty` aren't the same signal —
                    # see the field comments in __init__ before changing this.
                    index_has_data_for_changed = bool(store.get_summaries(changed_paths))
                    self._jit_needed = not index_has_data_for_changed
                    self._index_was_empty = not bool(store.all_paths())
                    self._index_searchable = not self._index_was_empty

                    # Hoisted: agentic fetcher/tree setup runs whenever a source fetcher exists
                    # (indexed or not), so the reviewer tools are available on indexed repos too.
                    tree_paths: set[str] | None = None
                    if source_fetcher is not None and (
                        self.config.review.agentic_tools or not index_has_data_for_changed
                    ):
                        self._agentic_source_fetcher = source_fetcher
                        tree_paths = set(await source_fetcher.tree()) or None
                        self._agentic_repo_tree = sorted(tree_paths) if tree_paths else []

                    part_context_on = True
                    part_context_jit = not index_has_data_for_changed and source_fetcher is not None
                    part_context_tree = tree_paths

                    try:
                        from mira.index.relationships import RelationshipStore

                        rs = RelationshipStore()
                        full_name = f"{pr_info.owner}/{pr_info.repo}"
                        edges = rs.resolve_edges()
                        cross_parts: list[str] = []
                        for e in edges:
                            if e.target_repo == full_name and e.refs:
                                ref_details = []
                                for r in e.refs[:5]:
                                    ref_details.append(f"`{r.file_path}` ({r.kind})")
                                cross_parts.append(
                                    f"- **{e.source_repo}** — {len(e.refs)} reference(s): "
                                    + ", ".join(ref_details)
                                )
                        if cross_parts:
                            ctx += "\n\n### Cross-Repo Impact\n"
                            ctx += "Other repositories depend on code in this repo. "
                            ctx += "Breaking changes here may affect:\n"
                            ctx += "\n".join(cross_parts)
                            ctx += "\n"
                        rs.close()
                    except Exception as exc:
                        logger.debug("Cross-repo context lookup failed: %s", exc)

                    # Point the reviewer at frequently-changed, finding-prone
                    # files (analytics.hotspots.review_note; never raises).
                    from mira.analytics.hotspots import hotspot_review_note

                    ctx += hotspot_review_note(store, changed_paths, self.config.analytics.hotspots)

                    store.close()
                    return ctx
            except Exception as exc:
                logger.warning("Code context lookup failed, continuing without: %s", exc)
            return ""

        async def _part_context(files: list) -> str:
            """Index (or, unindexed, JIT) context for one part's own files."""
            pr_info = getattr(self, "_pr_info", None)
            if not part_context_on or pr_info is None:
                return ""
            try:
                store = IndexStore.open(pr_info.owner, pr_info.repo, platform=pr_info.platform)
                try:
                    ctx = await build_code_context(
                        changed_paths=list(dict.fromkeys(f.path for f in files)),
                        store=store,
                        token_budget=self.config.review.context_token_budget,
                        source_fetcher=source,
                        # Each part gets its own changed functions in full (see
                        # core/enclosing.py), so this block spends its source
                        # budget on the code that depends on them.
                        include_changed_source=not enclosing_budget,
                    )
                finally:
                    store.close()
                if ctx.strip() == "## Codebase Context":
                    ctx = ""
                if part_context_jit:
                    from mira.index.jit_context import build_jit_cross_file_context

                    jit = await build_jit_cross_file_context(
                        changed_files=files,
                        source_fetcher=source,
                        repo_tree=part_context_tree,
                        char_budget=(self.config.review.context_token_budget * 4),
                        enable_java_go=self.config.review.jit_java_go,
                    )
                    if jit:
                        ctx = (ctx + "\n\n" + jit) if ctx else jit
                return ctx
            except Exception as exc:
                logger.debug("Part context lookup failed: %s", exc)
                return ""

        # Fire walkthrough early so review_pr can post it before chunk review finishes.
        walkthrough_task = _asyncio.create_task(
            accounting.staged("walkthrough", _generate_walkthrough())
        )

        # `_walkthrough_notify_task` exposed on self so review_pr can await it
        # before its own final write — otherwise the in-progress update can land
        # after the final one on fast PRs (see review_pr).
        self._walkthrough_notify_task = None
        if on_walkthrough_ready is not None:
            # Bound to a local before the closure captures it: a narrowing on
            # the parameter does not survive into a nested function, since
            # nothing stops the name being rebound before the task runs.
            notify_ready = on_walkthrough_ready

            async def _notify_caller() -> None:
                try:
                    wt = await walkthrough_task
                    await notify_ready(wt)
                except Exception as exc:
                    logger.warning("on_walkthrough_ready callback failed: %s", exc)

            self._walkthrough_notify_task = _asyncio.create_task(_notify_caller())

        async def _fetch_file_history() -> dict:
            pr_info = getattr(self, "_pr_info", None)
            if pr_info is None or self.provider is None:
                return {}
            if not getattr(self.provider, "get_file_history", None):
                return {}
            try:
                paths = [f.path for f in filtered]
                history = await self.provider.get_file_history(pr_info, paths, max_per_file=5)
                return history if isinstance(history, dict) else {}
            except Exception as exc:
                logger.debug("File history fetch failed: %s", exc)
                return {}

        expanded = expand_context(filtered, self.config.review.context_lines)

        async def _discover_dependencies() -> dict[str, set[str]]:
            # Dependency discovery also works when code-context enrichment is
            # off. Source reads are pinned to the reviewed commit, including
            # unchanged imports, and come from the review's shared reader.
            indexed_imports: dict[str, list[str]] = {}
            pr_info = getattr(self, "_pr_info", None)
            if pr_info is not None:
                try:
                    dependency_store = IndexStore.open(
                        pr_info.owner, pr_info.repo, platform=pr_info.platform
                    )
                    try:
                        indexed_imports = {
                            path: summary.imports
                            for path, summary in dependency_store.get_summaries(
                                selected_paths
                            ).items()
                        }
                    finally:
                        dependency_store.close()
                except Exception as exc:
                    logger.debug("Dependency index unavailable: %s", exc)
            dependency_tree = set(await source.tree()) if source is not None else set()
            return await discover_dependencies(
                expanded,
                source,
                indexed_imports,
                concurrency=self.config.review.max_concurrent_chunks,
                repo_tree=dependency_tree,
            )

        # Context, history and dependency discovery read the same commit and
        # nothing of each other's, so they run together.
        code_context_block, file_history, dependencies = await _asyncio.gather(
            _build_context(),
            _fetch_file_history(),
            _discover_dependencies(),
        )
        _mark("prepare")

        learned_rules: list[str] = []
        # "Look for …" rules learned from what peer bots caught and Mira did
        # not. A separate prompt section, and kept away from the critic: a
        # preference protects a finding that enforces it, a check must not.
        learned_checks: list[str] = []
        custom_rules: list[dict[str, str]] = []
        try:
            pr_info = getattr(self, "_pr_info", None)
            if pr_info is not None:
                _rules_store = IndexStore.open(
                    pr_info.owner, pr_info.repo, platform=pr_info.platform
                )

                changed_symbols: set[str] = set()
                # Keep the per-file breakdown, not just the union: retrieval
                # selects a language/symbol rule when *any* file matches, but
                # Phase 3 attribution must only link the findings in the files
                # that actually carry it.
                symbols_by_path: dict[str, set[str]] = {}
                for file in filtered:
                    summary = _rules_store.get_summary(file.path)
                    if summary:
                        names = {symbol.name for symbol in summary.symbols}
                        symbols_by_path[file.path] = names
                        changed_symbols.update(names)

                rule_rows = _rules_store.get_learned_rules_for_review(
                    paths=[file.path for file in filtered],
                    languages=[file.language for file in filtered if file.language],
                    symbols=sorted(changed_symbols),
                    limit=self.config.learning.max_rules_per_review,
                    auto_rule_ttl_days=self.config.learning.auto_rule_ttl_days,
                )
                preference_rows, check_rows = split_rules(rule_rows)
                learned_rules = [render_rule(rule) for rule in preference_rows]
                learned_checks = [render_rule(rule) for rule in check_rows]
                # Snapshot what was exposed so Phase 3 can record it after the
                # review is posted. Held on the engine because retrieval and
                # persistence happen in different methods of the same run.
                if self.config.learning.evaluation_analytics:
                    self._exposed_rules = exposed_rules_from_rows(rule_rows)
                    self._review_scope = ReviewScope(
                        languages={file.path: file.language for file in filtered if file.language},
                        symbols=symbols_by_path,
                    )

                for ctx in _rules_store.list_review_context():
                    custom_rules.append({"title": ctx.title, "content": ctx.content})

                _rules_store.close()

                try:
                    from mira.dashboard.api import _app_db

                    if _app_db is not None:
                        for rule_text in _app_db.get_global_rules_text():
                            parts = rule_text.split(": ", 1)
                            title = parts[0] if len(parts) > 1 else "Global Rule"
                            content = parts[1] if len(parts) > 1 else rule_text
                            custom_rules.insert(0, {"title": title, "content": content})
                except Exception:
                    pass
        except Exception:
            pass

        # The thread verification started with the review lands here at the
        # latest: the prompt below is the first thing that needs its answer.
        if threads_source is not None:
            open_threads, settled_threads = await threads_source()
            existing_comments = open_threads or None
            resolved_threads = settled_threads or None
        _mark("threads")
        dependency_context = await self._dependency_context(dependency_updates_task)
        repo_instructions = await self._instructions_task
        overhead_messages = build_review_prompt(
            files=[],
            config=self.config,
            pr_title=pr_title,
            pr_description=pr_description,
            existing_comments=existing_comments,
            code_context=code_context_block,
            learned_rules=learned_rules or None,
            learned_checks=learned_checks or None,
            custom_rules=custom_rules or None,
            # History is scoped and budgeted per part below, not per entire PR.
            file_history=None,
            review_round=review_round,
            resolved_threads=resolved_threads,
            team_conventions=team_conventions,
            dependency_updates=dependency_context,
        )
        overhead = sum(self.llm.count_tokens(m["content"]) for m in overhead_messages)
        if repo_instructions:
            # A part's instructions are rendered per part, bounded by this.
            overhead += self.llm.count_tokens(repo_instructions.render(selected_paths))
        if part_context_on:
            # Each part adds its own index context (and, unindexed, JIT context),
            # up to one budget each — held to an eighth of the window, so a small
            # context window is not reserved away before a diff is placed. A
            # part whose prompt still overflows drops that context first.
            reserve = self.config.review.context_token_budget * (2 if part_context_jit else 1)
            overhead += min(reserve, self.config.llm.max_context_tokens // 8)
        # Reserve output, per-group notes, path lists and tool instructions too.
        context_budget = (
            self.config.llm.max_context_tokens - overhead - self._output_reserve() - 6000
        )
        part_tokens = self.config.review.agent_token_budget
        part_files = self.config.review.agent_max_files
        if staged:
            # One thinking call reads a staged part, and how long it thinks
            # grows with what it reads: smaller parts, side by side.
            part_tokens = min(part_tokens, self.config.review.staged_part_tokens)
            part_files = min(part_files, self.config.review.staged_part_files)
        chunks = chunk_files(
            expanded,
            max_tokens=min(part_tokens, context_budget),
            provider=self.llm,
            dependencies=dependencies,
            max_files=max(1, min(part_files, self.config.filter.max_files)),
        )

        base_existing = list(existing_comments) if existing_comments else []
        semaphore = _asyncio.Semaphore(self.config.review.max_concurrent_chunks)
        audit: list[dict] = [
            {
                "stage": "review_plan",
                "files": len(selected_paths),
                "parts": len(chunks),
                "groups": [
                    {"part": i, "group": c.group_id, "paths": [f.path for f in c.files]}
                    for i, c in enumerate(chunks)
                ],
            }
        ]

        # Chunks that never produced a review, with the error that stopped
        # them, and the files that went unread with them. One dead chunk costs
        # its files; all of them dead means the review didn't happen and must be
        # reported as a failure, not as a clean "no findings".
        chunk_failures: list[Exception] = []
        unread_paths: set[str] = set()

        # Shuffled voting passes and the whole-PR system pass, both skipped on
        # a change too small to gain from them (see core/multipass.py).
        changed_lines = sum(f.added_lines + f.deleted_lines for f in filtered)
        min_lines = (
            self.config.review.multipass_min_changed_lines_incremental
            if review_round > 1
            else self.config.review.multipass_min_changed_lines
        )
        part_passes = passes_per_part(
            self.config.review.passes,
            len(chunks),
            self.config.review.max_pass_runs,
            changed_lines,
            min_lines,
        )
        run_system_pass = self.config.review.system_pass and changed_lines >= min_lines
        if staged and len(chunks) < 2:
            # One part already reads the whole change, with its callers.
            run_system_pass = False
        audit.append(
            {
                "stage": "multipass_plan",
                "passes": part_passes,
                "configured_passes": self.config.review.passes,
                "changed_lines": changed_lines,
                "min_changed_lines": min_lines,
                "system_pass": run_system_pass,
            }
        )

        def _soft_deadline(deadline_at: float | None) -> float | None:
            """When a part's passes stop being waited for: 90% into its budget.

            The last tenth is left to the vote: a pass that lands after it
            would only race the hard deadline for the part.
            """
            budget = self.config.review.part_deadline_seconds
            return deadline_at - budget * 0.1 if deadline_at is not None and budget else None

        async def _voted_passes(
            idx: int,
            one_pass: Callable[
                [int], Coroutine[Any, Any, tuple[list[ReviewComment], list[KeyIssue], str]]
            ],
            deadline_at: float | None,
        ) -> tuple[list[ReviewComment], list[KeyIssue], str]:
            """A part's passes side by side, merged by vote.

            Passes still running shortly before the part's deadline are left
            out of the vote rather than taking the whole part down with them.
            """
            soft = _soft_deadline(deadline_at)
            run = await run_passes(
                one_pass, part_passes, soft_deadline=soft, stagger_seconds=_PASS_STAGGER_SECONDS
            )
            runs = [o.result[0] for o in run.landed if o.result is not None]
            threshold = self.config.review.pass_vote_threshold
            prove_min = (
                Severity.WARNING
                if self.config.review.pass_vote_prove_min_severity == "warning"
                else Severity.BLOCKER
            )
            voted = vote(runs, threshold, prove_min)
            drafted = sum(len(r) for r in runs)
            audit.append(vote_audit(idx, run, threshold, voted, drafted))
            logger.info(
                "Review part %d: %d of %d pass(es) landed, %d finding(s) -> %d kept by vote "
                "(%d single-vote finding(s) left to the critic)",
                idx + 1,
                len(runs),
                part_passes,
                drafted,
                len(voted.kept),
                voted.single_vote_blockers,
            )
            first = run.landed[0].result
            assert first is not None
            return voted.kept, first[1], first[2]

        # Include paths outside this part, even those excluded by review filters.
        changed_paths_at_head = changed_at_head(patch.files)
        if isinstance(diff_text, PartialDiff):
            changed_paths_at_head.update(changed_at_head(diff_text.omitted))
        present_paths = changed_paths_at_head.union(self._agentic_repo_tree)
        path_manifest = manifest(changed_paths_at_head) if len(chunks) > 1 else ""

        def _consistent(comments: list[ReviewComment]) -> list[ReviewComment]:
            def keep(comment: ReviewComment) -> bool:
                if contradicted_path(comment, present_paths):
                    audit.append(_audit_drop(comment, "contradicted", "path exists at head"))
                    return False
                return True

            return [kept for c in comments if (kept := prune_group(c, keep)) is not None]

        def _make_executor() -> Any:
            from mira.llm.agentic_tools import AgenticToolExecutor

            return AgenticToolExecutor(
                source_fetcher=self._agentic_source_fetcher,  # type: ignore[arg-type]
                repo_tree=sorted(present_paths) if self._agentic_repo_tree else [],
                graph_tools=review_graph is not None,
                code_graph=review_graph,
                index_search=self._index_search(),
            )

        def _attach_evidence(comments: list[ReviewComment], evidence: str) -> None:
            """Hand a part's lookups to verification with its findings.

            A finding filed below the confidence floor while its lookups were
            pending would be dropped by the noise filter before anyone read
            them; it goes to the critic instead, to be posted only if the code
            proves it (``require_proven``, at the floor's confidence).
            """
            pending_min = self.config.review.evidence_min_confidence
            for c in comments:
                c.evidence = evidence
                floor = confidence_floor(self.config.filter, review_round, c.category)
                if self.config.review.self_critique and pending_min <= c.confidence < floor:
                    c.require_proven = True
                    c.confidence = floor

        # Every reviewed file's added lines, so the context pack can mark a
        # call site this pull request already rewrites.
        changed_lines_by_path = {f.path: added_lines(f) for f in filtered} if staged else {}

        async def _review_chunk(
            idx: int,
            chunk: ReviewChunk,
            group_notes: str = "",
            deadline_at: float | None = None,
        ) -> tuple[list[ReviewComment], list[KeyIssue], str]:
            logger.info(
                "Reviewing chunk %d/%d (%d files)",
                idx + 1,
                len(chunks),
                len(chunk.files),
            )
            chunk_history = {
                f.path: file_history[f.path] for f in chunk.files if f.path in file_history
            }

            part_instructions = repo_instructions.render(f.path for f in chunk.files)

            include_manifest = True
            questions = review_questions(chunk.files) if focused else ""

            def _messages(
                history: dict,
                part: str = "",
                enclosing: str = "",
                files: list | None = None,
            ) -> list[dict[str, str]]:
                shared = "\n\n".join(
                    p
                    for p in (
                        code_context_block,
                        path_manifest if include_manifest else "",
                        questions,
                        part,
                    )
                    if p
                )
                return build_review_prompt(
                    files=chunk.files if files is None else files,
                    config=self.config,
                    pr_title=pr_title,
                    pr_description=pr_description,
                    existing_comments=base_existing or None,
                    code_context=shared + enclosing + group_notes,
                    learned_rules=learned_rules or None,
                    learned_checks=learned_checks or None,
                    custom_rules=custom_rules or None,
                    file_history=history or None,
                    review_round=review_round,
                    resolved_threads=resolved_threads,
                    team_conventions=team_conventions,
                    dependency_updates=dependency_context,
                    repo_instructions=part_instructions,
                )

            def _size(msgs: list[dict[str, str]]) -> int:
                return sum(self.llm.count_tokens(m["content"]) for m in msgs)

            part = await _part_context(chunk.files)
            if verify_session is not None:
                # Tool output on this part's changed lines; dropped with the
                # part context below when the prompt has no room for it.
                tool_output = await verify_session.prompt_block([f.path for f in chunk.files])
                part = "\n\n".join(p for p in (tool_output, part) if p)
            messages = _messages(chunk_history, part)
            prompt_limit = self.config.llm.max_context_tokens - self._output_reserve()
            if questions and _size(messages) > prompt_limit:
                questions = ""
                messages = _messages(chunk_history, part)
            if _size(messages) > prompt_limit:
                # Optional commit history must not displace owned diff hunks.
                chunk_history = {}
                messages = _messages(chunk_history, part)
            if _size(messages) > prompt_limit:
                # Nor may the part's code context.
                part = ""
                messages = _messages(chunk_history)
            if _size(messages) > prompt_limit and path_manifest:
                # The deterministic existence check still sees all paths.
                include_manifest = False
                messages = _messages(chunk_history)
            if _size(messages) > prompt_limit and part_instructions:
                # Nor, last of all, the repository's instructions.
                logger.warning("Review part %d left out its review instructions", idx + 1)
                part_instructions = ""
                messages = _messages(chunk_history)
            if _size(messages) > prompt_limit:
                raise ValueError("Review prompt exceeds the configured context window")
            # The changed functions in full, in whatever room the prompt has
            # left: optional, so it only ever takes space nothing else needs.
            # Leave the agentic loop room for its tool output, too — or the
            # staged follow-up room for the lookups it may ask for.
            tool_room = (
                (FOLLOWUP_RESERVE_TOKENS if staged else _AGENTIC_OUTPUT_TOKENS)
                if self._agentic_source_fetcher
                else 0
            )
            room = min(enclosing_budget, prompt_limit - _size(messages) - 1000 - tool_room)
            enclosing = ""
            if room > 500 and source is not None:
                enclosing = await build_enclosing_context(chunk.files, source, room * 4)
                if enclosing:
                    messages = _messages(chunk_history, part, enclosing)
            # Callers of the symbols this part changes, likewise optional.
            if blast_radius_task is not None:
                room = min(
                    graph_config.callers_tokens,
                    prompt_limit - _size(messages) - 1000 - tool_room,
                )
                if room > 200:
                    radius = await blast_radius_task
                    callers = render_blast_radius(radius, [f.path for f in chunk.files], room * 4)
                    if callers:
                        enclosing += callers
                        messages = _messages(chunk_history, part, enclosing)

            use_agentic = (
                self.config.review.agentic_tools and self._agentic_source_fetcher is not None
            )
            # One executor per part under the staged pipeline: the context
            # pack and the follow-up's lookups share its reads and its cache.
            part_executor = _make_executor() if staged and use_agentic else None
            # Staged: the callers of the changed functions, the definitions
            # they call and the tests beside them, gathered before the call
            # (core/staged_review.py) in whatever room is left.
            if part_executor is not None:
                room = min(
                    self.config.review.context_pack_tokens,
                    prompt_limit - _size(messages) - 1000 - tool_room,
                )
                if room > 300:
                    pack = await build_context_pack(
                        chunk.files,
                        part_executor,
                        char_budget=room * 4,
                        seconds=self.config.review.context_pack_seconds,
                        changed_lines=changed_lines_by_path,
                    )
                    audit.append(pack.audit(idx))
                    if pack.text:
                        enclosing += pack.text
                        messages = _messages(chunk_history, part, enclosing)

            def _parse(raw: str) -> tuple[list[ReviewComment], list[KeyIssue], str]:
                parsed = parse_llm_response(raw)
                return (
                    convert_to_review_comments(
                        parsed,
                        {f.path for f in chunk.files},
                        diff_files=chunk.files,
                        audit=audit,
                    ),
                    [
                        KeyIssue(issue=ki.issue, path=ki.path, line=ki.line)
                        for ki in parsed.key_issues
                    ],
                    parsed.summary or "",
                )

            chunk_key = "\n".join(f.path for f in chunk.files)

            async def _one_pass(
                pass_idx: int,
            ) -> tuple[list[ReviewComment], list[KeyIssue], str]:
                """One reading of the part; pass 0 is the original order."""
                started = time.monotonic()
                # Every pass sends the part's prompt byte for byte, so the
                # prompt cache serves passes 1… what pass 0 paid for; the
                # order a later pass reads in is a note at the end.
                pass_messages = with_reading_order(
                    messages,
                    reading_order_note(chunk.files, pass_seed(chunk_key, pass_idx), pass_idx),
                )
                temperature = pass_temperature(
                    self.config.llm.temperature,
                    self.config.review.pass_temperature_spread,
                    pass_idx,
                    part_passes,
                )
                raw_response = ""
                if staged:
                    outcome = PartOutcome()
                    try:
                        raw_response = await review_part(
                            self.llm,
                            pass_messages,
                            deadline_at=(
                                _soft_deadline(deadline_at) if part_passes > 1 else deadline_at
                            ),
                            settings=StagedSettings.from_config(
                                self.config.review, streams=_streams(self.llm)
                            ),
                            executor=part_executor,
                            degraded_llm=self._degraded_llm(),
                            temperature=temperature,
                            outcome=outcome,
                        )
                    finally:
                        staged_entry = outcome.audit(idx)
                        if part_passes > 1:
                            staged_entry["pass"] = pass_idx
                        audit.append(staged_entry)
                        logger.info(
                            "Review part %d: %d thinking call(s)%s%s in %.1fs",
                            idx + 1,
                            outcome.thinking_calls,
                            ", read without thinking" if outcome.degraded else "",
                            f", {len(outcome.lookups)} lookup(s)" if outcome.lookups else "",
                            outcome.seconds,
                        )
                    parsed = _parse(raw_response)
                    if outcome.evidence:
                        _attach_evidence(parsed[0], render_evidence(outcome.evidence))
                    return parsed
                if use_agentic:
                    executor = _make_executor()
                    budget = self.config.review.part_deadline_seconds
                    # Measured from the part's own start, which a pass held
                    # back for the prompt cache did not move: the passes of a
                    # part share one budget. A pass stops where the part stops
                    # waiting for it — the vote's cut-off with several passes,
                    # the part's deadline with one.
                    submit_by = (
                        deadline_at - budget * 0.4
                        if deadline_at is not None and budget
                        else time.monotonic() + budget * 0.6
                        if budget
                        else None
                    )
                    raw_response = await agentic_review_loop(
                        self.llm,
                        pass_messages,
                        executor,
                        max_hops=self.config.review.agentic_max_hops,
                        submit_by=submit_by,
                        temperature=temperature,
                        stop_by=_soft_deadline(deadline_at) if part_passes > 1 else deadline_at,
                        lookup_reasoning_effort=_lookup_effort(self.config),
                    )
                    entry: dict = {"stage": "agentic", "chunk": idx, "calls": executor.call_log}
                    if part_passes > 1:
                        entry["pass"] = pass_idx
                    audit.append(entry)
                if not raw_response:
                    raw_response = await (
                        self.llm.review(pass_messages)
                        if temperature is None
                        else self.llm.review(pass_messages, temperature=temperature)
                    )
                parsed = _parse(raw_response)
                if part_passes > 1:
                    logger.info(
                        "Review part %d pass %d/%d: %d finding(s) in %.1fs",
                        idx + 1,
                        pass_idx + 1,
                        part_passes,
                        len(parsed[0]),
                        time.monotonic() - started,
                    )
                return parsed

            if part_passes > 1:
                return await _voted_passes(idx, _one_pass, deadline_at)
            comments, key_issues, summary_text = await _one_pass(0)

            # Ensemble: fire the extra runs in parallel and keep
            # majority-vote findings. The agentic loop (if any) only
            # runs once; extras sample the plain review path.
            n_runs = self.config.review.ensemble_runs
            if n_runs > 1:
                extra_raws = await _asyncio.gather(
                    *[
                        self.llm.review(
                            messages,
                            temperature=self.config.review.ensemble_temperature,
                        )
                        for _ in range(n_runs - 1)
                    ],
                    return_exceptions=True,
                )
                runs = [comments]
                for raw in extra_raws:
                    if isinstance(raw, BaseException):
                        logger.warning("Ensemble run failed: %s", raw)
                        continue
                    try:
                        extra_comments, _, _ = _parse(raw)
                        runs.append(extra_comments)
                    except ResponseParseError as exc:
                        logger.warning("Ensemble run failed to parse: %s", exc)
                if len(runs) > 1:
                    before = sum(len(r) for r in runs)
                    comments = merge_ensemble_runs(runs)
                    audit.append(
                        {
                            "stage": "ensemble_vote",
                            "chunk": idx,
                            "runs": len(runs),
                            "drafted": before,
                            "kept": len(comments),
                        }
                    )
                    logger.info(
                        "Ensemble chunk %d: %d comments across %d runs -> %d consensus",
                        idx + 1,
                        before,
                        len(runs),
                        len(comments),
                    )

            return comments, key_issues, summary_text

        def _bounded_group_text(value: str) -> str:
            lo, hi = 0, len(value)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if self.llm.count_tokens(value[:mid]) <= 2000:
                    lo = mid
                else:
                    hi = mid - 1
            return value[:lo]

        # Self-critique, shared by the parts (staged: each part's findings are
        # verified as soon as it lands, beside the parts still running) and
        # by the pass over the side passes' findings after them.
        # A dependency finding can land on a manifest that lost the size cull
        # and so isn't in `filtered`. The critic grades on the hunk covering a
        # comment; with no hunk it reads as "unsupported" and drops the
        # finding. Add those manifests back as evidence only.
        _selected = {f.path for f in filtered}
        critique_files = filtered + [f for f in manifest_candidates if f.path not in _selected]
        critique_rules = [*custom_rules, *repo_instructions.as_rules(selected_paths)] or None
        critic_llm = (
            self.llm if self.config.review.critique_model == "review" else self.indexing_llm
        )
        if focused and self.config.review.critique_model == "review":
            critic_llm = self._degraded_llm()
        critic_slots = _asyncio.Semaphore(self.config.review.max_concurrent_chunks)
        # Findings a part already had verified (by id), so the pass after the
        # parts does not grade them twice.
        verified_ids: set[int] = set()
        incomplete: set[str] = set()

        def _withhold(draft: ReviewComment, reason: str) -> None:
            incomplete.add(draft.path)
            audit.append(_audit_drop(draft, "unverified", reason))

        async def _grade(batch: list[ReviewComment]) -> list[ReviewComment]:
            return await self_critique(
                self.llm,
                batch,
                learned_rules=learned_rules or None,
                # The repository's instructions for the reviewed files are
                # team preferences too: a finding enforcing one is not a nit.
                custom_rules=critique_rules,
                indexing_llm=self.indexing_llm,
                diff_files=critique_files,
                audit=audit,
                source_fetcher=source,
                plausible_min_confidence=self.config.review.critique_plausible_min_confidence,
                critic_llm=critic_llm,
                focused=focused,
            )

        async def _focused_grade(batch: list[ReviewComment]) -> list[ReviewComment]:
            async with critic_slots:
                return await _grade(batch)

        async def _verify(comments: list[ReviewComment]) -> list[ReviewComment]:
            """Grade ``comments`` in batches side by side, within the budget.

            Each failed batch falls back to its drafts independently. Focused
            review withholds ungraded drafts before publication.
            """
            if not comments:
                return comments
            size = self.config.review.critique_batch_size
            batches = [comments[i : i + size] for i in range(0, len(comments), size)]
            left = review_budget.left(CRITIQUE_FRACTION)
            seconds = (
                max(left, float(self.config.review.degraded_call_seconds))
                if left is not None
                else None
            )
            if focused:
                # Verify blockers independently. Deterministic scanner results
                # do not need a model to confirm their own database lookups.
                model_drafts = [c for c in comments if c.source_pass != "osv"]
                blockers = [c for c in model_drafts if c.severity == Severity.BLOCKER]
                for c in blockers:
                    c.require_proven = True
                if left is not None and left <= 0:
                    # Record every severity before removing drafts. Without
                    # this audit trail an expired review could auto-approve.
                    for draft in model_drafts:
                        _withhold(draft, "Critique budget exhausted before grading")
                    return [c for c in comments if c.source_pass == "osv"]
                others = [c for c in model_drafts if c.severity != Severity.BLOCKER]
                size = min(size, 4)
                batches = [[c] for c in blockers] + [
                    others[i : i + size] for i in range(0, len(others), size)
                ]
                seconds = left
            graded = await _asyncio.gather(
                *(
                    within(
                        _focused_grade(batch) if focused else _grade(batch),
                        seconds,
                        batch,
                        "Self-critique batch",
                        audit,
                    )
                    for batch in batches
                )
            )
            if focused:
                kept_ids = {id(c) for batch in graded for c in batch}
                return [c for c in comments if c.source_pass == "osv" or id(c) in kept_ids]
            return [c for batch in graded for c in batch]

        async def _verify_part(idx: int, comments: list[ReviewComment]) -> list[ReviewComment]:
            """A staged part's findings, filtered and verified the moment the part lands."""
            drafted = [classify_severity(c) for c in _consistent(comments)]
            kept = filter_noise(
                drafted,
                self.config.filter,
                review_round=review_round,
                group_findings=self.config.review.group_findings,
                deduplicate=not focused,
                apply_cap=False,
            )
            _audit_stage(audit, "noise_filter", drafted, kept)
            if existing_comments:
                before = kept
                kept = drop_already_posted(kept, existing_comments)
                _audit_stage(audit, "already_posted", before, kept)
            try:
                with accounting.stage("critique"):
                    kept = await _verify(kept)
            except Exception as exc:  # noqa: BLE001 — the drafts stand, as before
                logger.warning(
                    "Self-critique of part %d failed, keeping its drafts: %s", idx + 1, exc
                )
            verified_ids.update(id(c) for c in kept)
            return kept

        async def _run_part(idx: int, chunk: ReviewChunk, context: str) -> ReviewPartResult:
            """One part, with its retries; a part that never lands costs its files.

            A part is bounded by ``part_deadline_seconds``, and a part that
            failed by timing out is not reviewed again from scratch: the
            model that just took minutes to not answer will take them again.
            A failed attempt that is not retried ends the part — it used to
            fall through to the next attempt, so a part that timed out was
            read again from the start after the others finished, and counted
            as unread even when that second read landed.

            Under the staged pipeline the part's deadline is also the
            review's parts deadline, wherever the part got its turn, and the
            part is never retried: :func:`review_part` degrades instead.
            """
            budget_seconds = self.config.review.part_deadline_seconds
            retries = 0 if staged else self.config.review.chunk_retries
            for attempt in range(retries + 1):
                try:
                    # The slot first, then the clock: a part queued behind
                    # `max_concurrent_chunks` others used to spend its budget
                    # waiting, and start its passes with none of it left.
                    async with semaphore:
                        now = time.monotonic()
                        deadline_at = now + budget_seconds if budget_seconds else None
                        limit: float | None = budget_seconds or None
                        if staged:
                            parts_due = review_budget.deadline(parts_fraction)
                            if parts_due is not None:
                                deadline_at = min(deadline_at or parts_due, parts_due)
                            # The degraded read may run past the deadline by its
                            # floor; the hard bound only catches a hang.
                            limit = (
                                max(0.0, deadline_at - now)
                                + self.config.review.degraded_call_seconds
                                + _STAGED_GRACE_SECONDS
                                if deadline_at is not None
                                else None
                            )
                        review = _review_chunk(idx, chunk, context, deadline_at)
                        result = await (asyncio.wait_for(review, limit) if limit else review)
                    if staged and self.config.review.self_critique and result[0]:
                        # Outside the part's slot: grading is the critic's call.
                        result = (await _verify_part(idx, result[0]), result[1], result[2])
                    return result
                except Exception as exc:
                    if isinstance(exc, TimeoutError) and not str(exc):
                        exc = TimeoutError(f"review part ran past its {budget_seconds}s deadline")
                    if attempt < retries and not _timed_out(exc):
                        logger.warning("Retrying review part %d: %s", idx + 1, exc)
                        audit.append({"stage": "chunk_retry", "chunk": idx, "attempt": attempt + 1})
                        continue
                    logger.warning("Review part %d failed: %s", idx + 1, exc)
                    audit.append({"stage": "chunk_failed", "chunk": idx, "error": str(exc)})
                    chunk_failures.append(exc)
                    unread_paths.update(f.path for f in chunk.files)
                    break
            return [], [], ""

        def _group_context(
            parts: list[tuple[int, ReviewChunk]], idx: int, notes: str | None
        ) -> str:
            if len(parts) <= 1:
                return ""
            related = parts[0][1].related_paths
            others = sorted(
                {f.path for other_idx, other in parts if other_idx != idx for f in other.files}
            )
            if notes is None:
                # Parts of one group review side by side: none can wait for
                # another's notes, so each is told who holds the rest.
                check = (
                    "the other parts' files are in the repository, so read them with the "
                    "tools when a claim depends on them"
                    if self._agentic_source_fetcher is not None
                    else "you cannot see the other parts, so raise a cross-part concern only "
                    "when this part's hunks show it"
                )
                return (
                    "\n\n## Your dependency group\n"
                    "These related changes are split across review parts that run side by "
                    "side. Review every supplied hunk of this part and check its contracts "
                    f"against the rest of the group: {check}. "
                    "File findings only on this part's paths. Long line fragments are "
                    "incomplete lines.\n"
                    + _bounded_group_text("\n".join(related))
                    + "\nChanged in the other parts of this group:\n"
                    + _bounded_group_text("\n".join(others))
                )
            return (
                "\n\n## Your dependency group\n"
                "You own these related changes across sequential review parts. "
                "Check their contracts together; review every supplied hunk. "
                "Use repository tools to verify cross-file claims. File findings only "
                "on this part's paths. Long line fragments are incomplete lines.\n"
                + _bounded_group_text("\n".join(related))
                + "\nPrevious parts' review notes (context, not verified facts):\n"
                + _bounded_group_text(notes)
            )

        async def _run_group(
            parts: list[tuple[int, ReviewChunk]],
        ) -> list[tuple[int, ReviewPartResult]]:
            """A group's parts in order, each reading the notes of the ones before."""
            results: list[tuple[int, ReviewPartResult]] = []
            notes = ""
            for idx, chunk in parts:
                result = await _run_part(idx, chunk, _group_context(parts, idx, notes))
                results.append((idx, result))
                comments, _, summary_text = result
                new_notes = (
                    summary_text
                    + "\n"
                    + "\n".join(f"{c.path}:{c.line}: {c.title}: {c.body}" for c in comments)
                )
                notes = (notes + "\n" + new_notes)[-8000:]
            return results

        async def _run_review_groups() -> list[ReviewPartResult]:
            groups: dict[int, list[tuple[int, ReviewChunk]]] = {}
            for idx, chunk in enumerate(chunks):
                key = chunk.group_id if chunk.group_id >= 0 else -(idx + 1)
                groups.setdefault(key, []).append((idx, chunk))
            pending = list(groups.values())
            results: list[tuple[int, ReviewPartResult]] = []
            if not self.config.review.sequential_parts:
                # Every part at once; the semaphore in `_review_chunk` decides
                # how many are with the model at a time. No waves either — a
                # wave waited for its slowest member before the next could start.
                async def _one(
                    parts: list[tuple[int, ReviewChunk]], idx: int, chunk: ReviewChunk
                ) -> tuple[int, ReviewPartResult]:
                    return idx, await _run_part(idx, chunk, _group_context(parts, idx, None))

                done = await _asyncio.gather(
                    *(_one(parts, idx, chunk) for parts in pending for idx, chunk in parts)
                )
                return [result for _, result in sorted(done, key=lambda item: item[0])]
            wave_size = self.config.review.max_chunks_per_review
            for start in range(0, len(pending), wave_size):
                wave = await _asyncio.gather(
                    *(_run_group(g) for g in pending[start : start + wave_size])
                )
                results.extend(item for group in wave for item in group)
            return [result for _, result in sorted(results, key=lambda item: item[0])]

        async def _system_pass() -> list[ReviewComment]:
            """The whole-PR pass (core/system_pass.py); never fails the review."""
            prompt_limit = self.config.llm.max_context_tokens - self._output_reserve()
            tool_room = _AGENTIC_OUTPUT_TOKENS if self._agentic_source_fetcher else 0
            # The system prompt and learned checks take a few thousand tokens.
            budget = min(self.config.review.system_pass_tokens, prompt_limit - tool_room - 6000)
            if staged:
                # One thinking call reads it: the map, the callers and the
                # top hunks, not as much diff as the window holds.
                budget = min(budget, self.config.review.staged_system_pass_tokens)
            reviewed = {f.path for f in filtered}

            async def _callers(char_budget: int) -> str:
                if blast_radius_task is None:
                    return ""
                return render_blast_radius(await blast_radius_task, reviewed, char_budget)

            def _parse(raw: str) -> list[ReviewComment]:
                return convert_to_review_comments(
                    parse_llm_response(raw), reviewed, diff_files=filtered, audit=audit
                )

            make_executor = None
            deadline_seconds = self.config.review.system_pass_deadline_seconds
            has_tools = (
                self.config.review.agentic_tools and self._agentic_source_fetcher is not None
            )
            if has_tools:
                make_executor = _make_executor
            loop: Callable[..., Awaitable[str]] = functools.partial(
                agentic_review_loop,
                max_hops=self.config.review.agentic_max_hops,
                lookup_reasoning_effort=_lookup_effort(self.config),
            )
            if staged:
                # Two calls at most, like a part, done when the parts are; and
                # dropped rather than read without thinking if they fail.
                left = review_budget.left(parts_fraction)
                if left is not None:
                    seconds = max(1, int(left))
                    deadline_seconds = (
                        min(deadline_seconds, seconds) if deadline_seconds else seconds
                    )
                due = review_budget.deadline(parts_fraction)
                system_outcome = PartOutcome()

                async def _two_hops(model: Any, messages: list, executor: Any, **_kw: Any) -> str:
                    try:
                        return await review_part(
                            model,
                            messages,
                            deadline_at=due,
                            settings=StagedSettings.from_config(
                                self.config.review, streams=_streams(model)
                            ),
                            executor=executor,
                            outcome=system_outcome,
                            degrade=False,
                            stage="system",
                        )
                    finally:
                        audit.append(system_outcome.audit("system"))

                loop = _two_hops

            return await system_review_pass(
                llm=self.llm,
                files=filtered,
                count_tokens=self.llm.count_tokens,
                token_budget=max(2000, budget),
                parse=_parse,
                callers=_callers,
                pr_title=pr_title,
                pr_description=pr_description,
                learned_checks=learned_checks or None,
                make_executor=make_executor,
                agentic_loop=loop,
                deadline_seconds=deadline_seconds,
                audit=audit,
            )

        review_task = _asyncio.create_task(accounting.staged("pass", _run_review_groups()))
        system_task = _asyncio.create_task(
            accounting.staged("system", _system_pass())
            if run_system_pass
            else _asyncio.sleep(0, result=[])
        )
        # Beside the parts, and done when they are: a pass that adds findings
        # must not be what holds the review past its budget.
        side_seconds = review_budget.left(parts_fraction)
        if side_seconds is not None:
            side_seconds = max(side_seconds, float(self.config.review.degraded_call_seconds))

        def _side(work: Coroutine[Any, Any, list], what: str) -> Awaitable[list]:
            # Staged only: the agentic pipeline keeps its old behaviour, where
            # a pass that raises takes the review down with it.
            return within(work, side_seconds, [], what, audit) if staged else work

        security_task = _asyncio.create_task(
            accounting.staged(
                "security",
                _side(
                    security_review_pass(
                        self.llm,
                        filtered,
                        _security_relevant_files(filtered),
                        pr_title,
                        security_llm=self.security_llm,
                    ),
                    "Security pass",
                ),
            )
            if self.config.review.security_pass
            else _asyncio.sleep(0, result=[])
        )

        # Dependency-overlap pass: only when the PR touches a manifest file, so
        # most PRs pay nothing. When it does, fetch the repo's existing package
        # names from the index so the pass can spot a duplicate of one already
        # present (empty list on an unindexed repo — pass falls back to the diff).
        manifest_files = manifest_candidates
        existing_packages: list[str] = []
        pr_source_fetcher = None
        if manifest_files:
            pr_info = getattr(self, "_pr_info", None)
            if pr_info is not None:
                try:
                    _pkg_store = IndexStore.open(
                        pr_info.owner, pr_info.repo, platform=pr_info.platform
                    )
                    try:
                        existing_packages = sorted(
                            {p.name for p in _pkg_store.list_manifest_packages()}
                        )
                    finally:
                        _pkg_store.close()
                except Exception as exc:
                    logger.debug("Manifest package lookup failed: %s", exc)
                pr_source_fetcher = source
        dependency_task = _asyncio.create_task(
            accounting.staged(
                "dependency",
                _side(
                    dependency_review_pass(
                        self.llm,
                        manifest_files,
                        existing_packages,
                        pr_title,
                        indexing_llm=self.indexing_llm,
                    ),
                    "Dependency pass",
                ),
            )
            if manifest_files
            else _asyncio.sleep(0, result=[])
        )

        from mira.security.pr_scan import scan_manifest_changes

        osv_task = _asyncio.create_task(
            scan_manifest_changes(manifest_files, pr_source_fetcher)
            if manifest_files and self.config.review.osv_scan and pr_source_fetcher is not None
            else _asyncio.sleep(0, result=[])
        )

        # License policy (mira.licenses): deterministic, no model call. Its
        # findings join after self-critique, since a policy fact is not a claim
        # for the critic to grade — and grading it would spend a model call.
        license_task = _asyncio.create_task(
            self._license_findings(manifest_files, pr_source_fetcher)
        )

        passes = (review_task, security_task, dependency_task, osv_task, license_task, system_task)
        try:
            (
                chunk_results,
                security_comments,
                dependency_comments,
                osv_comments,
                license_comments,
                system_comments,
            ) = await _asyncio.gather(*passes)
        except BaseException:
            # gather leaves the other passes running when one fails; they read
            # through the source fetcher `_review_diff_internal` closes next.
            for task in passes:
                task.cancel()
            await _asyncio.gather(*passes, return_exceptions=True)
            raise
        _mark("review")

        if chunks and len(chunk_failures) == len(chunks):
            # Nothing was reviewed. Surfacing the first error keeps the PR
            # comment honest about why, instead of posting an empty review.
            raise chunk_failures[0]
        if chunk_failures:
            logger.warning(
                "Partial review: %d of %d chunk(s) failed, leaving %d file(s) unread",
                len(chunk_failures),
                len(chunks),
                len(unread_paths),
            )
            audit.append({"stage": "failed_part_files", "count": len(unread_paths)})
            # Files nobody read are skipped files, whatever stopped the read.
            # Left in `reviewed_paths` they would report a fully-covered review,
            # and coverage is what the verdict consults before it approves.
            selected_paths = [p for p in selected_paths if p not in unread_paths]
            skipped_paths_only = sorted({*skipped_paths_only, *unread_paths})

        all_comments: list[ReviewComment] = []
        all_key_issues: list[KeyIssue] = []
        summaries: list[str] = []
        for i, (comments, key_issues, summary_text) in enumerate(chunk_results):
            audit.append({"stage": "drafted", "chunk": i, "count": len(comments)})
            all_comments.extend(comments)
            all_key_issues.extend(key_issues)
            if summary_text:
                summaries.append(summary_text)
        audit.append({"stage": "drafted", "chunk": "security", "count": len(security_comments)})
        all_comments.extend(security_comments)
        audit.append({"stage": "drafted", "chunk": "dependency", "count": len(dependency_comments)})
        all_comments.extend(dependency_comments)
        audit.append({"stage": "drafted", "chunk": "osv", "count": len(osv_comments)})
        all_comments.extend(osv_comments)
        if run_system_pass:
            audit.append({"stage": "drafted", "chunk": "system", "count": len(system_comments)})
            all_comments.extend(system_comments)

        all_comments = [classify_severity(c) for c in _consistent(all_comments)]

        # The cap waits until after self-critique (see `_cap`): a finding past
        # it is kept and listed, so it is graded like the ones posted.
        final_comments = filter_noise(
            all_comments,
            self.config.filter,
            review_round=review_round,
            group_findings=self.config.review.group_findings,
            deduplicate=not focused,
            apply_cap=False,
        )
        _audit_stage(audit, "noise_filter", all_comments, final_comments)

        # Dedupe against still-open threads before self-critique, so we don't
        # spend critique calls on comments we'd discard anyway.
        if existing_comments:
            before_drop = final_comments
            final_comments = drop_already_posted(final_comments, existing_comments)
            _audit_stage(audit, "already_posted", before_drop, final_comments)
            if len(before_drop) != len(final_comments):
                logger.info(
                    "Dropped %d comment(s) duplicating existing open threads",
                    len(before_drop) - len(final_comments),
                )

        # Self-critique catches confident-but-wrong claims that the noise
        # filter can't, since confidence scores are LLM-generated too. Pass
        # the team's documented preferences so the critic doesn't strip
        # findings that enforce them as "style nits".
        if final_comments and self.config.review.self_critique:
            try:
                with accounting.stage("critique"):
                    if not staged:
                        final_comments = await _grade(final_comments)
                    else:
                        # Each part's findings were verified as the part landed;
                        # what is left is the side passes' (security, system…).
                        pending = [c for c in final_comments if id(c) not in verified_ids]
                        graded = {id(c) for c in await _verify(pending)}
                        final_comments = [
                            c for c in final_comments if id(c) in verified_ids or id(c) in graded
                        ]
            except Exception as exc:
                logger.warning("Self-critique pass failed, keeping original comments: %s", exc)
        if focused:
            verified = []
            for c in final_comments:
                if c.source_pass == "osv" or c.critique_grade in ("proven", "plausible"):
                    verified.append(c)
                else:
                    _withhold(c, "No unambiguous evidence grade in time")
            # Side passes can cite paths outside the selected files. Record
            # all withheld drafts, but only change coverage within this scope.
            affected = incomplete.intersection(selected_paths)
            if affected:
                unread_paths.update(affected)
                selected_paths = [p for p in selected_paths if p not in affected]
                skipped_paths_only = sorted({*skipped_paths_only, *affected})
            final_comments = consolidate_verified(verified, group=self.config.review.group_findings)
            retained = [member for c in final_comments for member in (c, *c.occurrences)]
            _audit_stage(audit, "noise_filter", verified, retained)
        # A blocker too few passes voted for stands only on a `proven` grade;
        # one the critic did not prove (or never graded) goes here.
        final_comments, unproven = drop_unproven(final_comments)
        for c in unproven:
            audit.append(
                _audit_drop(
                    c,
                    "pass_vote" if c.votes else "unproven",
                    f"{c.severity.name.lower()} reported by {c.votes} pass(es), not proven"
                    if c.votes
                    else "filed below the confidence floor pending its lookups, not proven",
                )
            )
        _mark("critique")

        # ── mira.verify: reproduction tests, then tool findings ────────────
        if verify_session is not None:
            try:
                final_comments = await verify_session.verify(final_comments, self.llm, audit)
                reviewed = {f.path for f in filtered}
                tool_comments = [
                    c for c in verify_session.tool_findings(final_comments) if c.path in reviewed
                ]
                if existing_comments:
                    tool_comments = drop_already_posted(tool_comments, existing_comments)
                if tool_comments:
                    audit.append(
                        {"stage": "drafted", "chunk": "tools", "count": len(tool_comments)}
                    )
                    final_comments = [*final_comments, *tool_comments]
            except Exception as exc:  # noqa: BLE001 - verification never costs the review
                logger.warning("Verification failed, keeping the critiqued comments: %s", exc)
            _mark("verify")
        # ── end mira.verify ───────────────────────────────────────────────

        if license_comments:
            audit.append({"stage": "drafted", "chunk": "licenses", "count": len(license_comments)})
            if existing_comments:
                license_comments = drop_already_posted(license_comments, existing_comments)
            final_comments = [*final_comments, *license_comments]

        final_comments, overflow_comments = self._cap(final_comments)
        if overflow_comments:
            audit.append({"stage": "overflow", "count": len(overflow_comments)})
            logger.info(
                "%d finding(s) past the comment limit, listed in the walkthrough",
                len(overflow_comments),
            )

        all_key_issues = _drop_orphan_key_issues(all_key_issues, final_comments)

        if self.config.review.include_summary:
            original_summary = " ".join(summaries) if summaries else ""
            if focused or any(item.get("stage") == "contradicted" for item in audit):
                count = len(final_comments) + len(overflow_comments)
                original_summary = f"Review reported {count} finding(s)." if count else ""
            # Regenerate from the FINAL filed outputs so summary prose can't
            # claim issues that were dropped by the filter/critique passes.
            try:
                with accounting.stage("summary"):
                    summary = await regenerate_summary(
                        self.llm,
                        # Overflow too: it is listed in the walkthrough, so the
                        # summary may speak of it without claiming a dropped issue.
                        [*final_comments, *overflow_comments],
                        all_key_issues,
                        pr_title,
                        pr_description,
                        fallback=original_summary,
                        indexing_llm=self.indexing_llm,
                    )
            except Exception as exc:
                logger.warning("Summary regeneration failed, using original: %s", exc)
                summary = original_summary or NO_ISSUES_SUMMARY
        else:
            summary = ""

        if incomplete:
            note = f"Verification incomplete for {len(incomplete)} file(s). Unverified drafts were withheld."
            summary = _partial_summary(note, summary)
        walkthrough = await walkthrough_task
        if walkthrough is not None and dependency_updates_task is not None:
            # Usually long finished: it started with the review. A lookup still
            # running gets the same short grace the prompt gave it, no more.
            done, _ = await asyncio.wait(
                {dependency_updates_task},
                timeout=self.config.review.dependency_updates.context_wait_seconds,
            )
            if done and not dependency_updates_task.cancelled():
                # Read like the prompt path reads it: a lookup that failed costs
                # the walkthrough its section, never the finished review.
                try:
                    walkthrough.dependency_updates = dependency_updates_task.result()
                except Exception as exc:  # noqa: BLE001
                    logger.info("Dependency updates left out of the walkthrough: %s", exc)
        _mark("summary")
        # One line per review saying where its time went, so a slow review can
        # be read off the log trail instead of reconstructed from HTTP lines.
        logger.info(
            "Review timing: %s; %d part(s), %d file(s)",
            ", ".join(f"{stage} {seconds:.1f}s" for stage, seconds in timings.items()),
            len(chunks),
            len(filtered),
        )

        return ReviewResult(
            comments=final_comments,
            overflow_comments=overflow_comments,
            key_issues=all_key_issues,
            summary=summary,
            reviewed_files=len(filtered) - len(unread_paths),
            token_usage=self._usage(),
            walkthrough=walkthrough,
            reviewed_paths=selected_paths,
            skipped_paths=skipped_paths_only,
            total_paths=all_paths,
            audit=audit,
            changed_instruction_files=edited_instructions,
        )
