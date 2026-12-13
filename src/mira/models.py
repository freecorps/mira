"""Shared data models for Mira."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any

WALKTHROUGH_MARKER = "<!-- mira-walkthrough -->"


class FileChangeType(enum.Enum):
    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"
    RENAMED = "renamed"


class Severity(enum.IntEnum):
    """Review comment severity, ordered from most to least severe."""

    BLOCKER = 4
    WARNING = 3
    SUGGESTION = 2
    NITPICK = 1

    @classmethod
    def from_str(cls, value: str) -> Severity:
        mapping = {
            "blocker": cls.BLOCKER,
            "critical": cls.BLOCKER,
            "error": cls.BLOCKER,
            "warning": cls.WARNING,
            "warn": cls.WARNING,
            "suggestion": cls.SUGGESTION,
            "suggest": cls.SUGGESTION,
            "nitpick": cls.NITPICK,
            "nit": cls.NITPICK,
            "style": cls.NITPICK,
        }
        normalized = value.strip().lower()
        if normalized in mapping:
            return mapping[normalized]
        return cls.SUGGESTION

    @property
    def emoji(self) -> str:
        return {
            Severity.BLOCKER: "\U0001f6d1",  # stop sign
            Severity.WARNING: "\u26a0\ufe0f",  # warning
            Severity.SUGGESTION: "\U0001f4a1",  # light bulb
            Severity.NITPICK: "\U0001f4ac",  # speech bubble
        }[self]


@dataclass
class HunkInfo:
    """A single diff hunk within a file."""

    source_start: int
    source_length: int
    target_start: int
    target_length: int
    content: str


@dataclass
class FileDiff:
    """Parsed diff for a single file."""

    path: str
    change_type: FileChangeType
    hunks: list[HunkInfo] = field(default_factory=list)
    language: str = ""
    old_path: str | None = None
    is_binary: bool = False
    added_lines: int = 0
    deleted_lines: int = 0

    @property
    def total_changes(self) -> int:
        return self.added_lines + self.deleted_lines


class PartialDiff(str):
    """Unified diff with provider-reported omissions, scoped to this fetch.

    Existing text consumers only see actual hunks. Keep the metadata on
    the response so concurrent fetches cannot overwrite one another.
    """

    omitted: tuple[FileDiff, ...]

    def __new__(cls, text: str, omitted: tuple[FileDiff, ...] = ()) -> PartialDiff:
        value = super().__new__(cls, text)
        value.omitted = omitted
        return value


@dataclass
class PatchSet:
    """A collection of file diffs representing a PR's changes."""

    files: list[FileDiff] = field(default_factory=list)

    @property
    def total_files(self) -> int:
        return len(self.files)

    @property
    def total_additions(self) -> int:
        return sum(f.added_lines for f in self.files)

    @property
    def total_deletions(self) -> int:
        return sum(f.deleted_lines for f in self.files)


def build_review_stats(comments: list[ReviewComment]) -> dict[Severity, int]:
    """Count review comments grouped by severity.

    Returns a mapping of severity → count, only including severities with > 0 comments.
    """
    counts: dict[Severity, int] = {}
    for c in comments:
        counts[c.severity] = counts.get(c.severity, 0) + 1
    return counts


@dataclass
class KeyIssue:
    """A critical issue highlighted for human reviewers."""

    issue: str
    path: str
    line: int


@dataclass
class ReviewComment:
    """A single review comment to post."""

    path: str
    line: int
    end_line: int | None
    severity: Severity
    category: str
    title: str
    body: str
    confidence: float
    suggestion: str | None = None
    agent_prompt: str | None = None
    # Verbatim diff snippet used by self-critique; stripped before posting.
    existing_code: str = ""
    # Which pipeline pass produced this ("main", "security", or "osv") — lets eval
    # artifacts attribute FP share per pass. Not posted anywhere.
    source_pass: str = "main"
    # Stable ID persisted before the inline comment is posted. Providers embed
    # this as a hidden marker so later replies/reactions retain provenance.
    finding_id: str = ""
    # Provider-populated thread/discussion ID when the post response exposes it.
    platform_thread_id: str = ""
    # The same problem found at other locations (same category, near-identical
    # title and body). One posted comment carries the whole group, so a pattern
    # repeated across five files spends one slot of the comment cap instead of
    # five; each occurrence is still persisted as its own finding, pointing at
    # this one.
    occurrences: list[ReviewComment] = field(default_factory=list)
    # Shuffled multi-pass review (core/multipass.py): how many of the part's
    # passes reported this finding, out of how many landed. 0/0 when the part
    # ran one pass. Persisted with the finding so acceptance can be read per
    # vote count when tuning `review.pass_vote_threshold`.
    votes: int = 0
    vote_passes: int = 0
    # Set on a blocker that fewer passes than the threshold reported: the vote
    # alone would drop it, so it is kept only if self-critique grades it
    # `proven`. Cleared by the critic when it does; never posted.
    require_proven: bool = False
    # The critic's evidence grade for a comment it kept (proven / plausible),
    # "" when no critique ran. Verification reads it: a finding the critic only
    # found plausible and a test then failed to reproduce is dropped, not kept.
    critique_grade: str = ""
    # The lookups the staged reviewer asked for while filing this finding's
    # part, with their results (core/staged_review.py): what self-critique
    # grades it with, beside the hunk and the code around it. Never posted.
    evidence: str = ""
    # What running a reproduction test said about this finding (mira.verify),
    # or None when none was run.
    verification: FindingVerification | None = None


@dataclass
class FindingVerification:
    """The outcome of running a reproduction test for one finding.

    ``outcome`` is ``reproduced`` (the test failed with the marker its
    assertion carries), ``not_reproduced`` (it passed, every run, in a harness
    that proved it reports failures), or ``inconclusive`` (anything else: it
    could not be written, built or run, it was flaky, it timed out).
    """

    outcome: str
    reason: str = ""
    test_path: str = ""
    test_code: str = ""
    # Redacted tail of the runner's output, for the collapsed block.
    output: str = ""
    runner: str = ""
    duration_seconds: float = 0.0
    # Severity before a `not_reproduced` downgrade, so the note can say so.
    original_severity: str = ""


def _format_stats_breakdown(stats: dict[Severity, int]) -> str:
    """Format severity counts as a parenthetical breakdown, e.g. ' (1 blocker, 2 warnings)'."""
    labels = {
        Severity.BLOCKER: "blocker",
        Severity.WARNING: "warning",
        Severity.SUGGESTION: "suggestion",
        Severity.NITPICK: "nitpick",
    }
    items: list[str] = []
    for sev in (Severity.BLOCKER, Severity.WARNING, Severity.SUGGESTION, Severity.NITPICK):
        count = stats.get(sev, 0)
        if count:
            name = labels[sev]
            items.append(f"{sev.emoji} {count} {name}{'s' if count != 1 else ''}")
    return f" ({', '.join(items)})" if items else ""


@dataclass
class WalkthroughConfidenceScore:
    """Confidence score for merge readiness."""

    score: int
    label: str
    reason: str


@dataclass
class WalkthroughEffort:
    """Review effort estimate for a PR."""

    level: int
    label: str
    minutes: int


@dataclass
class WalkthroughFileEntry:
    """A single file entry in the walkthrough summary."""

    path: str
    change_type: FileChangeType
    description: str
    group: str = ""


@dataclass
class WalkthroughResult:
    """Result of the PR walkthrough generation."""

    summary: str = ""
    file_changes: list[WalkthroughFileEntry] = field(default_factory=list)
    effort: WalkthroughEffort | None = None
    confidence_score: WalkthroughConfidenceScore | None = None
    sequence_diagram: str | None = None
    # `mira.dependency_updates.DependencyUpdate`s, attached once the review is
    # done; rendered as the "Dependency updates" section.
    dependency_updates: list[Any] = field(default_factory=list)

    def to_markdown(
        self,
        bot_name: str = "miracodeai",
        review_stats: dict[Severity, int] | None = None,
        existing_issues: int = 0,
        blast_radius: list[dict] | None = None,
        reviewed_files: int = 0,
        total_comments: int = 0,
        key_issues: list[KeyIssue] | None = None,
        in_progress: bool = False,
        skipped_paths: list[str] | None = None,
        total_paths: list[str] | None = None,
        index_was_empty: bool = False,
        dashboard_url: str = "",
        overlaps: list[OverlapFinding] | None = None,
        failure_notice: str | None = None,
        overflow: list[ReviewComment] | None = None,
        overflow_limit: int = 0,
        pr_url: str = "",
        head_sha: str = "",
        changed_instruction_files: list[str] | None = None,
    ) -> str:
        """Render as a markdown PR comment.

        ``overflow`` is the findings past the comment cap, listed in a
        collapsible "More findings" section with links built from ``pr_url``
        and ``head_sha``. ``changed_instruction_files`` are `.mira/REVIEW.md`
        files the pull request edits, which this review did not apply.
        """
        parts = [WALKTHROUGH_MARKER, "## Mira PR Walkthrough", ""]
        parts.append(self.summary)

        if self.sequence_diagram:
            diagram = self.sequence_diagram.strip()
            # _sanitize_mermaid has already quoted labels with dots/slashes;
            # re-quoting here would reintroduce the nested-quote bug.
            if diagram and any(
                diagram.startswith(k) for k in ("graph ", "flowchart ", "sequenceDiagram")
            ):
                parts.append("")
                parts.append("```mermaid")
                parts.append(diagram)
                parts.append("```")

        if self.confidence_score:
            cs = self.confidence_score
            score = cs.score
            filled = "\u25c9" * score  # ◉
            empty = "\u25cb" * (5 - score)  # ○
            label = cs.label if cs.label else ""
            parts.append("")
            parts.append(
                f"<details>\n"
                f"<summary><b>Confidence: {score}/5</b> &nbsp; {filled}{empty} &nbsp; {label}</summary>\n"
            )
            if cs.reason:
                parts.append(f"- {cs.reason}")
            if key_issues:
                parts.append("")
                parts.append("**Key files to review:**")
                for ki in key_issues:
                    parts.append(f"- `{ki.path}:{ki.line}` — {ki.issue}")
            parts.append("")
            parts.append("</details>")

        if overlaps:
            _kind_label = {
                "merge_conflict": "merge-conflict risk",
                "duplicate_effort": "duplicate effort",
                "both": "duplicate effort + merge-conflict risk",
            }
            parts.append("")
            parts.append(
                "> **⚠️ Potential overlap with other open PRs** — these may be stepping on this one:"
            )
            parts.append(">")
            for ov in overlaps:
                label = _kind_label.get(ov.kind, ov.kind)
                link = f"[#{ov.pr_number}]({ov.url})" if ov.url else f"#{ov.pr_number}"
                line = f"> - {link} ({label}) — {ov.reason}"
                if ov.shared_files:
                    shown = ", ".join(f"`{p}`" for p in ov.shared_files[:3])
                    if len(ov.shared_files) > 3:
                        shown += f" +{len(ov.shared_files) - 3} more"
                    line += f" Shared: {shown}"
                parts.append(line)
            parts.append("")

        if self.dependency_updates:
            from mira.dependency_updates.render import walkthrough_section

            parts.extend(walkthrough_section(self.dependency_updates))

        if blast_radius:
            parts.append("")
            total_refs = sum(len(e.get("files", [])) for e in blast_radius)
            repo_count = len(blast_radius)
            header = f"{'repository' if repo_count == 1 else 'repositories'}"

            parts.append(
                f"> **Blast Radius** \u2014 {repo_count} dependent {header}, {total_refs} total references"
            )
            parts.append(">")
            for entry in blast_radius:
                repo = entry.get("repo", "")
                files = entry.get("files", [])
                parts.append(
                    f"> `{repo}` \u2014 {len(files)} reference{'s' if len(files) != 1 else ''}"
                )
            parts.append("")

        if in_progress:
            parts.append("")
            parts.append("*\u23f3 Code review in progress\u2026*")
        else:
            stats_parts: list[str] = []
            if reviewed_files:
                stats_parts.append(
                    f"{reviewed_files} file{'s' if reviewed_files != 1 else ''} reviewed"
                )
            if total_comments:
                comment_detail = _format_stats_breakdown(review_stats) if review_stats else ""
                stats_parts.append(
                    f"{total_comments} comment{'s' if total_comments != 1 else ''}{comment_detail}"
                )
            if existing_issues:
                stats_parts.append(
                    f"{existing_issues} unresolved thread{'s' if existing_issues != 1 else ''}"
                )
            if stats_parts:
                separator = " \u00b7 "
                parts.append("")
                parts.append(f"*{separator.join(stats_parts)}*")

        if overflow and not in_progress:
            from mira.core.grouping import render_overflow_section

            parts.append("")
            parts.append(
                render_overflow_section(
                    overflow, pr_url=pr_url, sha=head_sha, max_comments=overflow_limit
                )
            )

        if changed_instruction_files and not in_progress:
            shown = ", ".join(f"`{p}`" for p in changed_instruction_files[:5])
            if len(changed_instruction_files) > 5:
                shown += f" +{len(changed_instruction_files) - 5} more"
            parts.append("")
            parts.append(
                f"> 📝 **Review instructions changed** — this pull request edits {shown}. "
                "Mira reviewed it with the version on the base branch; the new "
                "instructions apply to reviews after it is merged."
            )

        if skipped_paths and not in_progress:
            total = len(total_paths) if total_paths else (reviewed_files + len(skipped_paths))
            shown = min(8, len(skipped_paths))
            parts.append("")
            parts.append("---")
            parts.append("")
            parts.append(f"### \ud83d\udccb Reviewed {reviewed_files} of {total} files")
            parts.append("")
            parts.append(
                "Some files could not be fully reviewed after this run "
                "(failed review parts or configured limits). To retry the remaining files, "
                f"comment `@{bot_name} review-rest` on this PR."
            )
            parts.append("")
            parts.append("**Skipped:**")
            for p in skipped_paths[:shown]:
                parts.append(f"- `{p}`")
            if len(skipped_paths) > shown:
                parts.append(f"- _\u2026and {len(skipped_paths) - shown} more_")

        if index_was_empty and not in_progress:
            parts.append("")
            parts.append("---")
            parts.append("")
            link = f"[Mira dashboard]({dashboard_url})" if dashboard_url else "the Mira dashboard"
            parts.append(
                f"> 💡 **This review will be more accurate after indexing.** "
                f"This repo hasn't been indexed yet, so the review is based on "
                f"the diff plus on-demand file lookups. Visit {link} to index "
                f"this repo — Mira will then know about callers, dependents, "
                f"and cross-repo impact."
            )

        if failure_notice:
            parts.append("")
            parts.append("---")
            parts.append("")
            parts.append(
                "<details>\n<summary><b>❌ Review failed</b> — click for details</summary>\n"
            )
            parts.append("")
            parts.append(failure_notice)
            parts.append("")
            parts.append("</details>")

        parts.append("")
        parts.append("---")
        parts.append(
            f"> Comment `@{bot_name} help` to get the list of available commands and usage tips."
        )

        return "\n".join(parts)


@dataclass
class ThreadDecision:
    """Per-thread resolution decision from dry-run."""

    thread_id: str
    path: str
    line: int
    body: str
    fixed: bool


@dataclass
class ReviewResult:
    """The complete result of a review."""

    comments: list[ReviewComment] = field(default_factory=list)
    key_issues: list[KeyIssue] = field(default_factory=list)
    summary: str = ""
    reviewed_files: int = 0
    skipped_reason: str | None = None
    token_usage: dict[str, int | float] = field(default_factory=dict)
    walkthrough: WalkthroughResult | None = None
    thread_decisions: list[ThreadDecision] = field(default_factory=list)
    # Surfaced in the walkthrough banner so @miracodeai review-rest can target the rest.
    reviewed_paths: list[str] = field(default_factory=list)
    skipped_paths: list[str] = field(default_factory=list)
    total_paths: list[str] = field(default_factory=list)
    # Diagnostic trail: per-chunk draft counts and every comment dropped by a
    # filter/critique stage, so a benchmark run can show whether a missed
    # finding was never drafted or drafted-then-dropped. Not posted anywhere.
    audit: list[dict] = field(default_factory=list)
    # Severities of findings from earlier rounds whose threads are still open
    # after this pass verified them. An approval has to answer for them too.
    open_prior_severities: list[str] = field(default_factory=list)
    # Findings past `filter.max_comments`: not posted inline, but listed in the
    # walkthrough, persisted, and counted by the verdict and the status — a cap
    # is a noise control on what is posted, never a reason to forget a finding.
    overflow_comments: list[ReviewComment] = field(default_factory=list)
    # `.mira/REVIEW.md` files this pull request changes. The review read the
    # base branch's version; the walkthrough says the new one applies after merge.
    changed_instruction_files: list[str] = field(default_factory=list)

    @property
    def all_findings(self) -> list[ReviewComment]:
        """Every finding of the review, posted inline or listed in the walkthrough.

        What a decision about the pull request (verdict, status, exit code) must
        count. ``comments`` is only what was posted inline.
        """
        return [*self.comments, *self.overflow_comments]


@dataclass
class PRInfo:
    """Metadata about a pull request."""

    title: str
    description: str
    base_branch: str
    head_branch: str
    url: str
    number: int
    owner: str
    repo: str
    # Immutable commit at the base of this review. Providers may leave it empty
    # when their API does not expose it; head_sha still anchors the event.
    base_sha: str = ""
    # Round 2+ reviews diff against last_reviewed_sha → head_sha; empty falls back to full diff.
    head_sha: str = ""
    # Hosting platform ("github" / "gitlab") — scopes per-PR review progress.
    platform: str = "github"
    # Platform login of the PR author; used to attribute review-quality stats
    # and surfaced (with avatar) in the activity dashboard.
    author: str = ""
    author_avatar_url: str = ""
    # Work-in-progress marker. Providers that cannot report it leave it False,
    # which the merge gate reads as "not a draft" — it never treats an unknown
    # draft state as a reason to approve, only the eligibility check consults it
    # and every other guard still applies.
    draft: bool = False


@dataclass
class FileChangeStat:
    """One file's contribution to a pull request.

    Per-file rather than a diff-wide total because two callers need to slice
    it: the merge gate discounts generated files from its size budget, and
    only per-file counts can tell a 4,000-line lockfile bump from a 4,000-line
    refactor.
    """

    path: str
    added_lines: int = 0
    deleted_lines: int = 0


@dataclass
class OpenPRRef:
    """Lightweight handle on another open PR in the same repo.

    Built from the GitHub "list pull requests" API — just enough to decide
    whether the PR is worth comparing against the one under review (without
    fetching its full diff up front).
    """

    number: int
    title: str
    body: str
    head_sha: str
    author: str
    draft: bool = False
    base_ref: str = ""
    head_ref: str = ""
    url: str = ""


@dataclass
class MergedPullRequest:
    """A pull request that landed, as digests and release notes read it.

    ``title`` and ``body`` are written by whoever opened the pull request and
    are untrusted: anything that puts them in front of a model frames them as
    data first. ``merged_at`` is epoch seconds (0.0 when the platform did not
    say). ``files`` is bounded by the caller and may be empty when the provider
    could not list them; an empty list reads as "unknown area", not as "touched
    nothing".
    """

    number: int
    title: str
    body: str = ""
    url: str = ""
    author: str = ""
    merged_at: float = 0.0
    merge_commit_sha: str = ""
    base_branch: str = ""
    labels: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    # The pull request's own revisions and branch, for replaying its review
    # (backtests) and recognising a revert/hotfix branch (escaped bugs).
    # Empty when the listing did not report them.
    head_branch: str = ""
    base_sha: str = ""
    head_sha: str = ""


@dataclass
class CommitInfo:
    """One commit on a branch, for digests and release notes.

    ``parents`` lets a caller walk the first-parent chain and tell a commit
    pushed straight to the branch from one that arrived inside a merge.
    ``date`` is the committer date in epoch seconds (0.0 when unknown).
    """

    sha: str
    message: str = ""
    author: str = ""
    date: float = 0.0
    url: str = ""
    parents: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)


@dataclass
class PRFingerprint:
    """A compact signature of a PR's changes, cached per repo.

    Populated for a PR the moment Mira reviews it (the diff is already in
    hand), so a later review of a *different* PR can compare against it with a
    cheap DB read instead of re-fetching this PR's files from GitHub.
    """

    pr_number: int
    head_sha: str
    title: str
    body: str
    paths: list[str] = field(default_factory=list)
    symbols: list[str] = field(default_factory=list)
    updated_at: float = 0.0


@dataclass
class OverlapFinding:
    """A confirmed overlap between the PR under review and another open PR."""

    pr_number: int
    url: str
    title: str
    # 'merge_conflict' (touch the same code) | 'duplicate_effort' (same goal)
    # | 'both'.
    kind: str
    reason: str
    confidence: float
    shared_files: list[str] = field(default_factory=list)


@dataclass
class UnresolvedThread:
    """An unresolved review thread authored by the bot."""

    thread_id: str
    path: str
    line: int
    body: str
    is_outdated: bool = False


@dataclass
class BotThreadRecord:
    """A review thread authored by the bot, resolved or not."""

    thread_id: str
    path: str
    line: int
    body: str
    is_resolved: bool
    is_outdated: bool = False
    platform_comment_id: int = 0
    positive_reactors: list[str] = field(default_factory=list)
    negative_reactors: list[str] = field(default_factory=list)


@dataclass
class PeerThreadComment:
    """One comment in another review bot's thread: the opening one or a reply."""

    author: str
    body: str
    created_at: float = 0.0


@dataclass
class PeerReviewThread:
    """A review thread opened by another review bot, with everything said in it.

    ``line`` is the thread's position at the pull request's head (0 once the
    code moved past it); ``original_line`` is its position at
    ``original_commit``, the commit the bot reviewed. ``resolved_by`` is the
    login that resolved it, when it is resolved.
    """

    thread_id: str
    author: str
    path: str
    line: int
    original_line: int
    body: str
    url: str = ""
    is_resolved: bool = False
    is_outdated: bool = False
    resolved_by: str = ""
    original_commit: str = ""
    created_at: float = 0.0
    replies: list[PeerThreadComment] = field(default_factory=list)


@dataclass
class PeerReviewSnapshot:
    """A pull request's final state and the peer-bot threads on it."""

    number: int
    state: str  # "open" | "closed" | "merged"
    url: str = ""
    title: str = ""
    head_sha: str = ""
    merged_at: float = 0.0
    closed_at: float = 0.0
    # The login the reading token acts as: its replies are Mira's, not evidence.
    viewer_login: str = ""
    threads: list[PeerReviewThread] = field(default_factory=list)


@dataclass
class ConversationMessage:
    """One message of a pull request conversation, for chat memory.

    ``is_bot`` is what the platform says about the author's account; whether
    the bot is Mira is decided by the caller, which knows Mira's names.
    """

    author: str
    body: str
    is_bot: bool = False
    comment_id: str = ""
    created_at: str = ""


@dataclass
class HumanReviewComment:
    """A review comment on a PR authored by a human (not the bot)."""

    path: str
    line: int
    body: str
    author: str


@dataclass
class FileHistoryEntry:
    """A commit that previously touched a file. Used by decision archaeology
    to give the review LLM context on why code exists before suggesting it
    be changed or removed."""

    sha: str
    message: str
    author: str
    date: str  # ISO-8601 timestamp from the GitHub API


@dataclass
class PathAuthorship:
    """One commit that touched one path, attributed to a platform account.

    Distinct from :class:`FileHistoryEntry`, which carries the commit's own
    author *name* — a string whoever made the commit chose. This carries the
    account the platform resolved the commit to, which is the only kind of
    identity worth ranking a person on. ``login`` is empty when the platform
    could not resolve one, and a caller that names people must drop those
    rather than fall back to the commit's own fields.
    """

    path: str
    login: str = ""
    sha: str = ""
    url: str = ""
    # Epoch seconds of the commit, for recency weighting.
    at: float = 0.0


@dataclass
class CommitChurn:
    """One commit on the default branch and the files it changed.

    Feeds the change-frequency heatmap: a file that keeps being edited is a
    hotspot candidate whether or not Mira reviewed the pull request that
    edited it. ``files`` carries per-file line counts where the platform
    reports them; a provider that only knows *which* files changed leaves the
    counts at zero, which still counts as a touch.
    """

    sha: str
    at: float = 0.0  # epoch seconds of the commit
    message: str = ""
    files: list[FileChangeStat] = field(default_factory=list)


@dataclass
class ReleaseRef:
    """A published release (or tag), used as a deployment proxy for DORA."""

    tag: str
    at: float = 0.0  # epoch seconds it was published
    url: str = ""
    kind: str = "release"  # "release" | "tag"


@dataclass
class ReviewChunk:
    """A chunk of files that fits within a single LLM context window."""

    files: list[FileDiff] = field(default_factory=list)
    token_estimate: int = 0
    group_id: int = -1
    related_paths: list[str] = field(default_factory=list)


@dataclass
class FeedbackEvent:
    """A recorded feedback signal on a review comment."""

    id: int
    pr_number: int
    pr_url: str
    comment_path: str
    comment_line: int
    comment_category: str
    comment_severity: str
    comment_title: str
    signal: str  # 'rejected' | 'accepted'
    actor: str
    created_at: float = 0.0


@dataclass
class LearnedRule:
    """A rule synthesised from accumulated feedback patterns."""

    id: int
    rule_text: str
    source_signal: str  # 'reject_pattern' | 'accept_pattern'
    category: str
    path_pattern: str  # e.g. 'tests/**' or '' for all
    sample_count: int
    active: bool = True
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass
class IssueInfo:
    """An issue or ticket a pull request claims to be about.

    Returned by a provider's ``get_issue``. The distinction that matters to the
    check reading it is between ``None`` — the platform answered and there is
    no such issue — and an exception, which means nobody could ask. Only the
    first is a statement about the pull request.
    """

    number: int
    title: str
    body: str
    state: str  # "open" | "closed" | "" when the platform does not say
    url: str
    labels: list[str] = field(default_factory=list)
    # Where it lives, for a cross-repository reference.
    owner: str = ""
    repo: str = ""


@dataclass
class CIJobFailure:
    """One failing CI job, with enough of its output to be evidence.

    ``step`` and ``excerpt`` are what turn "the build is red" into something a
    reader can act on without leaving the pull request. Both are text written
    by whatever ran in CI, which is to say by anyone who can open a pull
    request — so both are redacted and framed as untrusted data before they go
    anywhere near a model, and neither is ever parsed.
    """

    name: str
    # Provider's own id, for a follow-up fetch. Empty when it has none.
    job_id: str = ""
    conclusion: str = "failure"
    url: str = ""
    # The step or stage that failed, when the platform reports one.
    step: str = ""
    # Tail of the job's output. Already truncated by the provider to the
    # caller's budget; redaction happens at the check boundary.
    excerpt: str = ""
    # True when the provider could name the job but not read its output.
    log_unavailable: bool = False


@dataclass
class BlameRange:
    """Lines ``start..end`` (inclusive, at the blamed ref) last changed by ``sha``."""

    start: int
    end: int
    sha: str
