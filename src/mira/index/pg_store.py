"""PostgreSQL-backed index store — implements the same interface as IndexStore.

One shared database with `owner`/`repo` columns on every table for scoping.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any

from mira.analytics.persistence import HotspotStoreMixin
from mira.autofix.persistence import AutofixStoreMixin
from mira.checks.persistence import ChecksStoreMixin
from mira.db.sqltext import like_contains, like_prefix
from mira.feedback.evaluation import RuleEvaluation
from mira.feedback.models import FeedbackEventV2, LearningCandidate, ReviewFinding
from mira.feedback.provenance import finding_fingerprint, legacy_finding_id
from mira.gate.persistence import GateStoreMixin
from mira.index._store_shared import _StoreSharedMixin
from mira.index.store import (
    REVIEW_COST_COLUMNS,
    BlastRadiusEntry,
    DirectorySummary,
    ExternalRef,
    FeedbackEventRow,
    FileSummary,
    IndexStore,
    LearnedRuleRow,
    ReplyRow,
    ReviewCommentRow,
    ReviewContext,
    ReviewEvent,
    SymbolInfo,
)
from mira.models import PRFingerprint
from mira.triage.persistence import TriageStoreMixin

logger = logging.getLogger(__name__)

_PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    path TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    loc INTEGER NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, repo, path)
);

CREATE TABLE IF NOT EXISTS symbols (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    file_path TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'function',
    signature TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (owner, repo, file_path, name)
);

CREATE TABLE IF NOT EXISTS imports (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    source_path TEXT NOT NULL,
    target_path TEXT NOT NULL,
    PRIMARY KEY (owner, repo, source_path, target_path)
);

CREATE TABLE IF NOT EXISTS symbol_refs (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_symbol TEXT NOT NULL,
    target_path TEXT NOT NULL,
    target_symbol TEXT NOT NULL,
    PRIMARY KEY (owner, repo, source_path, source_symbol, target_path, target_symbol)
);

CREATE TABLE IF NOT EXISTS directories (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    path TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    file_count INTEGER NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, repo, path)
);

CREATE TABLE IF NOT EXISTS external_refs (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    file_path TEXT NOT NULL,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (owner, repo, file_path, kind, target)
);

CREATE TABLE IF NOT EXISTS review_events (
    id SERIAL PRIMARY KEY,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL DEFAULT 0,
    pr_title TEXT NOT NULL DEFAULT '',
    pr_url TEXT NOT NULL DEFAULT '',
    comments_posted INTEGER NOT NULL DEFAULT 0,
    blockers INTEGER NOT NULL DEFAULT 0,
    warnings INTEGER NOT NULL DEFAULT 0,
    suggestions INTEGER NOT NULL DEFAULT 0,
    files_reviewed INTEGER NOT NULL DEFAULT 0,
    lines_changed INTEGER NOT NULL DEFAULT 0,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    categories TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    author_avatar_url TEXT NOT NULL DEFAULT '',
    reviewed_paths TEXT NOT NULL DEFAULT '',
    -- Per-review totals of every model the review called: the input, the part
    -- of it served from the prompt cache, the output, and the estimated cost.
    -- `tokens_used` stays the plain prompt + completion total it always was.
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS review_comments (
    id SERIAL PRIMARY KEY,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    review_id INTEGER NOT NULL DEFAULT 0,
    pr_number INTEGER NOT NULL DEFAULT 0,
    pr_url TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL DEFAULT '',
    line INTEGER NOT NULL DEFAULT 0,
    severity TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    github_comment_id BIGINT NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pr_replies (
    id SERIAL PRIMARY KEY,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL DEFAULT 0,
    pr_url TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    author_avatar_url TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    comment_path TEXT NOT NULL DEFAULT '',
    comment_line INTEGER NOT NULL DEFAULT 0,
    github_comment_id BIGINT NOT NULL DEFAULT 0,
    in_reply_to_id BIGINT NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pr_fingerprints (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    paths TEXT NOT NULL DEFAULT '[]',
    symbols TEXT NOT NULL DEFAULT '[]',
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, repo, pr_number)
);

CREATE TABLE IF NOT EXISTS review_context (
    id SERIAL PRIMARY KEY,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS feedback_events (
    id SERIAL PRIMARY KEY,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL DEFAULT 0,
    pr_url TEXT NOT NULL DEFAULT '',
    comment_path TEXT NOT NULL DEFAULT '',
    comment_line INTEGER NOT NULL DEFAULT 0,
    comment_category TEXT NOT NULL DEFAULT '',
    comment_severity TEXT NOT NULL DEFAULT '',
    comment_title TEXT NOT NULL DEFAULT '',
    signal TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS review_findings (
    id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    review_id INTEGER NOT NULL DEFAULT 0,
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL DEFAULT 0,
    pr_url TEXT NOT NULL DEFAULT '',
    base_sha TEXT NOT NULL DEFAULT '',
    head_sha TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL DEFAULT '',
    start_line INTEGER NOT NULL DEFAULT 0,
    end_line INTEGER NOT NULL DEFAULT 0,
    symbol TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT '',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    suggestion TEXT NOT NULL DEFAULT '',
    detector TEXT NOT NULL DEFAULT '',
    prompt_model TEXT NOT NULL DEFAULT '',
    platform_comment_id TEXT NOT NULL DEFAULT '',
    platform_thread_id TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    presentation TEXT NOT NULL DEFAULT 'inline',
    primary_finding_id TEXT NOT NULL DEFAULT '',
    votes INTEGER NOT NULL DEFAULT 0,
    vote_passes INTEGER NOT NULL DEFAULT 0,
    verification TEXT NOT NULL DEFAULT '',
    verification_detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_pg_review_findings_comment
    ON review_findings(owner, repo, platform, platform_comment_id);
CREATE INDEX IF NOT EXISTS idx_pg_review_findings_pr
    ON review_findings(owner, repo, pr_number, path, start_line);

CREATE TABLE IF NOT EXISTS feedback_events_v2 (
    id BIGSERIAL PRIMARY KEY,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    finding_id TEXT REFERENCES review_findings(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    actor_role TEXT NOT NULL DEFAULT '',
    raw_text TEXT NOT NULL DEFAULT '',
    rationale TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    head_sha TEXT NOT NULL DEFAULT '',
    thread_state TEXT NOT NULL DEFAULT '',
    provenance_complete INTEGER NOT NULL DEFAULT 0,
    audit_json TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    UNIQUE(owner, repo, platform, source_event_id)
);

CREATE INDEX IF NOT EXISTS idx_pg_feedback_v2_finding
    ON feedback_events_v2(owner, repo, finding_id, created_at);

CREATE TABLE IF NOT EXISTS learning_candidates (
    id BIGSERIAL PRIMARY KEY,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    semantic_fingerprint TEXT NOT NULL,
    rule_text TEXT NOT NULL DEFAULT '',
    rationale TEXT NOT NULL DEFAULT '',
    scope_type TEXT NOT NULL DEFAULT 'repo',
    scope_value TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT '',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    synthesizer_version TEXT NOT NULL DEFAULT 'phase2-v1',
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    positive_examples_json TEXT NOT NULL DEFAULT '[]',
    negative_examples_json TEXT NOT NULL DEFAULT '[]',
    source_finding_id TEXT REFERENCES review_findings(id) ON DELETE SET NULL,
    source_feedback_id BIGINT REFERENCES feedback_events_v2(id) ON DELETE SET NULL,
    superseded_by_id BIGINT,
    cost_tokens INTEGER NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    UNIQUE(owner, repo, semantic_fingerprint, scope_type, scope_value)
);

CREATE INDEX IF NOT EXISTS idx_pg_learning_candidates_status
    ON learning_candidates(owner, repo, status, updated_at);

CREATE TABLE IF NOT EXISTS learned_rules (
    id SERIAL PRIMARY KEY,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    rule_text TEXT NOT NULL DEFAULT '',
    source_signal TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    path_pattern TEXT NOT NULL DEFAULT '',
    sample_count INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'approved',
    created_by TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    scope_type TEXT NOT NULL DEFAULT 'repo',
    scope_value TEXT NOT NULL DEFAULT '',
    origin_candidate_id BIGINT REFERENCES learning_candidates(id) ON DELETE SET NULL,
    rationale TEXT NOT NULL DEFAULT '',
    evidence_count INTEGER NOT NULL DEFAULT 0,
    effective_from DOUBLE PRECISION NOT NULL DEFAULT 0,
    disabled_at DOUBLE PRECISION,
    supersedes_rule_id INTEGER REFERENCES learned_rules(id) ON DELETE SET NULL,
    semantic_fingerprint TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

-- Phase 4 merge gate. Same columns as the SQLite schema, so the queries in
-- `mira.gate.persistence` run verbatim on both backends.
CREATE TABLE IF NOT EXISTS gate_decisions (
    id BIGSERIAL PRIMARY KEY,
    decision_key TEXT NOT NULL UNIQUE,
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    pr_number INTEGER NOT NULL DEFAULT 0,
    pr_url TEXT NOT NULL DEFAULT '',
    pr_author TEXT NOT NULL DEFAULT '',
    base_branch TEXT NOT NULL DEFAULT '',
    head_sha TEXT NOT NULL DEFAULT '',
    review_id INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'off',
    state TEXT NOT NULL DEFAULT 'skipped',
    risk_score INTEGER NOT NULL DEFAULT 0,
    risk_band TEXT NOT NULL DEFAULT 'low',
    policy_version TEXT NOT NULL DEFAULT '',
    request_changes INTEGER NOT NULL DEFAULT 0,
    inputs_json TEXT NOT NULL DEFAULT '{}',
    factors_json TEXT NOT NULL DEFAULT '[]',
    reasons_json TEXT NOT NULL DEFAULT '[]',
    capabilities_json TEXT NOT NULL DEFAULT '{}',
    delivery_state TEXT NOT NULL DEFAULT 'not_attempted',
    delivery_ref TEXT NOT NULL DEFAULT '',
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    overridden_by TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pg_gate_decisions_pr
    ON gate_decisions(owner, repo, pr_number, created_at);
CREATE INDEX IF NOT EXISTS idx_pg_gate_decisions_state
    ON gate_decisions(state, created_at);
CREATE INDEX IF NOT EXISTS idx_pg_gate_decisions_created
    ON gate_decisions(created_at);

CREATE TABLE IF NOT EXISTS gate_deliveries (
    id BIGSERIAL PRIMARY KEY,
    delivery_key TEXT NOT NULL UNIQUE,
    decision_key TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    pr_number INTEGER NOT NULL DEFAULT 0,
    head_sha TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'pending',
    ref TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pg_gate_deliveries_pr
    ON gate_deliveries(owner, repo, pr_number, head_sha);

CREATE TABLE IF NOT EXISTS gate_overrides (
    id BIGSERIAL PRIMARY KEY,
    override_key TEXT NOT NULL UNIQUE,
    decision_id BIGINT NOT NULL DEFAULT 0,
    decision_key TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    pr_number INTEGER NOT NULL DEFAULT 0,
    head_sha TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    previous_state TEXT NOT NULL DEFAULT '',
    new_state TEXT NOT NULL DEFAULT '',
    previous_risk INTEGER NOT NULL DEFAULT 0,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pg_gate_overrides_decision
    ON gate_overrides(decision_id, created_at);
CREATE INDEX IF NOT EXISTS idx_pg_gate_overrides_created
    ON gate_overrides(created_at);

-- Phase 5 assisted correction. Same columns as the SQLite schema, so the
-- queries in `mira.autofix.persistence` run verbatim on both backends. The
-- table is also the queue; see the SQLite schema for why there is no broker.
CREATE TABLE IF NOT EXISTS autofix_jobs (
    id BIGSERIAL PRIMARY KEY,
    job_key TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL DEFAULT 'queued',
    mode TEXT NOT NULL DEFAULT 'branch_pr',
    request_kind TEXT NOT NULL DEFAULT 'single',
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    pr_number INTEGER NOT NULL DEFAULT 0,
    pr_url TEXT NOT NULL DEFAULT '',
    base_branch TEXT NOT NULL DEFAULT '',
    head_branch TEXT NOT NULL DEFAULT '',
    head_sha TEXT NOT NULL DEFAULT '',
    finding_id TEXT NOT NULL DEFAULT '',
    finding_title TEXT NOT NULL DEFAULT '',
    requested_by TEXT NOT NULL DEFAULT '',
    request_id TEXT NOT NULL DEFAULT '',
    policy_version TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 2,
    ci_attempts INTEGER NOT NULL DEFAULT 0,
    max_ci_attempts INTEGER NOT NULL DEFAULT 1,
    available_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_expires_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    branch_name TEXT NOT NULL DEFAULT '',
    commit_sha TEXT NOT NULL DEFAULT '',
    child_pr_url TEXT NOT NULL DEFAULT '',
    child_pr_number INTEGER NOT NULL DEFAULT 0,
    model TEXT NOT NULL DEFAULT '',
    patch_digest TEXT NOT NULL DEFAULT '',
    diff TEXT NOT NULL DEFAULT '',
    reasons_json TEXT NOT NULL DEFAULT '[]',
    validation_json TEXT NOT NULL DEFAULT '{}',
    handoff_ref TEXT NOT NULL DEFAULT '',
    cancelled_by TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    job_kind TEXT NOT NULL DEFAULT 'fix'
);

CREATE INDEX IF NOT EXISTS idx_pg_autofix_jobs_claim
    ON autofix_jobs(state, available_at);
CREATE INDEX IF NOT EXISTS idx_pg_autofix_jobs_lease
    ON autofix_jobs(state, lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_pg_autofix_jobs_pr
    ON autofix_jobs(owner, repo, pr_number, created_at);
CREATE INDEX IF NOT EXISTS idx_pg_autofix_jobs_finding
    ON autofix_jobs(owner, repo, finding_id);
CREATE INDEX IF NOT EXISTS idx_pg_autofix_jobs_created
    ON autofix_jobs(created_at);

CREATE TABLE IF NOT EXISTS autofix_attempts (
    id BIGSERIAL PRIMARY KEY,
    job_id BIGINT NOT NULL DEFAULT 0,
    job_key TEXT NOT NULL DEFAULT '',
    attempt INTEGER NOT NULL DEFAULT 0,
    phase TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    prompt_digest TEXT NOT NULL DEFAULT '',
    patch_digest TEXT NOT NULL DEFAULT '',
    diff TEXT NOT NULL DEFAULT '',
    reasons_json TEXT NOT NULL DEFAULT '[]',
    validation_json TEXT NOT NULL DEFAULT '{}',
    detail TEXT NOT NULL DEFAULT '',
    duration_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pg_autofix_attempts_job
    ON autofix_attempts(job_key, created_at);

-- Phase 6 pre-merge checks. Same columns as the SQLite schema, so the queries
-- in `mira.checks.persistence` run verbatim on both backends. The upsert they
-- use is `ON CONFLICT ... DO UPDATE`, which both engines spell identically, so
-- unlike the gate's insert-or-ignore there is no dialect hook for these.
CREATE TABLE IF NOT EXISTS check_runs (
    id BIGSERIAL PRIMARY KEY,
    run_key TEXT NOT NULL UNIQUE,
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    pr_number INTEGER NOT NULL DEFAULT 0,
    pr_url TEXT NOT NULL DEFAULT '',
    pr_author TEXT NOT NULL DEFAULT '',
    base_branch TEXT NOT NULL DEFAULT '',
    head_sha TEXT NOT NULL DEFAULT '',
    review_id INTEGER NOT NULL DEFAULT 0,
    policy_version TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT 'not_run',
    inputs_json TEXT NOT NULL DEFAULT '{}',
    counts_json TEXT NOT NULL DEFAULT '{}',
    duration_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 1,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pg_check_runs_pr
    ON check_runs(owner, repo, pr_number, created_at);
CREATE INDEX IF NOT EXISTS idx_pg_check_runs_head
    ON check_runs(owner, repo, pr_number, head_sha);
CREATE INDEX IF NOT EXISTS idx_pg_check_runs_verdict
    ON check_runs(verdict, created_at);
CREATE INDEX IF NOT EXISTS idx_pg_check_runs_created
    ON check_runs(created_at);

CREATE TABLE IF NOT EXISTS check_results (
    id BIGSERIAL PRIMARY KEY,
    result_key TEXT NOT NULL UNIQUE,
    run_id BIGINT NOT NULL DEFAULT 0,
    run_key TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    pr_number INTEGER NOT NULL DEFAULT 0,
    head_sha TEXT NOT NULL DEFAULT '',
    check_id TEXT NOT NULL DEFAULT '',
    check_version TEXT NOT NULL DEFAULT '1',
    title TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'native',
    mode TEXT NOT NULL DEFAULT 'off',
    state TEXT NOT NULL DEFAULT 'skipped',
    summary TEXT NOT NULL DEFAULT '',
    skip_reason TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    duration_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
    config_digest TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    findings_json TEXT NOT NULL DEFAULT '[]',
    sources_json TEXT NOT NULL DEFAULT '[]',
    incomplete INTEGER NOT NULL DEFAULT 0,
    blocking INTEGER NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pg_check_results_run
    ON check_results(run_key, check_id);
CREATE INDEX IF NOT EXISTS idx_pg_check_results_check
    ON check_results(owner, repo, check_id, created_at);
CREATE INDEX IF NOT EXISTS idx_pg_check_results_state
    ON check_results(state, created_at);
CREATE INDEX IF NOT EXISTS idx_pg_check_results_pr
    ON check_results(owner, repo, pr_number, created_at);

-- Phase 7C triage. One row per triage of one pull request: `run_key` hashes the
-- pull request, head commit, resolved policy and the file list, so a
-- redelivered webhook converges here instead of stacking a second suggestion,
-- while a push — which can legitimately change who should look at it — is
-- recorded as the new run it is.
CREATE TABLE IF NOT EXISTS triage_runs (
    id BIGSERIAL PRIMARY KEY,
    run_key TEXT NOT NULL UNIQUE,
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    pr_number INTEGER NOT NULL DEFAULT 0,
    pr_url TEXT NOT NULL DEFAULT '',
    pr_author TEXT NOT NULL DEFAULT '',
    base_sha TEXT NOT NULL DEFAULT '',
    head_sha TEXT NOT NULL DEFAULT '',
    review_id INTEGER NOT NULL DEFAULT 0,
    policy_version TEXT NOT NULL DEFAULT '',
    -- 'ok' | 'no_candidates' | 'unavailable' | 'not_run'
    status TEXT NOT NULL DEFAULT 'not_run',
    -- 1 when a signal did not answer. Stored alongside `status` because a run
    -- can have candidates *and* a signal that failed, and a reader who is
    -- shown two names deserves to know a third source was unavailable.
    degraded INTEGER NOT NULL DEFAULT 0,
    inputs_json TEXT NOT NULL DEFAULT '{}',
    classification_json TEXT NOT NULL DEFAULT '{}',
    candidates_json TEXT NOT NULL DEFAULT '[]',
    signals_json TEXT NOT NULL DEFAULT '[]',
    excluded_json TEXT NOT NULL DEFAULT '[]',
    notes_json TEXT NOT NULL DEFAULT '[]',
    counts_json TEXT NOT NULL DEFAULT '{}',
    duration_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 1,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pg_triage_runs_pr
    ON triage_runs(owner, repo, pr_number, created_at);
CREATE INDEX IF NOT EXISTS idx_pg_triage_runs_head
    ON triage_runs(owner, repo, pr_number, head_sha);
CREATE INDEX IF NOT EXISTS idx_pg_triage_runs_status
    ON triage_runs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_pg_triage_runs_created
    ON triage_runs(created_at);

-- One row per suggested identity per run, so "who does Mira keep suggesting"
-- is a query rather than a scan over JSON blobs.
CREATE TABLE IF NOT EXISTS triage_candidates (
    id BIGSERIAL PRIMARY KEY,
    candidate_key TEXT NOT NULL UNIQUE,
    run_id BIGINT NOT NULL DEFAULT 0,
    run_key TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    pr_number INTEGER NOT NULL DEFAULT 0,
    head_sha TEXT NOT NULL DEFAULT '',
    identity TEXT NOT NULL DEFAULT '',
    -- 'user' | 'team' | 'email'
    kind TEXT NOT NULL DEFAULT 'user',
    rank INTEGER NOT NULL DEFAULT 0,
    score DOUBLE PRECISION NOT NULL DEFAULT 0,
    load_penalty DOUBLE PRECISION NOT NULL DEFAULT 0,
    open_reviews INTEGER NOT NULL DEFAULT 0,
    signals TEXT NOT NULL DEFAULT '',
    contributions_json TEXT NOT NULL DEFAULT '[]',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pg_triage_candidates_run
    ON triage_candidates(run_key, rank);
CREATE INDEX IF NOT EXISTS idx_pg_triage_candidates_identity
    ON triage_candidates(identity, created_at);

-- Who has touched which file, from what Mira watched merge and from what the
-- platform could attribute. The natural key makes re-observing a merge or
-- overlapping a history fetch a no-op rather than a double count.
CREATE TABLE IF NOT EXISTS path_contributions (
    id BIGSERIAL PRIMARY KEY,
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL,
    identity TEXT NOT NULL,
    -- 'authored' | 'reviewed'
    role TEXT NOT NULL DEFAULT 'authored',
    -- 'commit' | 'pull_request' | 'review'
    source TEXT NOT NULL DEFAULT 'commit',
    reference TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    event_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    recorded_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    UNIQUE (platform, owner, repo, path, identity, role, source, reference)
);

CREATE INDEX IF NOT EXISTS idx_pg_path_contributions_path
    ON path_contributions(owner, repo, path, event_at);
CREATE INDEX IF NOT EXISTS idx_pg_path_contributions_identity
    ON path_contributions(identity, event_at);

-- When each path's history was last fetched, and nothing else. Without it,
-- "asked, and nobody has touched this file" and "never asked" are the same
-- empty result — so every run would re-fetch every path forever, or would
-- record an unasked question as an answered one.
CREATE TABLE IF NOT EXISTS path_history_fetches (
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL,
    fetched_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    entries INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (platform, owner, repo, path)
);

-- Change-frequency heatmap: which files each default-branch change touched,
-- with its line counts. `reference` is `commit:<sha>` (provider history) or
-- `pr:<number>` (a merge Mira watched), so re-observing either is a no-op.
CREATE TABLE IF NOT EXISTS file_churn (
    id BIGSERIAL PRIMARY KEY,
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL,
    reference TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'commit',
    additions INTEGER NOT NULL DEFAULT 0,
    deletions INTEGER NOT NULL DEFAULT 0,
    event_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    UNIQUE (owner, repo, path, reference)
);

CREATE INDEX IF NOT EXISTS idx_file_churn_event ON file_churn(event_at);

-- When the repository's commit history was pulled for the heatmap. One row
-- per repository: the backfill runs once, and merges keep it current after.
CREATE TABLE IF NOT EXISTS churn_history_fetches (
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    fetched_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    commits INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (platform, owner, repo)
);

CREATE TABLE IF NOT EXISTS package_manifests (
    id SERIAL PRIMARY KEY,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL DEFAULT '',
    is_dev INTEGER NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    license TEXT NOT NULL DEFAULT '',
    UNIQUE(owner, repo, name, kind, file_path)
);

CREATE INDEX IF NOT EXISTS idx_pg_pkg_manifest_name
    ON package_manifests(owner, repo, name);

-- Registry licenses (mira.licenses.lookup). Not per repository: the license
-- of lodash 4.17.21 is the same answer for every repository that uses it.
CREATE TABLE IF NOT EXISTS package_licenses (
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT '',
    license TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    fetched_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, name, version)
);

CREATE TABLE IF NOT EXISTS vulnerabilities (
    id SERIAL PRIMARY KEY,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    package_name TEXT NOT NULL,
    ecosystem TEXT NOT NULL,
    package_version TEXT NOT NULL DEFAULT '',
    cve_id TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'unknown',
    advisory_url TEXT NOT NULL DEFAULT '',
    fixed_in TEXT NOT NULL DEFAULT '',
    first_seen_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    last_seen_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    UNIQUE(owner, repo, package_name, ecosystem, package_version, cve_id)
);

CREATE INDEX IF NOT EXISTS idx_pg_vuln_package
    ON vulnerabilities(owner, repo, package_name, ecosystem, package_version);
CREATE INDEX IF NOT EXISTS idx_pg_vuln_severity
    ON vulnerabilities(severity);

CREATE TABLE IF NOT EXISTS rule_evaluations (
    id BIGSERIAL PRIMARY KEY,
    evaluation_key TEXT NOT NULL UNIQUE,
    review_id INTEGER NOT NULL DEFAULT 0,
    rule_id INTEGER NOT NULL,
    rule_version INTEGER NOT NULL DEFAULT 1,
    rule_origin TEXT NOT NULL DEFAULT 'learned',
    scope_type TEXT NOT NULL DEFAULT 'repo',
    scope_value TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT 'instruction',
    finding_id TEXT REFERENCES review_findings(id) ON DELETE SET NULL,
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    pr_number INTEGER NOT NULL DEFAULT 0,
    pr_author TEXT NOT NULL DEFAULT '',
    head_sha TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pg_rule_evaluations_rule
    ON rule_evaluations(owner, repo, rule_id, created_at);
CREATE INDEX IF NOT EXISTS idx_pg_rule_evaluations_finding
    ON rule_evaluations(finding_id);
CREATE INDEX IF NOT EXISTS idx_pg_rule_evaluations_period
    ON rule_evaluations(created_at, category);
CREATE INDEX IF NOT EXISTS idx_pg_rule_evaluations_author
    ON rule_evaluations(pr_author, created_at);

CREATE TABLE IF NOT EXISTS learning_audit_events (
    id BIGSERIAL PRIMARY KEY,
    owner TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,
    rule_id INTEGER NOT NULL DEFAULT 0,
    actor TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pg_learning_audit_rule
    ON learning_audit_events(owner, repo, rule_id, created_at);
CREATE INDEX IF NOT EXISTS idx_pg_learning_audit_created
    ON learning_audit_events(created_at);
"""

# Module-level shared connection — initialized lazily
_pg_conn = None
#: A second shared handle, pinned read-only and never given schema statements.
#: Separate from `_pg_conn` rather than a mode on it, because one handle shared
#: between the two would hand whichever caller arrived second the wrong thing:
#: a read-only store would inherit a writable session and lose the guarantee,
#: and a writing store would inherit a pinned one and fail its migrations.
_pg_conn_read_only = None
_schema_initialized = False
_lock = threading.Lock()
_learning_lock = threading.RLock()


def _drop_pg_conn(*, read_only: bool = False) -> None:
    """Close and discard one of the module-level shared connections."""
    global _pg_conn, _pg_conn_read_only
    with _lock:
        if read_only:
            if _pg_conn_read_only is not None:
                with suppress(Exception):
                    _pg_conn_read_only.close()
                _pg_conn_read_only = None
            return
        if _pg_conn is not None:
            with suppress(Exception):
                _pg_conn.close()
            _pg_conn = None


def _get_conn(url: str, *, read_only: bool = False) -> Any:
    """Get the shared Postgres connection, initializing schema on first use.

    `read_only=True` returns a different connection: one pinned to read-only
    transactions and never given the schema statements below. Schema creation
    and the `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` migrations are writes, so
    a caller whose whole contract is that it does not write cannot be the one
    to run them, and the pin means nothing on that handle can write by mistake.

    Two handles rather than one, because a single shared one would give
    whichever caller arrived second the wrong thing: a read-only store opening
    after a writer would silently inherit a writable session and lose the
    guarantee, and a writer opening after a read-only store would inherit a
    pinned session and fail on its own migrations. Neither depends on anything
    a caller can see, which is what makes sharing the wrong answer here.
    """
    global _pg_conn, _pg_conn_read_only, _schema_initialized
    with _lock:
        from mira.db.postgres import connect

        if read_only:
            if _pg_conn_read_only is None:
                conn = connect(url)
                with conn.cursor() as cur:
                    cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
                conn.commit()
                _pg_conn_read_only = conn
            return _pg_conn_read_only
        if _pg_conn is None:
            _pg_conn = connect(url)
        if not _schema_initialized:
            with _pg_conn.cursor() as cur:
                cur.execute(_PG_SCHEMA)
                # Lightweight migration for columns added post-schema.
                cur.execute(
                    "ALTER TABLE files ADD COLUMN IF NOT EXISTS loc INTEGER NOT NULL DEFAULT 0"
                )
                for col in ("author", "author_avatar_url", "reviewed_paths"):
                    cur.execute(
                        f"ALTER TABLE review_events ADD COLUMN IF NOT EXISTS {col} "
                        "TEXT NOT NULL DEFAULT ''"
                    )
                for col, ddl in REVIEW_COST_COLUMNS:
                    cur.execute(
                        f"ALTER TABLE review_events ADD COLUMN IF NOT EXISTS {col} "
                        + ddl.replace("REAL", "DOUBLE PRECISION")
                    )
                cur.execute(
                    "ALTER TABLE learned_rules ADD COLUMN IF NOT EXISTS status "
                    "TEXT NOT NULL DEFAULT 'approved'"
                )
                cur.execute(
                    "ALTER TABLE learned_rules ADD COLUMN IF NOT EXISTS created_by "
                    "TEXT NOT NULL DEFAULT ''"
                )
                for column, ddl in {
                    "version": "INTEGER NOT NULL DEFAULT 1",
                    "scope_type": "TEXT NOT NULL DEFAULT 'repo'",
                    "scope_value": "TEXT NOT NULL DEFAULT ''",
                    "origin_candidate_id": "BIGINT",
                    "rationale": "TEXT NOT NULL DEFAULT ''",
                    "evidence_count": "INTEGER NOT NULL DEFAULT 0",
                    "effective_from": "DOUBLE PRECISION NOT NULL DEFAULT 0",
                    "disabled_at": "DOUBLE PRECISION",
                    "supersedes_rule_id": "INTEGER",
                    "semantic_fingerprint": "TEXT NOT NULL DEFAULT ''",
                }.items():
                    cur.execute(
                        f"ALTER TABLE learned_rules ADD COLUMN IF NOT EXISTS {column} {ddl}"
                    )
                cur.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_pg_learned_rules_candidate_once "
                    "ON learned_rules(origin_candidate_id) "
                    "WHERE origin_candidate_id IS NOT NULL AND status = 'approved'"
                )
                cur.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_pg_learned_rules_successor_once "
                    "ON learned_rules(supersedes_rule_id) "
                    "WHERE supersedes_rule_id IS NOT NULL AND status = 'approved'"
                )
                cur.execute(
                    "UPDATE learned_rules SET scope_type = CASE WHEN path_pattern <> '' "
                    "AND scope_type = 'repo' AND scope_value = '' THEN 'path' "
                    "ELSE scope_type END, scope_value = CASE WHEN path_pattern <> '' "
                    "AND scope_value = '' THEN path_pattern ELSE scope_value END, "
                    "evidence_count = CASE "
                    "WHEN evidence_count = 0 THEN sample_count ELSE evidence_count END, "
                    "effective_from = CASE WHEN effective_from = 0 AND status = 'approved' "
                    "AND active = 1 THEN created_at ELSE effective_from END"
                )
                cur.execute(
                    "ALTER TABLE feedback_events ADD COLUMN IF NOT EXISTS pr_author "
                    "TEXT NOT NULL DEFAULT ''"
                )
                # The finishing touches' job kind. Rows written before it
                # existed were all fixes, which is what the default says.
                cur.execute(
                    "ALTER TABLE autofix_jobs ADD COLUMN IF NOT EXISTS job_kind "
                    "TEXT NOT NULL DEFAULT 'fix'"
                )
                # The license a lockfile records, added with the SBOM export.
                cur.execute(
                    "ALTER TABLE package_manifests ADD COLUMN IF NOT EXISTS license "
                    "TEXT NOT NULL DEFAULT ''"
                )
                # Grouped and overflow findings. Rows written before were all
                # posted as their own inline comment, as the defaults say.
                cur.execute(
                    "ALTER TABLE review_findings ADD COLUMN IF NOT EXISTS presentation "
                    "TEXT NOT NULL DEFAULT 'inline'"
                )
                cur.execute(
                    "ALTER TABLE review_findings ADD COLUMN IF NOT EXISTS primary_finding_id "
                    "TEXT NOT NULL DEFAULT ''"
                )
                # Vote counts of the shuffled passes; older rows were one pass.
                cur.execute(
                    "ALTER TABLE review_findings ADD COLUMN IF NOT EXISTS votes "
                    "INTEGER NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE review_findings ADD COLUMN IF NOT EXISTS vote_passes "
                    "INTEGER NOT NULL DEFAULT 0"
                )
                # What a reproduction test said about a finding (mira.verify).
                for column in ("verification", "verification_detail"):
                    cur.execute(
                        f"ALTER TABLE review_findings ADD COLUMN IF NOT EXISTS {column} "
                        "TEXT NOT NULL DEFAULT ''"
                    )
            _schema_initialized = True
        return _pg_conn


def _new_pg_conn(url: str) -> Any:
    """Open a connection owned by one atomic transition."""
    from mira.db.postgres import connect

    return connect(url)


@contextmanager
def _pg_cursor(url: str) -> Iterator[Any]:
    """Yield a cursor that reconnects once on stale-connection errors."""
    from mira.db.postgres import ReconnectingCursor

    def refresh() -> Any:
        _drop_pg_conn()
        return _get_conn(url)

    conn = _get_conn(url)
    with ReconnectingCursor(conn.cursor(), on_reconnect=refresh) as cur:
        yield cur


def list_learned_rules_org_wide(
    url: str, limit: int = 1000, status: str | None = None
) -> list[dict]:
    """List learned rules across every repo, optionally filtered by status.
    Used by the org-wide learnings dashboard so admins can review, approve, and
    manage what Mira has synthesized across the org."""
    where = "WHERE status = %s" if status else ""
    params: tuple = (status, limit) if status else (limit,)
    with _pg_cursor(url) as cur:
        cur.execute(
            "SELECT id, owner, repo, rule_text, source_signal, category, "
            "path_pattern, sample_count, active, status, created_by, "
            "version, scope_type, scope_value, origin_candidate_id, rationale, "
            "evidence_count, effective_from, disabled_at, supersedes_rule_id, "
            "semantic_fingerprint, created_at, updated_at "
            f"FROM learned_rules {where} "
            "ORDER BY updated_at DESC LIMIT %s",
            params,
        )
        rows = cur.fetchall()
    return [
        {
            "id": r[0],
            "owner": r[1],
            "repo": r[2],
            "rule_text": r[3],
            "source_signal": r[4],
            "category": r[5],
            "path_pattern": r[6],
            "sample_count": r[7],
            "active": bool(r[8]),
            "status": r[9],
            "created_by": r[10],
            "version": r[11],
            "scope_type": r[12],
            "scope_value": r[13],
            "origin_candidate_id": r[14],
            "rationale": r[15],
            "evidence_count": r[16],
            "effective_from": r[17],
            "disabled_at": r[18],
            "supersedes_rule_id": r[19],
            "semantic_fingerprint": r[20],
            "created_at": r[21],
            "updated_at": r[22],
        }
        for r in rows
    ]


def list_learning_candidates_org_wide(
    url: str, limit: int = 1000, status: str | None = None
) -> list[dict]:
    where = "WHERE status = %s" if status else ""
    params: tuple = (status, limit) if status else (limit,)
    with _pg_cursor(url) as cur:
        cur.execute(
            "SELECT id, owner, repo, semantic_fingerprint, rule_text, rationale, "
            "scope_type, scope_value, category, language, confidence, status, "
            "synthesizer_version, evidence_ids_json, positive_examples_json, "
            "negative_examples_json, source_finding_id, source_feedback_id, "
            "superseded_by_id, cost_tokens, created_at, updated_at "
            f"FROM learning_candidates {where} ORDER BY updated_at DESC LIMIT %s",
            params,
        )
        rows = cur.fetchall()
    result: list[dict] = []
    for row in rows:
        candidate = PgIndexStore._row_to_learning_candidate((row[0], *row[3:]))
        result.append(
            {
                **candidate.__dict__,
                "evidence_count": candidate.evidence_count,
                "owner": row[1],
                "repo": row[2],
            }
        )
    return result


def count_vulnerabilities_org_wide(url: str) -> dict[str, int]:
    """Count open vulnerabilities org-wide by severity, for the dashboard widget."""
    with _pg_cursor(url) as cur:
        cur.execute("SELECT severity, COUNT(*) FROM vulnerabilities GROUP BY severity")
        rows = cur.fetchall()
    return {r[0]: r[1] for r in rows}


def list_vulnerabilities_org_wide(url: str, limit: int = 1000) -> list[dict]:
    """List every open vulnerability across the org, ordered by severity."""
    with _pg_cursor(url) as cur:
        cur.execute(
            "SELECT owner, repo, package_name, ecosystem, package_version, "
            "cve_id, summary, severity, advisory_url, fixed_in, last_seen_at "
            "FROM vulnerabilities "
            "ORDER BY CASE severity "
            "WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
            "WHEN 'moderate' THEN 2 WHEN 'low' THEN 3 ELSE 4 END, "
            "LOWER(package_name) "
            "LIMIT %s",
            (limit,),
        )
        rows = cur.fetchall()
    return [
        {
            "owner": r[0],
            "repo": r[1],
            "package_name": r[2],
            "ecosystem": r[3],
            "package_version": r[4],
            "cve_id": r[5],
            "summary": r[6],
            "severity": r[7],
            "advisory_url": r[8],
            "fixed_in": r[9],
            "last_seen_at": r[10],
        }
        for r in rows
    ]


def list_packages_org_wide(url: str) -> list[dict]:
    """List every (owner, repo, ecosystem, name, version, file_path) tuple
    across the whole org. Used by the OSV poller to know what to query;
    file_path lets the poller prefer lockfile rows over manifest rows."""
    with _pg_cursor(url) as cur:
        cur.execute(
            "SELECT DISTINCT owner, repo, kind, name, version, file_path "
            "FROM package_manifests "
            "WHERE kind IN ('npm', 'pip', 'go', 'rust', 'composer') AND version <> ''"
        )
        rows = cur.fetchall()
    return [
        {
            "owner": r[0],
            "repo": r[1],
            "kind": r[2],
            "name": r[3],
            "version": r[4],
            "file_path": r[5],
        }
        for r in rows
    ]


def list_package_repos(url: str) -> list[tuple[str, str]]:
    """Every ``(owner key, repo)`` with at least one package row — what an
    org-wide SBOM covers. The owner key is as stored (``_gitlab/group`` for a
    repository on another platform)."""
    with _pg_cursor(url) as cur:
        cur.execute("SELECT DISTINCT owner, repo FROM package_manifests ORDER BY owner, repo")
        return [(r[0], r[1]) for r in cur.fetchall()]


def search_packages_org_wide(
    url: str,
    name: str | None = None,
    version: str | None = None,
    kind: str | None = None,
    is_dev: bool | None = None,
    limit: int = 500,
) -> list[dict]:
    """Search for packages across every repo in the org.

    Returns rows of {owner, repo, name, kind, version, file_path, is_dev}.
    Case-insensitive name and version match (ILIKE with implicit wildcards).
    Empty/None filters are ignored. Backs the org-wide package search page —
    used for incident response ("which repos use lodash@4.17.20 after this
    CVE?") and upgrade audits.
    """
    clauses: list[str] = []
    params: list = []
    if name:
        clauses.append("name ILIKE %s")
        params.append(f"%{name}%")
    if version:
        clauses.append("version ILIKE %s")
        params.append(f"%{version}%")
    if kind:
        clauses.append("kind = %s")
        params.append(kind)
    if is_dev is not None:
        clauses.append("is_dev = %s")
        params.append(1 if is_dev else 0)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        "SELECT owner, repo, name, kind, version, file_path, is_dev "
        f"FROM package_manifests {where} "
        "ORDER BY LOWER(name), owner, repo "
        "LIMIT %s"
    )
    params.append(limit)

    with _pg_cursor(url) as cur:
        cur.execute(sql, tuple(params))
        rows = cur.fetchall()

    return [
        {
            "owner": r[0],
            "repo": r[1],
            "name": r[2],
            "kind": r[3],
            "version": r[4],
            "file_path": r[5],
            "is_dev": bool(r[6]),
        }
        for r in rows
    ]


class PgIndexStore(
    _StoreSharedMixin,
    GateStoreMixin,
    AutofixStoreMixin,
    ChecksStoreMixin,
    TriageStoreMixin,
    HotspotStoreMixin,
):
    """PostgreSQL-backed index store with owner/repo scoping.

    Implements the same public interface as IndexStore. Shares a single
    connection across all instances.
    """

    # psycopg uses pyformat placeholders; the shared analytics SQL is rendered
    # with this so both backends run the same query text.
    _analytics_placeholder = "%s"

    def __init__(self, owner: str, repo: str, url: str, *, read_only: bool = False) -> None:
        self._owner = owner
        self._repo = repo
        self._url = url
        self._read_only = read_only
        # Guards `_checks_atomic`. Per instance, because the dedicated
        # connection it opens is per call — the lock only has to stop two
        # callers *on this store* sharing one cursor.
        self._checks_lock = threading.RLock()
        # The same guard, one phase later: a triage run and its candidate rows
        # are one write, and a reader must never see half of it.
        self._triage_lock = threading.RLock()
        _get_conn(url, read_only=read_only)  # eager connect; schema init unless read-only
        if not read_only:
            # A backfill is a write. A store opened to read cannot be the thing
            # that decides another process's rows need rewriting.
            self._backfill_feedback_v2()

    def _handle(self) -> Any:
        """The shared connection, opened the way this store was."""
        return _get_conn(self._url, read_only=self._read_only)

    def _refresh_conn(self) -> Any:
        """Drop this store's shared connection and bind a fresh handle.

        Its own, not the other mode's: a read-only store reconnecting must not
        close the handle a writer is using, and the reverse.
        """
        _drop_pg_conn(read_only=self._read_only)
        return self._handle()

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        """Cursor on the current shared connection; reconnects once on idle drop."""
        from mira.db.postgres import ReconnectingCursor

        with ReconnectingCursor(self._handle().cursor(), on_reconnect=self._refresh_conn) as cur:
            yield cur

    @contextmanager
    def _transaction_cursor(self) -> Iterator[Any]:
        """Cursor bound to a dedicated connection and explicit transaction."""
        conn = _new_pg_conn(self._url)
        try:
            with conn.transaction(), conn.cursor() as cur:
                yield cur
        finally:
            conn.close()

    def _commit(self) -> None:
        # Always commit the current shared connection — a reconnect (from this
        # or any other store instance) closes the old handle, so caching one
        # per instance would commit on a dead connection.
        self._handle().commit()

    def _exec(self, sql: str, params: tuple = ()):
        """Execute a query and return the cursor."""
        with self._cursor() as cur:
            cur.execute(sql, params)
            return cur

    def _fetchone(self, sql: str, params: tuple = ()):
        with self._cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()

    def _fetchall(self, sql: str, params: tuple = ()):
        with self._cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    # ── File summaries ──

    def get_summary(self, path: str) -> FileSummary | None:
        row = self._fetchone(
            "SELECT path, language, summary, content_hash, loc, updated_at FROM files "
            "WHERE owner=%s AND repo=%s AND path=%s",
            (self._owner, self._repo, path),
        )
        if row is None:
            return None
        fs = FileSummary(
            path=row[0],
            language=row[1],
            summary=row[2],
            content_hash=row[3],
            loc=row[4] or 0,
            updated_at=row[5],
        )
        fs.symbols = self._load_symbols(path)
        fs.imports = self._load_imports(path)
        fs.symbol_refs = self._load_symbol_refs(path)
        fs.external_refs = self._load_external_refs(path)
        return fs

    def get_dependents(self, path: str) -> list[str]:
        rows = self._fetchall(
            "SELECT source_path FROM imports WHERE owner=%s AND repo=%s AND target_path=%s",
            (self._owner, self._repo, path),
        )
        return [r[0] for r in rows]

    def upsert_summary(self, summary: FileSummary) -> None:
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO files (owner, repo, path, language, summary, content_hash, "
                "loc, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (owner, repo, path) DO UPDATE SET "
                "language=EXCLUDED.language, summary=EXCLUDED.summary, "
                "content_hash=EXCLUDED.content_hash, loc=EXCLUDED.loc, "
                "updated_at=EXCLUDED.updated_at",
                (
                    self._owner,
                    self._repo,
                    summary.path,
                    summary.language,
                    summary.summary,
                    summary.content_hash,
                    summary.loc,
                    now,
                ),
            )
            # Replace symbols
            cur.execute(
                "DELETE FROM symbols WHERE owner=%s AND repo=%s AND file_path=%s",
                (self._owner, self._repo, summary.path),
            )
            for sym in summary.symbols:
                # Two symbols can share a name in one file (overloads, or LLM
                # dupes) and collide on the PK — keep the last, don't crash.
                cur.execute(
                    "INSERT INTO symbols (owner, repo, file_path, name, kind, signature, description) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (owner, repo, file_path, name) DO UPDATE SET "
                    "kind=EXCLUDED.kind, signature=EXCLUDED.signature, "
                    "description=EXCLUDED.description",
                    (
                        self._owner,
                        self._repo,
                        summary.path,
                        sym.name,
                        sym.kind,
                        sym.signature,
                        sym.description,
                    ),
                )
            # Replace imports (dedup)
            cur.execute(
                "DELETE FROM imports WHERE owner=%s AND repo=%s AND source_path=%s",
                (self._owner, self._repo, summary.path),
            )
            for target in set(summary.imports):
                cur.execute(
                    "INSERT INTO imports (owner, repo, source_path, target_path) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (self._owner, self._repo, summary.path, target),
                )
            # Replace symbol refs (dedup)
            cur.execute(
                "DELETE FROM symbol_refs WHERE owner=%s AND repo=%s AND source_path=%s",
                (self._owner, self._repo, summary.path),
            )
            for src_sym, tgt_path, tgt_sym in set(summary.symbol_refs):
                cur.execute(
                    "INSERT INTO symbol_refs (owner, repo, source_path, source_symbol, target_path, target_symbol) "
                    "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (self._owner, self._repo, summary.path, src_sym, tgt_path, tgt_sym),
                )
            # Replace external refs (dedup by kind+target)
            cur.execute(
                "DELETE FROM external_refs WHERE owner=%s AND repo=%s AND file_path=%s",
                (self._owner, self._repo, summary.path),
            )
            seen_refs = set()
            for ref in summary.external_refs:
                key = (ref.kind, ref.target)
                if key in seen_refs:
                    continue
                seen_refs.add(key)
                cur.execute(
                    "INSERT INTO external_refs (owner, repo, file_path, kind, target, description) "
                    "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (self._owner, self._repo, summary.path, ref.kind, ref.target, ref.description),
                )

    def remove_paths(self, paths: list[str]) -> None:
        with self._cursor() as cur:
            for path in paths:
                for table in ("files", "symbols", "imports", "symbol_refs", "external_refs"):
                    col = (
                        "file_path"
                        if table in ("symbols", "external_refs")
                        else ("source_path" if table in ("imports", "symbol_refs") else "path")
                    )
                    cur.execute(
                        f"DELETE FROM {table} WHERE owner=%s AND repo=%s AND {col}=%s",
                        (self._owner, self._repo, path),
                    )

    def all_paths(self) -> set[str]:
        rows = self._fetchall(
            "SELECT path FROM files WHERE owner=%s AND repo=%s",
            (self._owner, self._repo),
        )
        return {r[0] for r in rows}

    def count_files(self) -> int:
        row = self._fetchone(
            "SELECT COUNT(*) FROM files WHERE owner=%s AND repo=%s", (self._owner, self._repo)
        )
        return row[0]

    def relationship_texts(self) -> tuple[list[str], list[str]]:
        """Only symbols in files with a summary contribute to the grouping."""
        scope = (self._owner, self._repo)
        summaries = self._fetchall(
            "SELECT DISTINCT summary FROM files WHERE owner=%s AND repo=%s AND summary != ''",
            scope,
        )
        names = self._fetchall(
            "SELECT DISTINCT s.name FROM symbols s JOIN files f "
            "ON f.owner=s.owner AND f.repo=s.repo AND f.path=s.file_path "
            "WHERE f.owner=%s AND f.repo=%s AND f.summary != ''",
            scope,
        )
        return [r[0] for r in summaries], [r[0] for r in names]

    def list_indexed_files(
        self, *, path_prefix: str = "", limit: int = 50, offset: int = 0
    ) -> list[FileSummary]:
        """A page of indexed files, by path. Scoped, because the table is shared."""
        clauses = ""
        params: list[object] = [self._owner, self._repo]
        if path_prefix:
            clauses = "AND path LIKE %s ESCAPE '\\' "
            params.append(like_prefix(path_prefix))
        rows = self._fetchall(
            "SELECT path, language, summary, content_hash, loc, updated_at "
            f"FROM files WHERE owner=%s AND repo=%s {clauses}"
            "ORDER BY path LIMIT %s OFFSET %s",
            (*params, max(1, int(limit)), max(0, int(offset))),
        )
        return [
            FileSummary(
                path=row[0],
                language=row[1] or "",
                summary=row[2] or "",
                content_hash=row[3] or "",
                loc=row[4] or 0,
                updated_at=row[5] or 0.0,
            )
            for row in rows
        ]

    # ── Directories ──

    def get_directory_summary(self, path: str) -> DirectorySummary | None:
        row = self._fetchone(
            "SELECT path, summary, file_count, updated_at FROM directories "
            "WHERE owner=%s AND repo=%s AND path=%s",
            (self._owner, self._repo, path),
        )
        if row is None:
            return None
        return DirectorySummary(path=row[0], summary=row[1], file_count=row[2], updated_at=row[3])

    def upsert_directory(self, summary: DirectorySummary) -> None:
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO directories (owner, repo, path, summary, file_count, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (owner, repo, path) DO UPDATE SET "
                "summary=EXCLUDED.summary, file_count=EXCLUDED.file_count, updated_at=EXCLUDED.updated_at",
                (self._owner, self._repo, summary.path, summary.summary, summary.file_count, now),
            )

    # ── Call graph / blast radius ──

    def get_call_graph(self, path: str, symbol: str) -> list[tuple[str, str]]:
        rows = self._fetchall(
            "SELECT source_path, source_symbol FROM symbol_refs "
            "WHERE owner=%s AND repo=%s AND target_path=%s AND target_symbol=%s",
            (self._owner, self._repo, path, symbol),
        )
        return [(r[0], r[1]) for r in rows]

    def get_reverse_deps(self, path: str, max_depth: int = 3) -> list[str]:
        visited: set[str] = set()
        frontier = {path}
        for _ in range(max_depth):
            next_frontier: set[str] = set()
            for p in frontier:
                if p in visited:
                    continue
                visited.add(p)
                for dep in self.get_dependents(p):
                    if dep not in visited:
                        next_frontier.add(dep)
            frontier = next_frontier
            if not frontier:
                break
        visited.discard(path)
        return sorted(visited)

    def _index_search_rows(
        self, terms: list[str], cap: int
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str, str, str]]]:
        """Files and symbols mentioning any of ``terms``; ranked by `search_index`."""
        patterns = [like_contains(t) for t in terms]
        file_where = " OR ".join(
            "lower(path) LIKE %s ESCAPE '\\' OR lower(summary) LIKE %s ESCAPE '\\'" for _ in terms
        )
        file_rows = self._fetchall(
            f"SELECT path, summary FROM files WHERE owner=%s AND repo=%s AND ({file_where}) "
            "LIMIT %s",
            (self._owner, self._repo, *[p for p in patterns for _ in (0, 1)], cap),
        )
        symbol_where = " OR ".join(
            "lower(name) LIKE %s ESCAPE '\\' OR lower(signature) LIKE %s ESCAPE '\\' "
            "OR lower(description) LIKE %s ESCAPE '\\'"
            for _ in terms
        )
        symbol_rows = self._fetchall(
            "SELECT file_path, name, signature, description FROM symbols "
            f"WHERE owner=%s AND repo=%s AND ({symbol_where}) LIMIT %s",
            (self._owner, self._repo, *[p for p in patterns for _ in (0, 1, 2)], cap),
        )
        return (
            [(r[0], r[1] or "") for r in file_rows],
            [(r[0], r[1] or "", r[2] or "", r[3] or "") for r in symbol_rows],
        )

    def get_inbound_edge_counts(self, paths: list[str]) -> dict[str, int]:
        """Count how many other files reference each path via symbol_refs or imports."""
        counts: dict[str, int] = {}
        with self._cursor() as cur:
            for path in paths:
                cur.execute(
                    "SELECT COUNT(*) FROM imports WHERE owner=%s AND repo=%s AND target_path=%s",
                    (self._owner, self._repo, path),
                )
                import_count = cur.fetchone()[0]
                cur.execute(
                    "SELECT COUNT(DISTINCT source_path) FROM symbol_refs "
                    "WHERE owner=%s AND repo=%s AND target_path=%s",
                    (self._owner, self._repo, path),
                )
                ref_count = cur.fetchone()[0]
                counts[path] = import_count + ref_count
        return counts

    def get_blast_radius(self, changed_paths: list[str]) -> list[BlastRadiusEntry]:
        entries: dict[str, BlastRadiusEntry] = {}

        for changed_path in changed_paths:
            symbols = self._load_symbols(changed_path)
            for sym in symbols:
                callers = self.get_call_graph(changed_path, sym.name)
                for caller_path, caller_symbol in callers:
                    if caller_path in changed_paths:
                        continue
                    if caller_path not in entries:
                        row = self._fetchone(
                            "SELECT summary FROM files WHERE owner=%s AND repo=%s AND path=%s",
                            (self._owner, self._repo, caller_path),
                        )
                        summary = row[0] if row else ""
                        entries[caller_path] = BlastRadiusEntry(
                            path=caller_path,
                            summary=summary,
                            affected_symbols=[],
                            depth=1,
                        )
                    entry = entries[caller_path]
                    if caller_symbol not in entry.affected_symbols:
                        entry.affected_symbols.append(caller_symbol)

        depth1_paths = list(entries.keys())
        for d1_path in depth1_paths:
            d1_entry = entries[d1_path]
            for affected_sym in list(d1_entry.affected_symbols):
                callers = self.get_call_graph(d1_path, affected_sym)
                for caller_path, caller_symbol in callers:
                    if caller_path in changed_paths or caller_path in depth1_paths:
                        continue
                    if caller_path not in entries:
                        row = self._fetchone(
                            "SELECT summary FROM files WHERE owner=%s AND repo=%s AND path=%s",
                            (self._owner, self._repo, caller_path),
                        )
                        summary = row[0] if row else ""
                        entries[caller_path] = BlastRadiusEntry(
                            path=caller_path,
                            summary=summary,
                            affected_symbols=[],
                            depth=2,
                        )
                    entry = entries[caller_path]
                    if caller_symbol not in entry.affected_symbols:
                        entry.affected_symbols.append(caller_symbol)

        return sorted(entries.values(), key=lambda e: (e.depth, e.path))

    # ── Review events ──

    def record_review(
        self,
        pr_number: int,
        pr_title: str,
        pr_url: str,
        comments_posted: int,
        blockers: int,
        warnings: int,
        suggestions: int = 0,
        files_reviewed: int = 0,
        lines_changed: int = 0,
        tokens_used: int = 0,
        duration_ms: int = 0,
        categories: str = "",
        created_at: float | None = None,
        author: str = "",
        author_avatar_url: str = "",
        reviewed_paths: str = "",
        prompt_tokens: int = 0,
        cached_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> ReviewEvent:
        now = created_at if created_at is not None else time.time()
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO review_events (owner, repo, pr_number, pr_title, pr_url, "
                "comments_posted, blockers, warnings, suggestions, files_reviewed, "
                "lines_changed, tokens_used, duration_ms, categories, author, "
                "author_avatar_url, reviewed_paths, prompt_tokens, cached_tokens, "
                "completion_tokens, cost_usd, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "%s, %s, %s, %s, %s) "
                "RETURNING id",
                (
                    self._owner,
                    self._repo,
                    pr_number,
                    pr_title,
                    pr_url,
                    comments_posted,
                    blockers,
                    warnings,
                    suggestions,
                    files_reviewed,
                    lines_changed,
                    tokens_used,
                    duration_ms,
                    categories,
                    author,
                    author_avatar_url,
                    reviewed_paths,
                    prompt_tokens,
                    cached_tokens,
                    completion_tokens,
                    cost_usd,
                    now,
                ),
            )
            row_id = cur.fetchone()[0]
        return ReviewEvent(
            id=row_id,
            pr_number=pr_number,
            pr_title=pr_title,
            pr_url=pr_url,
            comments_posted=comments_posted,
            blockers=blockers,
            warnings=warnings,
            suggestions=suggestions,
            files_reviewed=files_reviewed,
            lines_changed=lines_changed,
            tokens_used=tokens_used,
            duration_ms=duration_ms,
            categories=categories,
            created_at=now,
            author=author,
            author_avatar_url=author_avatar_url,
            reviewed_paths=reviewed_paths,
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
        )

    def upsert_pr_fingerprint(self, fp: PRFingerprint) -> None:
        now = fp.updated_at or time.time()
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM pr_fingerprints WHERE owner=%s AND repo=%s AND updated_at < %s",
                (self._owner, self._repo, now - IndexStore._FINGERPRINT_TTL),
            )
            cur.execute(
                "INSERT INTO pr_fingerprints "
                "(owner, repo, pr_number, head_sha, title, body, paths, symbols, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (owner, repo, pr_number) DO UPDATE SET "
                "head_sha=EXCLUDED.head_sha, title=EXCLUDED.title, body=EXCLUDED.body, "
                "paths=EXCLUDED.paths, symbols=EXCLUDED.symbols, updated_at=EXCLUDED.updated_at",
                (
                    self._owner,
                    self._repo,
                    fp.pr_number,
                    fp.head_sha,
                    fp.title,
                    fp.body,
                    json.dumps(fp.paths),
                    json.dumps(fp.symbols),
                    now,
                ),
            )

    def list_pr_fingerprints(self) -> list[PRFingerprint]:
        rows = self._fetchall(
            "SELECT pr_number, head_sha, title, body, paths, symbols, updated_at "
            "FROM pr_fingerprints WHERE owner=%s AND repo=%s",
            (self._owner, self._repo),
        )
        return [
            PRFingerprint(
                pr_number=r[0],
                head_sha=r[1],
                title=r[2],
                body=r[3],
                paths=json.loads(r[4] or "[]"),
                symbols=json.loads(r[5] or "[]"),
                updated_at=r[6],
            )
            for r in rows
        ]

    def list_review_events(self, limit: int = 100) -> list[ReviewEvent]:
        rows = self._fetchall(
            "SELECT id, pr_number, pr_title, pr_url, comments_posted, blockers, warnings, "
            "suggestions, files_reviewed, lines_changed, tokens_used, duration_ms, "
            "categories, created_at, author, author_avatar_url, reviewed_paths, "
            "prompt_tokens, cached_tokens, completion_tokens, cost_usd "
            "FROM review_events WHERE owner=%s AND repo=%s "
            "ORDER BY created_at DESC LIMIT %s",
            (self._owner, self._repo, limit),
        )
        return [
            ReviewEvent(
                id=r[0],
                pr_number=r[1],
                pr_title=r[2],
                pr_url=r[3],
                comments_posted=r[4],
                blockers=r[5],
                warnings=r[6],
                suggestions=r[7],
                files_reviewed=r[8],
                lines_changed=r[9],
                tokens_used=r[10],
                duration_ms=r[11],
                categories=r[12],
                created_at=r[13],
                author=r[14],
                author_avatar_url=r[15],
                reviewed_paths=r[16],
                prompt_tokens=r[17],
                cached_tokens=r[18],
                completion_tokens=r[19],
                cost_usd=r[20],
            )
            for r in rows
        ]

    def list_review_events_for_pr(self, pr_number: int) -> list[ReviewEvent]:
        rows = self._fetchall(
            "SELECT id, pr_number, pr_title, pr_url, comments_posted, blockers, warnings, "
            "suggestions, files_reviewed, lines_changed, tokens_used, duration_ms, "
            "categories, created_at, author, author_avatar_url, reviewed_paths, "
            "prompt_tokens, cached_tokens, completion_tokens, cost_usd "
            "FROM review_events WHERE owner=%s AND repo=%s AND pr_number=%s "
            "ORDER BY created_at DESC",
            (self._owner, self._repo, pr_number),
        )
        return [
            ReviewEvent(
                id=r[0],
                pr_number=r[1],
                pr_title=r[2],
                pr_url=r[3],
                comments_posted=r[4],
                blockers=r[5],
                warnings=r[6],
                suggestions=r[7],
                files_reviewed=r[8],
                lines_changed=r[9],
                tokens_used=r[10],
                duration_ms=r[11],
                categories=r[12],
                created_at=r[13],
                author=r[14],
                author_avatar_url=r[15],
                reviewed_paths=r[16],
                prompt_tokens=r[17],
                cached_tokens=r[18],
                completion_tokens=r[19],
                cost_usd=r[20],
            )
            for r in rows
        ]

    def add_review_comments(
        self, review_id: int, pr_number: int, pr_url: str, comments: list[dict]
    ) -> None:
        if not comments:
            return
        now = time.time()
        with self._cursor() as cur:
            cur.executemany(
                "INSERT INTO review_comments (owner, repo, review_id, pr_number, pr_url, "
                "path, line, severity, category, title, body, github_comment_id, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (
                        self._owner,
                        self._repo,
                        review_id,
                        pr_number,
                        pr_url,
                        c.get("path", ""),
                        c.get("line", 0),
                        c.get("severity", ""),
                        c.get("category", ""),
                        c.get("title", ""),
                        c.get("body", ""),
                        c.get("github_comment_id", 0),
                        now,
                    )
                    for c in comments
                ],
            )

    def list_review_comments(self, pr_number: int) -> list[ReviewCommentRow]:
        rows = self._fetchall(
            "SELECT id, review_id, pr_number, pr_url, path, line, severity, category, "
            "title, body, github_comment_id, created_at "
            "FROM review_comments WHERE owner=%s AND repo=%s AND pr_number=%s "
            "ORDER BY created_at",
            (self._owner, self._repo, pr_number),
        )
        return [
            ReviewCommentRow(
                id=r[0],
                review_id=r[1],
                pr_number=r[2],
                pr_url=r[3],
                path=r[4],
                line=r[5],
                severity=r[6],
                category=r[7],
                title=r[8],
                body=r[9],
                github_comment_id=r[10],
                created_at=r[11],
            )
            for r in rows
        ]

    def record_reply(
        self,
        pr_number: int,
        pr_url: str,
        author: str,
        body: str,
        author_avatar_url: str = "",
        comment_path: str = "",
        comment_line: int = 0,
        github_comment_id: int = 0,
        in_reply_to_id: int = 0,
        created_at: float | None = None,
    ) -> ReplyRow:
        now = created_at if created_at is not None else time.time()
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO pr_replies (owner, repo, pr_number, pr_url, author, "
                "author_avatar_url, body, comment_path, comment_line, github_comment_id, "
                "in_reply_to_id, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (
                    self._owner,
                    self._repo,
                    pr_number,
                    pr_url,
                    author,
                    author_avatar_url,
                    body,
                    comment_path,
                    comment_line,
                    github_comment_id,
                    in_reply_to_id,
                    now,
                ),
            )
            row_id = cur.fetchone()[0]
        return ReplyRow(
            id=row_id,
            pr_number=pr_number,
            pr_url=pr_url,
            author=author,
            author_avatar_url=author_avatar_url,
            body=body,
            comment_path=comment_path,
            comment_line=comment_line,
            github_comment_id=github_comment_id,
            in_reply_to_id=in_reply_to_id,
            created_at=now,
        )

    def list_replies(self, pr_number: int) -> list[ReplyRow]:
        rows = self._fetchall(
            "SELECT id, pr_number, pr_url, author, author_avatar_url, body, comment_path, "
            "comment_line, github_comment_id, in_reply_to_id, created_at "
            "FROM pr_replies WHERE owner=%s AND repo=%s AND pr_number=%s ORDER BY created_at",
            (self._owner, self._repo, pr_number),
        )
        return [
            ReplyRow(
                id=r[0],
                pr_number=r[1],
                pr_url=r[2],
                author=r[3],
                author_avatar_url=r[4],
                body=r[5],
                comment_path=r[6],
                comment_line=r[7],
                github_comment_id=r[8],
                in_reply_to_id=r[9],
                created_at=r[10],
            )
            for r in rows
        ]

    def get_review_stats(self, since: float | None = None) -> dict:
        params: list = [self._owner, self._repo]
        since_clause = ""
        if since is not None:
            since_clause = " AND created_at >= %s"
            params.append(since)

        row = self._fetchone(
            "SELECT COUNT(*), COALESCE(SUM(comments_posted),0), COALESCE(SUM(blockers),0), "
            "COALESCE(SUM(warnings),0), COALESCE(SUM(suggestions),0), "
            "COALESCE(SUM(files_reviewed),0), COALESCE(SUM(lines_changed),0), "
            "COALESCE(SUM(tokens_used),0), COALESCE(AVG(duration_ms),0), "
            "COALESCE(SUM(cached_tokens),0), COALESCE(SUM(cost_usd),0) "
            f"FROM review_events WHERE owner=%s AND repo=%s{since_clause}",
            tuple(params),
        )

        cat_params: list = [self._owner, self._repo]
        if since is not None:
            cat_params.append(since)
        cat_rows = self._fetchall(
            "SELECT categories FROM review_events "
            f"WHERE owner=%s AND repo=%s AND categories != ''{since_clause}",
            tuple(cat_params),
        )
        cat_counts: dict[str, int] = {}
        for (cats,) in cat_rows:
            for c in cats.split(","):
                c = c.strip()
                if c:
                    cat_counts[c] = cat_counts.get(c, 0) + 1

        return {
            "total_reviews": row[0],
            "total_comments": row[1],
            "total_blockers": row[2],
            "total_warnings": row[3],
            "total_suggestions": row[4],
            "total_files_reviewed": row[5],
            "total_lines_changed": row[6],
            "total_tokens": row[7],
            "avg_duration_ms": int(row[8]),
            "total_cached_tokens": int(row[9] or 0),
            "total_cost_usd": float(row[10] or 0.0),
            "categories": cat_counts,
        }

    # ── Review context ──

    def list_review_context(self) -> list[ReviewContext]:
        rows = self._fetchall(
            "SELECT id, title, content, created_at, updated_at FROM review_context "
            "WHERE owner=%s AND repo=%s ORDER BY updated_at DESC",
            (self._owner, self._repo),
        )
        return [
            ReviewContext(id=r[0], title=r[1], content=r[2], created_at=r[3], updated_at=r[4])
            for r in rows
        ]

    def get_review_context(self, context_id: int) -> ReviewContext | None:
        row = self._fetchone(
            "SELECT id, title, content, created_at, updated_at FROM review_context "
            "WHERE owner=%s AND repo=%s AND id=%s",
            (self._owner, self._repo, context_id),
        )
        if row is None:
            return None
        return ReviewContext(
            id=row[0], title=row[1], content=row[2], created_at=row[3], updated_at=row[4]
        )

    def upsert_review_context(
        self, title: str, content: str, context_id: int | None = None
    ) -> ReviewContext:
        now = time.time()
        with self._cursor() as cur:
            if context_id is not None:
                cur.execute(
                    "UPDATE review_context SET title=%s, content=%s, updated_at=%s "
                    "WHERE owner=%s AND repo=%s AND id=%s",
                    (title, content, now, self._owner, self._repo, context_id),
                )
            else:
                cur.execute(
                    "INSERT INTO review_context (owner, repo, title, content, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    (self._owner, self._repo, title, content, now, now),
                )
                context_id = cur.fetchone()[0]
        return self.get_review_context(context_id)  # type: ignore[return-value]

    def delete_review_context(self, context_id: int) -> None:
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM review_context WHERE owner=%s AND repo=%s AND id=%s",
                (self._owner, self._repo, context_id),
            )

    def get_files_referencing(self, target: str) -> list[ExternalRef]:
        rows = self._fetchall(
            "SELECT file_path, kind, target, description FROM external_refs "
            "WHERE owner=%s AND repo=%s AND target LIKE %s",
            (self._owner, self._repo, f"%{target}%"),
        )
        return [ExternalRef(file_path=r[0], kind=r[1], target=r[2], description=r[3]) for r in rows]

    def get_all_external_targets(self) -> list[str]:
        rows = self._fetchall(
            "SELECT DISTINCT target FROM external_refs WHERE owner=%s AND repo=%s",
            (self._owner, self._repo),
        )
        return [r[0] for r in rows]

    def get_all_external_refs(self) -> list[ExternalRef]:
        rows = self._fetchall(
            "SELECT r.file_path, r.kind, r.target, r.description FROM external_refs r "
            "JOIN files f ON f.owner=r.owner AND f.repo=r.repo AND f.path=r.file_path "
            "WHERE r.owner=%s AND r.repo=%s",
            (self._owner, self._repo),
        )
        return [ExternalRef(*row) for row in rows]

    def _load_external_refs(self, path: str) -> list[ExternalRef]:
        rows = self._fetchall(
            "SELECT file_path, kind, target, description FROM external_refs "
            "WHERE owner=%s AND repo=%s AND file_path=%s",
            (self._owner, self._repo, path),
        )
        return [ExternalRef(file_path=r[0], kind=r[1], target=r[2], description=r[3]) for r in rows]

    def _load_symbols(self, path: str) -> list[SymbolInfo]:
        rows = self._fetchall(
            "SELECT name, kind, signature, description FROM symbols "
            "WHERE owner=%s AND repo=%s AND file_path=%s",
            (self._owner, self._repo, path),
        )
        return [SymbolInfo(name=r[0], kind=r[1], signature=r[2], description=r[3]) for r in rows]

    def _load_imports(self, path: str) -> list[str]:
        rows = self._fetchall(
            "SELECT target_path FROM imports WHERE owner=%s AND repo=%s AND source_path=%s",
            (self._owner, self._repo, path),
        )
        return [r[0] for r in rows]

    def _load_symbol_refs(self, path: str) -> list[tuple[str, str, str]]:
        rows = self._fetchall(
            "SELECT source_symbol, target_path, target_symbol FROM symbol_refs "
            "WHERE owner=%s AND repo=%s AND source_path=%s",
            (self._owner, self._repo, path),
        )
        return [(r[0], r[1], r[2]) for r in rows]

    # ── Provenance-complete findings and feedback ──

    def save_review_finding(self, finding: ReviewFinding) -> ReviewFinding:
        now = time.time()
        if not finding.created_at:
            finding.created_at = now
        finding.updated_at = now
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO review_findings "
                "(id, fingerprint, review_id, platform, owner, repo, pr_number, pr_url, "
                "base_sha, head_sha, path, start_line, end_line, symbol, category, severity, "
                "confidence, title, body, suggestion, detector, prompt_model, "
                "platform_comment_id, platform_thread_id, state, created_at, updated_at, "
                "presentation, primary_finding_id, votes, vote_passes, verification, verification_detail) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT(id) DO UPDATE SET fingerprint=EXCLUDED.fingerprint, "
                "review_id=EXCLUDED.review_id, platform_comment_id=EXCLUDED.platform_comment_id, "
                "platform_thread_id=EXCLUDED.platform_thread_id, state=EXCLUDED.state, "
                "updated_at=EXCLUDED.updated_at, votes=EXCLUDED.votes, "
                "vote_passes=EXCLUDED.vote_passes, "
                "verification=EXCLUDED.verification, "
                "verification_detail=EXCLUDED.verification_detail",
                (
                    finding.id,
                    finding.fingerprint,
                    finding.review_id,
                    finding.platform,
                    self._owner,
                    self._repo,
                    finding.pr_number,
                    finding.pr_url,
                    finding.base_sha,
                    finding.head_sha,
                    finding.path,
                    finding.start_line,
                    finding.end_line,
                    finding.symbol,
                    finding.category,
                    finding.severity,
                    finding.confidence,
                    finding.title,
                    finding.body,
                    finding.suggestion,
                    finding.detector,
                    finding.prompt_model,
                    finding.platform_comment_id,
                    finding.platform_thread_id,
                    finding.state,
                    finding.created_at,
                    finding.updated_at,
                    finding.presentation,
                    finding.primary_finding_id,
                    finding.votes,
                    finding.vote_passes,
                    finding.verification,
                    finding.verification_detail,
                ),
            )
        self._commit()
        return finding

    def update_review_finding_posted(
        self,
        finding_id: str,
        platform_comment_id: str | int = "",
        platform_thread_id: str = "",
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE review_findings SET platform_comment_id = CASE WHEN %s <> '' THEN %s "
                "ELSE platform_comment_id END, platform_thread_id = CASE WHEN %s <> '' THEN %s "
                "ELSE platform_thread_id END, updated_at = %s "
                "WHERE owner=%s AND repo=%s AND id=%s",
                (
                    str(platform_comment_id or ""),
                    str(platform_comment_id or ""),
                    platform_thread_id,
                    platform_thread_id,
                    time.time(),
                    self._owner,
                    self._repo,
                    finding_id,
                ),
            )
        self._commit()

    def link_review_findings(self, finding_ids: list[str], review_id: int) -> None:
        if not finding_ids:
            return
        with self._cursor() as cur:
            cur.executemany(
                "UPDATE review_findings SET review_id=%s, updated_at=%s "
                "WHERE owner=%s AND repo=%s AND id=%s",
                [
                    (review_id, time.time(), self._owner, self._repo, finding_id)
                    for finding_id in finding_ids
                ],
            )
        self._commit()

    @staticmethod
    def _finding_from_row(row: tuple) -> ReviewFinding:
        return ReviewFinding(
            id=row[0],
            fingerprint=row[1],
            review_id=row[2],
            platform=row[3],
            owner=row[4],
            repo=row[5],
            pr_number=row[6],
            pr_url=row[7],
            base_sha=row[8],
            head_sha=row[9],
            path=row[10],
            start_line=row[11],
            end_line=row[12],
            symbol=row[13],
            category=row[14],
            severity=row[15],
            confidence=row[16],
            title=row[17],
            body=row[18],
            suggestion=row[19],
            detector=row[20],
            prompt_model=row[21],
            platform_comment_id=row[22],
            platform_thread_id=row[23],
            state=row[24],
            created_at=row[25],
            updated_at=row[26],
            presentation=row[27],
            primary_finding_id=row[28],
            votes=int(row[29] or 0),
            vote_passes=int(row[30] or 0),
            verification=(row[31] or "") if len(row) > 31 else "",
            verification_detail=(row[32] or "") if len(row) > 32 else "",
        )

    def get_review_finding(self, finding_id: str) -> ReviewFinding | None:
        row = self._fetchone(
            "SELECT id, fingerprint, review_id, platform, owner, repo, pr_number, pr_url, "
            "base_sha, head_sha, path, start_line, end_line, symbol, category, severity, "
            "confidence, title, body, suggestion, detector, prompt_model, "
            "platform_comment_id, platform_thread_id, state, created_at, updated_at, "
            "presentation, primary_finding_id, votes, vote_passes, verification, verification_detail "
            "FROM review_findings WHERE owner=%s AND repo=%s AND id=%s",
            (self._owner, self._repo, finding_id),
        )
        return self._finding_from_row(row) if row else None

    def find_review_finding(
        self,
        *,
        platform_comment_id: str | int = "",
        platform_thread_id: str = "",
        pr_number: int = 0,
        path: str = "",
        line: int = 0,
    ) -> ReviewFinding | None:
        clauses = ["owner=%s", "repo=%s"]
        params: list[object] = [self._owner, self._repo]
        if platform_comment_id:
            clauses.append("platform_comment_id=%s")
            params.append(str(platform_comment_id))
        if platform_thread_id:
            clauses.append("platform_thread_id=%s")
            params.append(platform_thread_id)
        if len(clauses) == 2 and pr_number and path:
            clauses.extend(("pr_number=%s", "path=%s"))
            params.extend((pr_number, path))
            if line:
                clauses.append("start_line=%s")
                params.append(line)
        if len(clauses) == 2:
            return None
        row = self._fetchone(
            "SELECT id, fingerprint, review_id, platform, owner, repo, pr_number, pr_url, "
            "base_sha, head_sha, path, start_line, end_line, symbol, category, severity, "
            "confidence, title, body, suggestion, detector, prompt_model, "
            "platform_comment_id, platform_thread_id, state, created_at, updated_at, "
            "presentation, primary_finding_id, votes, vote_passes, verification, verification_detail "
            f"FROM review_findings WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC LIMIT 1",
            tuple(params),
        )
        return self._finding_from_row(row) if row else None

    def update_review_finding_state(self, finding_id: str, state: str) -> None:
        """Set a finding's state, and that of the occurrences grouped under it.

        Same reasoning as the SQLite store: a grouped occurrence shares the
        fate of the comment that lists it.
        """
        with self._cursor() as cur:
            cur.execute(
                "UPDATE review_findings SET state=%s, updated_at=%s "
                "WHERE owner=%s AND repo=%s AND (id=%s OR "
                "(primary_finding_id=%s AND presentation='grouped'))",
                (state, time.time(), self._owner, self._repo, finding_id, finding_id),
            )
        self._commit()

    def set_feedback_v2_rationale(self, event_id: int, rationale: str) -> None:
        """Record what Mira actually replied, once the reply is posted."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE feedback_events_v2 SET rationale=%s WHERE owner=%s AND repo=%s AND id=%s",
                (rationale, self._owner, self._repo, event_id),
            )
        self._commit()

    def record_feedback_v2(self, event: FeedbackEventV2) -> tuple[FeedbackEventV2, bool]:
        if not event.source_event_id:
            raise ValueError("source_event_id is required for idempotent feedback")
        now = event.created_at or time.time()
        finding = self.get_review_finding(event.finding_id) if event.finding_id else None
        finding_exists = finding is not None
        event.provenance_complete = bool(
            finding and finding.path and finding.category and finding.head_sha
        )
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO feedback_events_v2 "
                "(owner, repo, finding_id, kind, actor, actor_role, raw_text, rationale, "
                "platform, source_event_id, head_sha, thread_state, provenance_complete, "
                "audit_json, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT(owner, repo, platform, source_event_id) DO NOTHING RETURNING id",
                (
                    self._owner,
                    self._repo,
                    event.finding_id if finding_exists else None,
                    event.kind,
                    event.actor,
                    event.actor_role,
                    event.raw_text,
                    event.rationale,
                    event.platform,
                    event.source_event_id,
                    event.head_sha,
                    event.thread_state,
                    int(event.provenance_complete),
                    event.audit_json,
                    now,
                ),
            )
            inserted = cur.fetchone()
        self._commit()
        row = self._fetchone(
            "SELECT id, finding_id, kind, actor, actor_role, raw_text, rationale, platform, "
            "source_event_id, head_sha, thread_state, provenance_complete, audit_json, created_at "
            "FROM feedback_events_v2 WHERE owner=%s AND repo=%s AND platform=%s "
            "AND source_event_id=%s",
            (self._owner, self._repo, event.platform, event.source_event_id),
        )
        if row is None:
            raise RuntimeError("feedback event insert did not return a row")
        return (
            FeedbackEventV2(
                id=row[0],
                finding_id=row[1],
                kind=row[2],
                actor=row[3],
                actor_role=row[4],
                raw_text=row[5],
                rationale=row[6],
                platform=row[7],
                source_event_id=row[8],
                head_sha=row[9],
                thread_state=row[10],
                provenance_complete=bool(row[11]),
                audit_json=row[12],
                created_at=row[13],
            ),
            inserted is not None,
        )

    def list_feedback_v2(
        self, *, finding_id: str = "", pr_number: int = 0, limit: int = 500
    ) -> list[FeedbackEventV2]:
        clauses = ["e.owner=%s", "e.repo=%s"]
        params: list[object] = [self._owner, self._repo]
        if finding_id:
            clauses.append("e.finding_id=%s")
            params.append(finding_id)
        if pr_number:
            clauses.append("f.pr_number=%s")
            params.append(pr_number)
        params.append(limit)
        rows = self._fetchall(
            "SELECT e.id, e.finding_id, e.kind, e.actor, e.actor_role, e.raw_text, "
            "e.rationale, e.platform, e.source_event_id, e.head_sha, e.thread_state, "
            "e.provenance_complete, e.audit_json, e.created_at FROM feedback_events_v2 e "
            "LEFT JOIN review_findings f ON f.id=e.finding_id "
            f"WHERE {' AND '.join(clauses)} ORDER BY e.created_at DESC LIMIT %s",
            tuple(params),
        )
        return [
            FeedbackEventV2(
                id=r[0],
                finding_id=r[1],
                kind=r[2],
                actor=r[3],
                actor_role=r[4],
                raw_text=r[5],
                rationale=r[6],
                platform=r[7],
                source_event_id=r[8],
                head_sha=r[9],
                thread_state=r[10],
                provenance_complete=bool(r[11]),
                audit_json=r[12],
                created_at=r[13],
            )
            for r in rows
        ]

    def _backfill_feedback_v2(self) -> None:
        """Best-effort, idempotent migration of this repository's legacy rows."""
        platform = "github"
        if self._owner.startswith("_") and "/" in self._owner:
            platform = self._owner[1:].split("/", 1)[0]
        try:
            rows = self._fetchall(
                "SELECT id, review_id, pr_number, pr_url, path, line, severity, category, "
                "title, body, github_comment_id, created_at FROM review_comments "
                "WHERE owner=%s AND repo=%s",
                (self._owner, self._repo),
            )
            with self._cursor() as cur:
                for row in rows:
                    finding_id = legacy_finding_id(
                        self._owner, self._repo, "review_comment", row[0]
                    )
                    fingerprint = finding_fingerprint(
                        owner=self._owner,
                        repo=self._repo,
                        pr_number=row[2],
                        base_sha="",
                        head_sha="",
                        path=row[4],
                        symbol="",
                        category=row[7],
                        detector="legacy",
                        problem=f"{row[8]} {row[9]}",
                    )
                    cur.execute(
                        "INSERT INTO review_findings "
                        "(id, fingerprint, review_id, platform, owner, repo, pr_number, pr_url, "
                        "path, start_line, end_line, category, severity, title, body, detector, "
                        "platform_comment_id, state, created_at, updated_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                        "%s, %s, 'legacy', %s, 'open', %s, %s) ON CONFLICT(id) DO NOTHING",
                        (
                            finding_id,
                            fingerprint,
                            row[1],
                            platform,
                            self._owner,
                            self._repo,
                            row[2],
                            row[3],
                            row[4],
                            row[5],
                            row[5],
                            row[7],
                            row[6],
                            row[8],
                            row[9],
                            str(row[10] or ""),
                            row[11],
                            row[11],
                        ),
                    )
            self._commit()

            old_events = self._fetchall(
                "SELECT id, pr_number, comment_path, comment_line, signal, actor, created_at "
                "FROM feedback_events WHERE owner=%s AND repo=%s",
                (self._owner, self._repo),
            )
            kind_map = {"accepted": "unobserved", "rejected": "reply_disagree"}
            with self._cursor() as cur:
                for row in old_events:
                    matched_finding_id: str | None = None
                    if row[4] in kind_map:
                        match = self._fetchone(
                            "SELECT id FROM review_findings WHERE owner=%s AND repo=%s "
                            "AND pr_number=%s AND path=%s AND start_line=%s "
                            "ORDER BY created_at DESC LIMIT 1",
                            (self._owner, self._repo, row[1], row[2], row[3]),
                        )
                        matched_finding_id = match[0] if match else None
                    cur.execute(
                        "INSERT INTO feedback_events_v2 "
                        "(owner, repo, finding_id, kind, actor, platform, source_event_id, "
                        "provenance_complete, audit_json, created_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                        "ON CONFLICT(owner, repo, platform, source_event_id) DO NOTHING",
                        (
                            self._owner,
                            self._repo,
                            matched_finding_id,
                            kind_map.get(row[4], row[4]),
                            row[5],
                            platform,
                            f"legacy-feedback:{row[0]}",
                            0,
                            '{"backfilled":true}',
                            row[6],
                        ),
                    )
            self._commit()
        except Exception as exc:
            logger.warning("Postgres feedback v2 backfill skipped: %s", exc)

    # ── Legacy feedback events ──

    def record_feedback(
        self,
        pr_number: int,
        pr_url: str,
        comment_path: str,
        comment_line: int,
        comment_category: str,
        comment_severity: str,
        comment_title: str,
        signal: str,
        actor: str,
        pr_author: str = "",
    ) -> FeedbackEventRow:
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO feedback_events "
                "(owner, repo, pr_number, pr_url, comment_path, comment_line, "
                "comment_category, comment_severity, comment_title, signal, actor, pr_author, "
                "created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING id",
                (
                    self._owner,
                    self._repo,
                    pr_number,
                    pr_url,
                    comment_path,
                    comment_line,
                    comment_category,
                    comment_severity,
                    comment_title,
                    signal,
                    actor,
                    pr_author,
                    now,
                ),
            )
            row_id = cur.fetchone()[0]
        self._commit()
        return FeedbackEventRow(
            id=row_id,
            pr_number=pr_number,
            pr_url=pr_url,
            comment_path=comment_path,
            comment_line=comment_line,
            comment_category=comment_category,
            comment_severity=comment_severity,
            comment_title=comment_title,
            signal=signal,
            actor=actor,
            pr_author=pr_author,
            created_at=now,
        )

    def record_bulk_feedback(self, events: list[dict]) -> int:
        """Insert multiple feedback events in a single transaction.

        Each dict must contain the same keys as record_feedback's parameters.
        Returns the number of rows inserted.
        """
        if not events:
            return 0
        now = time.time()
        rows = [
            (
                self._owner,
                self._repo,
                e["pr_number"],
                e["pr_url"],
                e["comment_path"],
                e["comment_line"],
                e["comment_category"],
                e["comment_severity"],
                e["comment_title"],
                e["signal"],
                e["actor"],
                e.get("pr_author", ""),
                now,
            )
            for e in events
        ]
        with self._cursor() as cur:
            cur.executemany(
                "INSERT INTO feedback_events "
                "(owner, repo, pr_number, pr_url, comment_path, comment_line, "
                "comment_category, comment_severity, comment_title, signal, actor, pr_author, "
                "created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                rows,
            )
        self._commit()
        return len(rows)

    def list_feedback(self, limit: int = 500) -> list[FeedbackEventRow]:
        rows = self._fetchall(
            "SELECT id, pr_number, pr_url, comment_path, comment_line, "
            "comment_category, comment_severity, comment_title, signal, actor, pr_author, created_at "
            "FROM feedback_events WHERE owner=%s AND repo=%s "
            "ORDER BY created_at DESC LIMIT %s",
            (self._owner, self._repo, limit),
        )
        return [
            FeedbackEventRow(
                id=r[0],
                pr_number=r[1],
                pr_url=r[2],
                comment_path=r[3],
                comment_line=r[4],
                comment_category=r[5],
                comment_severity=r[6],
                comment_title=r[7],
                signal=r[8],
                actor=r[9],
                pr_author=r[10],
                created_at=r[11],
            )
            for r in rows
        ]

    def get_feedback_stats(self) -> dict:
        rows = self._fetchall(
            "SELECT signal, comment_category, comment_path, COUNT(*) "
            "FROM feedback_events WHERE owner=%s AND repo=%s "
            "GROUP BY signal, comment_category, comment_path",
            (self._owner, self._repo),
        )
        stats: dict[str, dict[str, int]] = {}
        for signal, category, _path, count in rows:
            key = f"{signal}:{category}"
            stats.setdefault(key, {"total": 0})
            stats[key]["total"] += count
        return stats

    # ── Governed learning candidates ──

    _LC_COLS = (
        "id, semantic_fingerprint, rule_text, rationale, scope_type, scope_value, "
        "category, language, confidence, status, synthesizer_version, "
        "evidence_ids_json, positive_examples_json, negative_examples_json, "
        "source_finding_id, source_feedback_id, superseded_by_id, cost_tokens, "
        "created_at, updated_at"
    )

    @staticmethod
    def _row_to_learning_candidate(row: tuple) -> LearningCandidate:
        return LearningCandidate(
            id=row[0],
            semantic_fingerprint=row[1],
            rule_text=row[2],
            rationale=row[3],
            scope_type=row[4],
            scope_value=row[5],
            category=row[6],
            language=row[7],
            confidence=row[8],
            status=row[9],
            synthesizer_version=row[10],
            evidence_ids_json=row[11],
            positive_examples_json=row[12],
            negative_examples_json=row[13],
            source_finding_id=row[14],
            source_feedback_id=row[15],
            superseded_by_id=row[16],
            cost_tokens=row[17],
            created_at=row[18],
            updated_at=row[19],
        )

    def upsert_learning_candidate(
        self, candidate: LearningCandidate
    ) -> tuple[LearningCandidate, bool]:
        now = time.time()
        candidate.created_at = candidate.created_at or now
        candidate.updated_at = now
        with _learning_lock:
            try:
                with self._transaction_cursor() as cur:
                    cur.execute(
                        "INSERT INTO learning_candidates "
                        "(owner, repo, semantic_fingerprint, rule_text, rationale, scope_type, "
                        "scope_value, category, language, confidence, status, "
                        "synthesizer_version, evidence_ids_json, positive_examples_json, "
                        "negative_examples_json, source_finding_id, source_feedback_id, "
                        "superseded_by_id, cost_tokens, created_at, updated_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                        "%s, %s, %s, %s, %s, %s, %s, %s) "
                        "ON CONFLICT (owner, repo, semantic_fingerprint, scope_type, "
                        "scope_value) DO NOTHING RETURNING id",
                        (
                            self._owner,
                            self._repo,
                            candidate.semantic_fingerprint,
                            candidate.rule_text,
                            candidate.rationale,
                            candidate.scope_type,
                            candidate.scope_value,
                            candidate.category,
                            candidate.language,
                            candidate.confidence,
                            candidate.status,
                            candidate.synthesizer_version,
                            candidate.evidence_ids_json,
                            candidate.positive_examples_json,
                            candidate.negative_examples_json,
                            candidate.source_finding_id,
                            candidate.source_feedback_id,
                            candidate.superseded_by_id,
                            candidate.cost_tokens,
                            candidate.created_at,
                            candidate.updated_at,
                        ),
                    )
                    inserted = cur.fetchone()
                    if inserted is not None:
                        row_id = inserted[0]
                        created = self.get_learning_candidate(row_id)
                        if created is None:
                            raise RuntimeError("Inserted learning candidate could not be reloaded")
                        return created, True

                    cur.execute(
                        f"SELECT {self._LC_COLS} FROM learning_candidates "
                        "WHERE owner=%s AND repo=%s AND semantic_fingerprint=%s "
                        "AND scope_type=%s AND scope_value=%s FOR UPDATE",
                        (
                            self._owner,
                            self._repo,
                            candidate.semantic_fingerprint,
                            candidate.scope_type,
                            candidate.scope_value,
                        ),
                    )
                    existing = cur.fetchone()
                    if existing is None:
                        raise RuntimeError("Candidate conflict did not return the existing row")
                    current = self._row_to_learning_candidate(existing)
                    evidence_json = IndexStore._merge_json_lists(
                        current.evidence_ids_json, candidate.evidence_ids_json
                    )
                    positives_json = IndexStore._merge_json_lists(
                        current.positive_examples_json, candidate.positive_examples_json
                    )
                    negatives_json = IndexStore._merge_json_lists(
                        current.negative_examples_json, candidate.negative_examples_json
                    )
                    cur.execute(
                        "UPDATE learning_candidates SET rule_text=%s, rationale=%s, "
                        "category=%s, language=%s, confidence=%s, evidence_ids_json=%s, "
                        "positive_examples_json=%s, negative_examples_json=%s, "
                        "cost_tokens=%s, updated_at=%s "
                        "WHERE id=%s AND owner=%s AND repo=%s",
                        (
                            candidate.rule_text or current.rule_text,
                            candidate.rationale or current.rationale,
                            candidate.category or current.category,
                            candidate.language or current.language,
                            max(current.confidence, candidate.confidence),
                            evidence_json,
                            positives_json,
                            negatives_json,
                            current.cost_tokens + candidate.cost_tokens,
                            now,
                            current.id,
                            self._owner,
                            self._repo,
                        ),
                    )
            except Exception:
                logger.debug("Atomic candidate upsert rolled back", exc_info=True)
                raise
        merged = self.get_learning_candidate(current.id)
        if merged is None:
            raise RuntimeError("Merged learning candidate could not be reloaded")
        return merged, False

    def get_learning_candidate(self, candidate_id: int) -> LearningCandidate | None:
        row = self._fetchone(
            f"SELECT {self._LC_COLS} FROM learning_candidates WHERE id=%s AND owner=%s AND repo=%s",
            (candidate_id, self._owner, self._repo),
        )
        return self._row_to_learning_candidate(row) if row else None

    def list_learning_candidates(
        self, status: str | None = None, limit: int = 500
    ) -> list[LearningCandidate]:
        if status:
            rows = self._fetchall(
                f"SELECT {self._LC_COLS} FROM learning_candidates "
                "WHERE owner=%s AND repo=%s AND status=%s ORDER BY updated_at DESC LIMIT %s",
                (self._owner, self._repo, status, limit),
            )
        else:
            rows = self._fetchall(
                f"SELECT {self._LC_COLS} FROM learning_candidates "
                "WHERE owner=%s AND repo=%s ORDER BY updated_at DESC LIMIT %s",
                (self._owner, self._repo, limit),
            )
        return [self._row_to_learning_candidate(row) for row in rows]

    def update_learning_candidate(
        self,
        candidate_id: int,
        *,
        rule_text: str,
        rationale: str,
        scope_type: str,
        scope_value: str,
        category: str,
        language: str,
        semantic_fingerprint: str,
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE learning_candidates SET rule_text=%s, rationale=%s, scope_type=%s, "
                "scope_value=%s, category=%s, language=%s, semantic_fingerprint=%s, "
                "updated_at=%s WHERE id=%s AND owner=%s AND repo=%s",
                (
                    rule_text,
                    rationale,
                    scope_type,
                    scope_value,
                    category,
                    language,
                    semantic_fingerprint,
                    time.time(),
                    candidate_id,
                    self._owner,
                    self._repo,
                ),
            )
        self._commit()

    def set_learning_candidate_status(
        self, candidate_id: int, status: str, superseded_by_id: int | None = None
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE learning_candidates SET status=%s, superseded_by_id=%s, "
                "updated_at=%s WHERE id=%s AND owner=%s AND repo=%s",
                (status, superseded_by_id, time.time(), candidate_id, self._owner, self._repo),
            )
        self._commit()

    def approve_learning_candidate_atomic(
        self,
        candidate_id: int,
        *,
        actor: str,
        min_evidence: int,
        source_signal: str = "feedback_v2",
    ) -> LearnedRuleRow:
        """Approve a candidate and create its rule in one transaction."""
        now = time.time()
        with _learning_lock:
            try:
                with self._transaction_cursor() as cur:
                    cur.execute(
                        f"SELECT {self._LC_COLS} FROM learning_candidates "
                        "WHERE id=%s AND owner=%s AND repo=%s FOR UPDATE",
                        (candidate_id, self._owner, self._repo),
                    )
                    row = cur.fetchone()
                    if row is None:
                        raise LookupError("Learning candidate not found")
                    candidate = self._row_to_learning_candidate(row)
                    cur.execute(
                        f"SELECT {self._LR_COLS} FROM learned_rules "
                        "WHERE owner=%s AND repo=%s AND origin_candidate_id=%s "
                        "AND status='approved' ORDER BY id LIMIT 1",
                        (self._owner, self._repo, candidate_id),
                    )
                    existing = cur.fetchone()
                    if existing is not None:
                        cur.execute(
                            "UPDATE learning_candidates SET status='approved', updated_at=%s "
                            "WHERE id=%s AND owner=%s AND repo=%s",
                            (now, candidate_id, self._owner, self._repo),
                        )
                        return self._row_to_learned_rule(existing)
                    if candidate.status == "approved":
                        raise ValueError("Approved candidate has no active rule")
                    if candidate.status not in {"collecting", "pending"}:
                        raise ValueError(f"Cannot approve candidate in state '{candidate.status}'")
                    if not candidate.rule_text.strip():
                        raise ValueError("rule_text is required")
                    if not candidate.scope_value.strip():
                        raise ValueError("scope_value is required")
                    if candidate.evidence_count < min_evidence:
                        raise ValueError(
                            f"Scope '{candidate.scope_type}' requires at least "
                            f"{min_evidence} evidence events"
                        )
                    cur.execute(
                        "INSERT INTO learned_rules "
                        "(owner, repo, rule_text, source_signal, category, path_pattern, "
                        "sample_count, active, status, created_by, version, scope_type, "
                        "scope_value, origin_candidate_id, rationale, evidence_count, "
                        "effective_from, disabled_at, supersedes_rule_id, "
                        "semantic_fingerprint, created_at, updated_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, 1, 'approved', "
                        "%s, 1, %s, %s, %s, %s, %s, %s, NULL, NULL, %s, %s, %s) "
                        "ON CONFLICT DO NOTHING RETURNING id",
                        (
                            self._owner,
                            self._repo,
                            candidate.rule_text,
                            source_signal,
                            candidate.category,
                            candidate.scope_value if candidate.scope_type == "path" else "",
                            candidate.evidence_count,
                            actor,
                            candidate.scope_type,
                            candidate.scope_value,
                            candidate.id,
                            candidate.rationale,
                            candidate.evidence_count,
                            now,
                            candidate.semantic_fingerprint,
                            now,
                            now,
                        ),
                    )
                    inserted = cur.fetchone()
                    if inserted is None:
                        cur.execute(
                            "SELECT id FROM learned_rules WHERE owner=%s AND repo=%s "
                            "AND origin_candidate_id=%s AND status='approved' "
                            "ORDER BY id LIMIT 1",
                            (self._owner, self._repo, candidate_id),
                        )
                        conflict = cur.fetchone()
                        if conflict is None:
                            raise RuntimeError(
                                "Candidate approval conflicted without an approved rule"
                            )
                        rule_id = conflict[0]
                    else:
                        rule_id = inserted[0]
                    cur.execute(
                        "UPDATE learning_candidates SET status='approved', updated_at=%s "
                        "WHERE id=%s AND owner=%s AND repo=%s",
                        (now, candidate_id, self._owner, self._repo),
                    )
            except Exception:
                logger.debug("Atomic candidate approval rolled back", exc_info=True)
                raise
        approved = self.get_learned_rule(rule_id)
        if approved is None:
            raise RuntimeError("Approved learning rule could not be reloaded")
        return approved

    # ── Learned rules ──

    def upsert_learned_rule(
        self,
        rule_text: str,
        source_signal: str,
        category: str,
        path_pattern: str,
        sample_count: int,
        status: str = "pending",
    ) -> LearnedRuleRow:
        now = time.time()
        existing = self._fetchone(
            "SELECT id, status FROM learned_rules WHERE owner=%s AND repo=%s "
            "AND category=%s AND path_pattern=%s",
            (self._owner, self._repo, category, path_pattern),
        )
        if existing:
            # Preserve the existing approval status across re-synthesis.
            with self._cursor() as cur:
                cur.execute(
                    "UPDATE learned_rules SET rule_text=%s, source_signal=%s, "
                    "sample_count=%s, evidence_count=%s, scope_type=%s, scope_value=%s, "
                    "updated_at=%s WHERE id=%s",
                    (
                        rule_text,
                        source_signal,
                        sample_count,
                        sample_count,
                        "path" if path_pattern else "repo",
                        path_pattern,
                        now,
                        existing[0],
                    ),
                )
            self._commit()
            return LearnedRuleRow(
                id=existing[0],
                rule_text=rule_text,
                source_signal=source_signal,
                category=category,
                path_pattern=path_pattern,
                sample_count=sample_count,
                status=existing[1],
                created_at=now,
                updated_at=now,
            )
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO learned_rules "
                "(owner, repo, rule_text, source_signal, category, path_pattern, "
                "sample_count, active, status, scope_type, scope_value, evidence_count, "
                "effective_from, created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, "
                "%s, 1, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (
                    self._owner,
                    self._repo,
                    rule_text,
                    source_signal,
                    category,
                    path_pattern,
                    sample_count,
                    status,
                    "path" if path_pattern else "repo",
                    path_pattern,
                    sample_count,
                    now if status == "approved" else 0.0,
                    now,
                    now,
                ),
            )
            row_id = cur.fetchone()[0]
        self._commit()
        return LearnedRuleRow(
            id=row_id,
            rule_text=rule_text,
            source_signal=source_signal,
            category=category,
            path_pattern=path_pattern,
            sample_count=sample_count,
            status=status,
            created_at=now,
            updated_at=now,
        )

    _LR_COLS = (
        "id, rule_text, source_signal, category, path_pattern, "
        "sample_count, active, status, created_by, version, scope_type, scope_value, "
        "origin_candidate_id, rationale, evidence_count, effective_from, disabled_at, "
        "supersedes_rule_id, semantic_fingerprint, created_at, updated_at"
    )

    def _row_to_learned_rule(self, r: tuple) -> LearnedRuleRow:
        return LearnedRuleRow(
            id=r[0],
            rule_text=r[1],
            source_signal=r[2],
            category=r[3],
            path_pattern=r[4],
            sample_count=r[5],
            active=bool(r[6]),
            status=r[7],
            created_by=r[8],
            version=r[9],
            scope_type=r[10],
            scope_value=r[11],
            origin_candidate_id=r[12],
            rationale=r[13],
            evidence_count=r[14],
            effective_from=r[15],
            disabled_at=r[16],
            supersedes_rule_id=r[17],
            semantic_fingerprint=r[18],
            created_at=r[19],
            updated_at=r[20],
        )

    def list_active_learned_rules(self) -> list[LearnedRuleRow]:
        rows = self._fetchall(
            f"SELECT {self._LR_COLS} FROM learned_rules "
            "WHERE owner=%s AND (repo=%s OR scope_type='org') "
            "AND active=1 AND status='approved' "
            "ORDER BY sample_count DESC",
            (self._owner, self._repo),
        )
        return [self._row_to_learned_rule(r) for r in rows]

    def list_learned_rules(self, status: str | None = None) -> list[LearnedRuleRow]:
        if status:
            rows = self._fetchall(
                f"SELECT {self._LR_COLS} FROM learned_rules "
                "WHERE owner=%s AND repo=%s AND status=%s ORDER BY updated_at DESC",
                (self._owner, self._repo, status),
            )
        else:
            rows = self._fetchall(
                f"SELECT {self._LR_COLS} FROM learned_rules "
                "WHERE owner=%s AND repo=%s ORDER BY updated_at DESC",
                (self._owner, self._repo),
            )
        return [self._row_to_learned_rule(r) for r in rows]

    def get_learned_rule(self, rule_id: int) -> LearnedRuleRow | None:
        row = self._fetchone(
            f"SELECT {self._LR_COLS} FROM learned_rules WHERE id=%s AND owner=%s AND repo=%s",
            (rule_id, self._owner, self._repo),
        )
        return self._row_to_learned_rule(row) if row else None

    def create_learned_rule(
        self,
        rule_text: str,
        category: str,
        path_pattern: str = "",
        source_signal: str = "manual",
        status: str = "approved",
        active: bool = True,
        created_by: str = "",
        version: int = 1,
        scope_type: str = "repo",
        scope_value: str = "",
        origin_candidate_id: int | None = None,
        rationale: str = "",
        evidence_count: int = 0,
        supersedes_rule_id: int | None = None,
        semantic_fingerprint: str = "",
    ) -> LearnedRuleRow:
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO learned_rules "
                "(owner, repo, rule_text, source_signal, category, path_pattern, "
                "sample_count, active, status, created_by, version, scope_type, scope_value, "
                "origin_candidate_id, rationale, evidence_count, effective_from, disabled_at, "
                "supersedes_rule_id, semantic_fingerprint, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (
                    self._owner,
                    self._repo,
                    rule_text,
                    source_signal,
                    category,
                    path_pattern,
                    evidence_count,
                    int(active),
                    status,
                    created_by,
                    version,
                    scope_type,
                    scope_value,
                    origin_candidate_id,
                    rationale,
                    evidence_count,
                    now if status == "approved" and active else 0.0,
                    None if active else now,
                    supersedes_rule_id,
                    semantic_fingerprint,
                    now,
                    now,
                ),
            )
            row_id = cur.fetchone()[0]
        self._commit()
        return self.get_learned_rule(row_id)  # type: ignore[return-value]

    def version_learned_rule_atomic(
        self,
        rule_id: int,
        *,
        rule_text: str,
        category: str,
        scope_type: str,
        scope_value: str,
        rationale: str,
        actor: str,
        semantic_fingerprint: str,
    ) -> LearnedRuleRow:
        """Create one successor and supersede its prior version atomically."""
        now = time.time()
        with _learning_lock:
            try:
                with self._transaction_cursor() as cur:
                    cur.execute(
                        f"SELECT {self._LR_COLS} FROM learned_rules "
                        "WHERE id=%s AND owner=%s AND repo=%s FOR UPDATE",
                        (rule_id, self._owner, self._repo),
                    )
                    previous_row = cur.fetchone()
                    if previous_row is None:
                        raise LookupError("Learning not found")
                    previous = self._row_to_learned_rule(previous_row)
                    cur.execute(
                        f"SELECT {self._LR_COLS} FROM learned_rules "
                        "WHERE owner=%s AND repo=%s AND supersedes_rule_id=%s "
                        "AND status='approved' ORDER BY id LIMIT 1",
                        (self._owner, self._repo, rule_id),
                    )
                    existing_row = cur.fetchone()
                    if existing_row is not None:
                        existing = self._row_to_learned_rule(existing_row)
                        if existing.semantic_fingerprint != semantic_fingerprint:
                            raise ValueError(
                                "Learning was already versioned with different content"
                            )
                        cur.execute(
                            "UPDATE learned_rules SET active=0, status='superseded', "
                            "disabled_at=COALESCE(disabled_at, %s), updated_at=%s "
                            "WHERE id=%s AND owner=%s AND repo=%s",
                            (now, now, rule_id, self._owner, self._repo),
                        )
                        return existing
                    if previous.status != "approved":
                        raise ValueError("Only approved rules can be versioned")

                    cur.execute(
                        "INSERT INTO learned_rules "
                        "(owner, repo, rule_text, source_signal, category, path_pattern, "
                        "sample_count, active, status, created_by, version, scope_type, "
                        "scope_value, origin_candidate_id, rationale, evidence_count, "
                        "effective_from, disabled_at, supersedes_rule_id, "
                        "semantic_fingerprint, created_at, updated_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, 1, 'approved', %s, %s, %s, "
                        "%s, %s, %s, %s, %s, NULL, %s, %s, %s, %s) "
                        "ON CONFLICT DO NOTHING RETURNING id",
                        (
                            self._owner,
                            self._repo,
                            rule_text,
                            previous.source_signal,
                            category,
                            scope_value if scope_type == "path" else "",
                            previous.evidence_count,
                            actor or previous.created_by,
                            previous.version + 1,
                            scope_type,
                            scope_value,
                            previous.origin_candidate_id,
                            rationale or previous.rationale,
                            previous.evidence_count,
                            now,
                            previous.id,
                            semantic_fingerprint,
                            now,
                            now,
                        ),
                    )
                    inserted = cur.fetchone()
                    if inserted is None:
                        cur.execute(
                            "SELECT id, semantic_fingerprint FROM learned_rules "
                            "WHERE owner=%s AND repo=%s AND supersedes_rule_id=%s "
                            "AND status='approved' ORDER BY id LIMIT 1",
                            (self._owner, self._repo, rule_id),
                        )
                        conflict = cur.fetchone()
                        if conflict is None:
                            raise RuntimeError("Rule version conflicted without a successor")
                        if conflict[1] != semantic_fingerprint:
                            raise ValueError(
                                "Learning was already versioned with different content"
                            )
                        replacement_id = conflict[0]
                    else:
                        replacement_id = inserted[0]
                    cur.execute(
                        "UPDATE learned_rules SET active=0, status='superseded', "
                        "disabled_at=%s, updated_at=%s "
                        "WHERE id=%s AND owner=%s AND repo=%s",
                        (now, now, rule_id, self._owner, self._repo),
                    )
            except Exception:
                logger.debug("Atomic rule versioning rolled back", exc_info=True)
                raise
        replacement = self.get_learned_rule(replacement_id)
        if replacement is None:
            raise RuntimeError("Versioned learning rule could not be reloaded")
        return replacement

    def update_learned_rule(
        self,
        rule_id: int,
        rule_text: str,
        category: str,
        path_pattern: str,
        *,
        scope_type: str,
        scope_value: str,
        rationale: str,
        semantic_fingerprint: str,
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE learned_rules SET rule_text=%s, category=%s, path_pattern=%s, "
                "scope_type=%s, scope_value=%s, rationale=%s, semantic_fingerprint=%s, "
                "updated_at=%s WHERE id=%s AND owner=%s AND repo=%s",
                (
                    rule_text,
                    category,
                    path_pattern,
                    scope_type,
                    scope_value,
                    rationale,
                    semantic_fingerprint,
                    time.time(),
                    rule_id,
                    self._owner,
                    self._repo,
                ),
            )
        self._commit()

    def set_learned_rule_status(self, rule_id: int, status: str) -> None:
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "UPDATE learned_rules SET status=%s, effective_from=CASE "
                "WHEN %s = 'approved' AND effective_from=0 THEN %s ELSE effective_from END, "
                "updated_at=%s "
                "WHERE id=%s AND owner=%s AND repo=%s",
                (status, status, now, now, rule_id, self._owner, self._repo),
            )
        self._commit()

    def set_learned_rule_active(self, rule_id: int, active: bool) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE learned_rules SET active=%s, disabled_at=%s, updated_at=%s "
                "WHERE id=%s AND owner=%s AND repo=%s",
                (
                    int(active),
                    None if active else time.time(),
                    time.time(),
                    rule_id,
                    self._owner,
                    self._repo,
                ),
            )
        self._commit()

    def supersede_learned_rule(self, rule_id: int, replacement_id: int) -> None:
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "UPDATE learned_rules SET active=0, status='superseded', disabled_at=%s, "
                "updated_at=%s WHERE id=%s AND owner=%s AND repo=%s",
                (now, now, rule_id, self._owner, self._repo),
            )
            cur.execute(
                "UPDATE learned_rules SET supersedes_rule_id=%s, updated_at=%s "
                "WHERE id=%s AND owner=%s AND repo=%s",
                (rule_id, now, replacement_id, self._owner, self._repo),
            )
        self._commit()

    def delete_learned_rule(self, rule_id: int) -> None:
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM learned_rules WHERE id=%s AND owner=%s AND repo=%s",
                (rule_id, self._owner, self._repo),
            )
        self._commit()

    # ---------------------------------------------------------------- Phase 3

    def _analytics_fetchall(self, sql: str, params: tuple) -> list[tuple]:
        return self._fetchall(sql, params)

    def _analytics_rules(
        self, keys: list[tuple[str, str, int]]
    ) -> dict[tuple[str, str, int], LearnedRuleRow | None]:
        """Batch rule metadata by the aggregate rows' repos, not the store's.

        The org-wide handle has an empty owner/repo, so `get_learned_rule`
        would find nothing and every rule would render without its text. One
        query per distinct repository in the page keeps an export from issuing
        thousands of single-row round trips.
        """
        by_repo: dict[tuple[str, str], list[int]] = {}
        for owner, repo, rule_id in keys:
            scope = (owner or self._owner, repo or self._repo)
            by_repo.setdefault(scope, []).append(rule_id)

        found: dict[tuple[str, str, int], LearnedRuleRow | None] = dict.fromkeys(keys)
        for (owner, repo), rule_ids in by_repo.items():
            placeholders = ", ".join(["%s"] * len(rule_ids))
            rows = self._fetchall(
                f"SELECT {self._LR_COLS} FROM learned_rules "
                f"WHERE owner=%s AND repo=%s AND id IN ({placeholders})",
                (owner, repo, *rule_ids),
            )
            for row in rows:
                rule = self._row_to_learned_rule(row)
                found[(owner, repo, rule.id)] = rule
        return found

    def _scoped_filters(self, filters: dict[str, Any] | None) -> dict[str, Any]:
        """Pin analytics reads to this store's repository.

        Every repo shares one table here, so a caller that omitted the filter
        would read the whole install's history. The store's own owner/repo
        always wins over whatever was passed in. An empty owner/repo is the
        explicit org-wide handle the analytics service opens on purpose.
        """
        scoped = dict(filters or {})
        if self._owner:
            scoped["owner"] = self._owner
        if self._repo:
            scoped["repo"] = self._repo
        return scoped

    # ---------------------------------------------------------------- Phase 4
    # Gate persistence primitives. The queries themselves live in
    # `GateStoreMixin` and are shared verbatim with the SQLite store.

    _gate_placeholder = "%s"
    _gate_insert_ignore = "INSERT INTO"

    def _gate_query(self, sql: str, params: tuple = ()) -> list[tuple]:
        return list(self._fetchall(sql, params))

    def _gate_exec(self, sql: str, params: tuple = ()) -> int:
        # `INSERT INTO` alone would raise on a duplicate key. Postgres spells
        # the SQLite `INSERT OR IGNORE` as a conflict clause, which has to sit
        # after the VALUES list rather than in the verb, so it is appended here
        # instead of being baked into every shared statement.
        if sql.lstrip().upper().startswith("INSERT INTO") and "ON CONFLICT" not in sql.upper():
            sql = f"{sql} ON CONFLICT DO NOTHING"
        with self._cursor() as cur:
            cur.execute(sql, params)
            rowcount = int(cur.rowcount or 0)
        self._commit()
        return rowcount

    def _gate_scope(self) -> tuple[str, tuple[Any, ...]]:
        """Pin gate reads to this store's repository.

        One table holds every repository here, so an unscoped read would return
        another repo's decisions to a caller that asked about this one. The
        org-wide handle (empty owner/repo) is the deliberate exception.
        """
        clauses = []
        params: list[Any] = []
        if self._owner:
            clauses.append(" AND owner = %s")
            params.append(self._owner)
        if self._repo:
            clauses.append(" AND repo = %s")
            params.append(self._repo)
        return "".join(clauses), tuple(params)

    # ---------------------------------------------------------------- Phase 6
    # The check mixin's primitives. No conflict hook here, unlike the two
    # above: `ChecksStoreMixin` writes `ON CONFLICT ... DO UPDATE` explicitly
    # because a repeated run must refresh its answer rather than be dropped,
    # and that clause is spelled identically by both engines.

    _checks_placeholder = "%s"

    def _checks_query(self, sql: str, params: tuple = ()) -> list[tuple]:
        return list(self._fetchall(sql, params))

    def _checks_exec(self, sql: str, params: tuple = ()) -> int:
        if self._checks_cursor is not None:
            self._checks_cursor.execute(sql, params)
            return int(self._checks_cursor.rowcount or 0)
        with self._cursor() as cur:
            cur.execute(sql, params)
            rowcount = int(cur.rowcount or 0)
        self._commit()
        return rowcount

    # The cursor `_checks_atomic` is holding, or None outside one, with the
    # guard that decides who may set it.
    _checks_cursor: Any = None
    _checks_depth = 0

    @contextmanager
    def _checks_atomic(self):  # type: ignore[no-untyped-def]
        """Write a whole check run on a dedicated connection, or none of it.

        A *dedicated* one, through `_transaction_cursor`, rather than deferring
        the commits on the shared handle. The shared connection is exactly
        that — shared — so another write finishing on it mid-run would commit
        this run's half-written rows along with its own, which is the failure
        the transaction exists to prevent. The same reasoning the governed
        learning transitions already use.

        Guarded by a re-entrant lock and a depth count rather than a bare
        cursor check. A bare check cannot tell a genuinely nested call from an
        unrelated concurrent one on the same store, so a second writer would
        silently borrow the first's cursor — and have its results committed, or
        rolled back, by a call that had nothing to do with it.
        """
        with self._checks_lock:
            if self._checks_depth:  # pragma: no cover - not nested today
                self._checks_depth += 1
                try:
                    yield
                finally:
                    self._checks_depth -= 1
                return
            with self._transaction_cursor() as cur:
                self._checks_cursor = cur
                self._checks_depth = 1
                try:
                    yield
                finally:
                    self._checks_depth = 0
                    self._checks_cursor = None

    def _checks_scope(self) -> tuple[str, tuple[Any, ...]]:
        """Pin check reads to this store's repository.

        One table holds every repository here, so an unscoped read would return
        another repo's results to a caller that asked about this one. The
        org-wide handle (empty owner/repo) is the deliberate exception.
        """
        clauses = []
        params: list[Any] = []
        if self._owner:
            clauses.append(" AND owner = %s")
            params.append(self._owner)
        if self._repo:
            clauses.append(" AND repo = %s")
            params.append(self._repo)
        return "".join(clauses), tuple(params)

    # ── Phase 7C ──
    #
    # The triage mixin's primitives, shaped exactly like the check mixin's
    # above and for the same reasons — including the dedicated connection,
    # because a run and its candidates have to become visible together and the
    # shared handle is shared.

    _triage_placeholder = "%s"

    def _triage_query(self, sql: str, params: tuple = ()) -> list[tuple]:
        return list(self._fetchall(sql, params))

    def _triage_exec(self, sql: str, params: tuple = ()) -> int:
        if self._triage_cursor is not None:
            self._triage_cursor.execute(sql, params)
            return int(self._triage_cursor.rowcount or 0)
        with self._cursor() as cur:
            cur.execute(sql, params)
            rowcount = int(cur.rowcount or 0)
        self._commit()
        return rowcount

    # The cursor `_triage_atomic` is holding, or None outside one.
    _triage_cursor: Any = None
    _triage_depth = 0

    @contextmanager
    def _triage_atomic(self):  # type: ignore[no-untyped-def]
        """Write a whole triage run on a dedicated connection, or none of it."""
        with self._triage_lock:
            if self._triage_depth:  # pragma: no cover - not nested today
                self._triage_depth += 1
                try:
                    yield
                finally:
                    self._triage_depth -= 1
                return
            with self._transaction_cursor() as cur:
                self._triage_cursor = cur
                self._triage_depth = 1
                try:
                    yield
                finally:
                    self._triage_depth = 0
                    self._triage_cursor = None

    def _triage_scope(self) -> tuple[str, tuple[Any, ...]]:
        """Pin triage reads to this store's repository.

        One table holds every repository here, so an unscoped read would hand
        a caller another repository's suggestions — which name people.
        """
        clauses = []
        params: list[Any] = []
        if self._owner:
            clauses.append(" AND owner = %s")
            params.append(self._owner)
        if self._repo:
            clauses.append(" AND repo = %s")
            params.append(self._repo)
        return "".join(clauses), tuple(params)

    # ── Phase 5 ──
    #
    # The autofix mixin's primitives. The claim query is the one statement the
    # two engines cannot share: without `FOR UPDATE SKIP LOCKED` two Postgres
    # workers polling at the same moment would read the same id, and one of
    # them would spend a round trip losing the race on every single poll.

    _autofix_placeholder = "%s"
    _autofix_insert_ignore = "INSERT INTO"

    def _autofix_query(self, sql: str, params: tuple = ()) -> list[tuple]:
        return list(self._fetchall(sql, params))

    def _autofix_exec(self, sql: str, params: tuple = ()) -> int:
        # `INSERT INTO` alone would raise on a duplicate key. Postgres spells
        # the SQLite `INSERT OR IGNORE` as a conflict clause, which has to sit
        # after the VALUES list rather than in the verb, so it is appended here
        # instead of being baked into every shared statement.
        if sql.lstrip().upper().startswith("INSERT INTO") and "ON CONFLICT" not in sql.upper():
            sql = f"{sql} ON CONFLICT DO NOTHING"
        with self._cursor() as cur:
            cur.execute(sql, params)
            rowcount = int(cur.rowcount or 0)
        self._commit()
        return rowcount

    # Namespace for the autofix advisory locks, so a key collision would have
    # to come from another autofix lock rather than from anything else in the
    # install that reaches for `pg_advisory_xact_lock`. The bytes spell "mira".
    _AUTOFIX_LOCK_NAMESPACE = 0x6D697261

    def _autofix_exec_guarded(self, sql: str, params: tuple = (), *, lock_key: str) -> int:
        """Serialise admission-control writes for one repository.

        The SQLite version of this needs no lock, because a write there holds
        the database. Postgres gives each statement a snapshot instead, so
        `INSERT … SELECT … WHERE (SELECT COUNT(*)) < n` is a count-then-create
        race dressed as one statement: two of them running together both see
        the same free capacity and both take it, and the per-repository ceiling
        is not a ceiling. `pg_advisory_xact_lock` blocks the second until the
        first commits, so the count the insert depends on is the count after
        every earlier insert.

        Transaction-scoped, so the lock is released by the commit and cannot
        outlive a crashed request. Its own connection, because the shared one
        is in autocommit — where there is no transaction for the lock to be
        scoped to, and it would be released the instant it was taken.
        """
        if sql.lstrip().upper().startswith("INSERT INTO") and "ON CONFLICT" not in sql.upper():
            sql = f"{sql} ON CONFLICT DO NOTHING"
        with self._transaction_cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
                (self._AUTOFIX_LOCK_NAMESPACE, lock_key),
            )
            cur.execute(sql, params)
            return int(cur.rowcount or 0)

    def _autofix_claim_ids(self, sql: str, params: tuple) -> list[int]:
        """Rows no other worker is already looking at.

        `SKIP LOCKED` rather than a plain read: the conditional UPDATE that
        follows is still the arbiter, but skipping locked rows means a busy
        install's workers pick *different* jobs instead of all queueing behind
        the oldest one.
        """
        with self._transaction_cursor() as cur:
            cur.execute(f"{sql} FOR UPDATE SKIP LOCKED", params)
            return [int(row[0]) for row in cur.fetchall()]

    def _autofix_scope(self) -> tuple[str, tuple[Any, ...]]:
        """Pin autofix reads to this store's repository.

        One table holds every repository here, so an unscoped read would return
        another repo's jobs to a caller that asked about this one — and, worse,
        would let a worker scoped to one repository take a lease on another's
        work. The org-wide handle (empty owner/repo) is the deliberate
        exception, and is what the shared worker runs as.
        """
        clauses = []
        params: list[Any] = []
        if self._owner:
            clauses.append(" AND owner = %s")
            params.append(self._owner)
        if self._repo:
            clauses.append(" AND repo = %s")
            params.append(self._repo)
        return "".join(clauses), tuple(params)

    def record_rule_evaluations(self, evaluations: list[RuleEvaluation]) -> int:
        """Persist rule exposures idempotently; return how many were new.

        `ON CONFLICT DO NOTHING` on `evaluation_key` gives the same retry and
        concurrency guarantee as the SQLite path: the same exposure recorded
        twice stays one row.
        """
        if not evaluations:
            return 0
        now = time.time()
        created = 0
        with self._cursor() as cur:
            for evaluation in evaluations:
                cur.execute(
                    "INSERT INTO rule_evaluations "
                    "(evaluation_key, review_id, rule_id, rule_version, rule_origin, "
                    "scope_type, scope_value, category, decision, finding_id, platform, "
                    "owner, repo, pr_number, pr_author, head_sha, detail_json, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                    "%s, %s, %s) ON CONFLICT(evaluation_key) DO NOTHING RETURNING id",
                    (
                        evaluation.evaluation_key,
                        evaluation.review_id,
                        evaluation.rule_id,
                        evaluation.rule_version,
                        evaluation.rule_origin,
                        evaluation.scope_type,
                        evaluation.scope_value,
                        evaluation.category,
                        evaluation.decision,
                        evaluation.finding_id,
                        evaluation.platform,
                        evaluation.owner or self._owner,
                        evaluation.repo or self._repo,
                        evaluation.pr_number,
                        evaluation.pr_author,
                        evaluation.head_sha,
                        evaluation.detail_json,
                        evaluation.created_at or now,
                    ),
                )
                if cur.fetchone() is not None:
                    created += 1
        self._commit()
        return created

    def link_rule_evaluations(self, evaluation_keys: list[str], review_id: int) -> None:
        if not evaluation_keys or not review_id:
            return
        with self._cursor() as cur:
            for key in evaluation_keys:
                cur.execute(
                    "UPDATE rule_evaluations SET review_id=%s "
                    "WHERE evaluation_key=%s AND review_id=0",
                    (review_id, key),
                )
        self._commit()

    def record_learning_audit_event(
        self,
        *,
        event_type: str,
        rule_id: int = 0,
        actor: str = "",
        summary: str = "",
        detail: dict | None = None,
    ) -> int:
        row = self._fetchone(
            "INSERT INTO learning_audit_events "
            "(owner, repo, event_type, rule_id, actor, summary, detail_json, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (
                self._owner,
                self._repo,
                event_type,
                rule_id,
                actor,
                summary,
                json.dumps(detail or {}, sort_keys=True),
                time.time(),
            ),
        )
        self._commit()
        return int(row[0]) if row else 0

    def list_learning_audit_events(
        self, *, rule_id: int = 0, limit: int = 100, offset: int = 0
    ) -> list[dict]:
        # An empty owner/repo is the deliberate org-wide handle, so filter on
        # each component only when the store is actually scoped to it.
        clauses: list[str] = []
        params: list[Any] = []
        if self._owner:
            clauses.append("owner=%s")
            params.append(self._owner)
        if self._repo:
            clauses.append("repo=%s")
            params.append(self._repo)
        clause = f"WHERE {' AND '.join(clauses)}" if clauses else "WHERE 1=1"
        if rule_id:
            clause += " AND rule_id=%s"
            params.append(rule_id)
        rows = self._fetchall(
            "SELECT id, event_type, rule_id, actor, summary, detail_json, created_at, "
            f"owner, repo FROM learning_audit_events {clause} "
            "ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
            (*params, limit, offset),
        )
        return [
            {
                "id": r[0],
                "event_type": r[1],
                "rule_id": r[2],
                "actor": r[3],
                "summary": r[4],
                "detail_json": r[5],
                "created_at": r[6],
                "owner": r[7],
                "repo": r[8],
            }
            for r in rows
        ]

    def replace_manifest_packages(
        self,
        file_path: str,
        packages: list[dict],
    ) -> int:
        from mira.index.store import PackageManifestRow  # noqa: F401

        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM package_manifests WHERE owner=%s AND repo=%s AND file_path=%s",
                (self._owner, self._repo, file_path),
            )
            if packages:
                rows = [
                    (
                        self._owner,
                        self._repo,
                        p["name"],
                        p["kind"],
                        p["version"],
                        p["file_path"],
                        1 if p.get("is_dev") else 0,
                        now,
                        p.get("license") or "",
                    )
                    for p in packages
                ]
                cur.executemany(
                    "INSERT INTO package_manifests "
                    "(owner, repo, name, kind, version, file_path, is_dev, updated_at, license) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (owner, repo, name, kind, file_path) DO UPDATE SET "
                    "version=EXCLUDED.version, is_dev=EXCLUDED.is_dev, "
                    "updated_at=EXCLUDED.updated_at, license=EXCLUDED.license",
                    rows,
                )
        self._commit()
        return len(packages)

    def list_manifest_packages(self):  # type: ignore[no-untyped-def]
        from mira.index.store import PackageManifestRow

        rows = self._fetchall(
            "SELECT id, name, kind, version, file_path, is_dev, updated_at, license "
            "FROM package_manifests WHERE owner=%s AND repo=%s "
            "ORDER BY LOWER(name)",
            (self._owner, self._repo),
        )
        return [
            PackageManifestRow(
                id=r[0],
                name=r[1],
                kind=r[2],
                version=r[3],
                file_path=r[4],
                is_dev=bool(r[5]),
                updated_at=r[6],
                license=r[7] or "",
            )
            for r in rows
        ]

    def get_package_licenses(
        self, keys: list[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], tuple[str, str, float]]:
        out: dict[tuple[str, str, str], tuple[str, str, float]] = {}
        unique = list(dict.fromkeys(keys))
        for start in range(0, len(unique), 200):
            batch = unique[start : start + 200]
            placeholders = ", ".join(["(%s, %s, %s)"] * len(batch))
            rows = self._fetchall(
                "SELECT kind, name, version, license, source, fetched_at FROM package_licenses "
                f"WHERE (kind, name, version) IN ({placeholders})",
                tuple(v for key in batch for v in key),
            )
            for r in rows:
                out[(r[0], r[1], r[2])] = (r[3], r[4], r[5])
        return out

    def upsert_package_licenses(self, rows: list[tuple[str, str, str, str, str]]) -> None:
        if not rows:
            return
        now = time.time()
        with self._cursor() as cur:
            cur.executemany(
                "INSERT INTO package_licenses "
                "(kind, name, version, license, source, fetched_at) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (kind, name, version) DO UPDATE SET "
                "license=EXCLUDED.license, source=EXCLUDED.source, "
                "fetched_at=EXCLUDED.fetched_at",
                [(*r, now) for r in rows],
            )
        self._commit()

    def clear_manifest_packages_for_missing_files(self, live_paths: set[str]) -> int:
        rows = self._fetchall(
            "SELECT DISTINCT file_path FROM package_manifests WHERE owner=%s AND repo=%s",
            (self._owner, self._repo),
        )
        existing = {r[0] for r in rows}
        stale = existing - live_paths
        if not stale:
            return 0
        with self._cursor() as cur:
            cur.executemany(
                "DELETE FROM package_manifests WHERE owner=%s AND repo=%s AND file_path=%s",
                [(self._owner, self._repo, p) for p in stale],
            )
        self._commit()
        return len(stale)

    # ── Vulnerabilities ──

    def replace_vulnerabilities_for_package(
        self,
        package_name: str,
        ecosystem: str,
        package_version: str,
        vulns: list[dict],
    ) -> int:
        now = time.time()
        existing = {
            r[0]: r[1]
            for r in self._fetchall(
                "SELECT cve_id, first_seen_at FROM vulnerabilities "
                "WHERE owner=%s AND repo=%s AND package_name=%s "
                "AND ecosystem=%s AND package_version=%s",
                (self._owner, self._repo, package_name, ecosystem, package_version),
            )
        }
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM vulnerabilities "
                "WHERE owner=%s AND repo=%s AND package_name=%s "
                "AND ecosystem=%s AND package_version=%s",
                (self._owner, self._repo, package_name, ecosystem, package_version),
            )
            if vulns:
                rows = [
                    (
                        self._owner,
                        self._repo,
                        package_name,
                        ecosystem,
                        package_version,
                        v["cve_id"],
                        v.get("summary", ""),
                        v.get("severity", "unknown"),
                        v.get("advisory_url", ""),
                        v.get("fixed_in", ""),
                        existing.get(v["cve_id"], now),
                        now,
                    )
                    for v in vulns
                ]
                cur.executemany(
                    "INSERT INTO vulnerabilities "
                    "(owner, repo, package_name, ecosystem, package_version, "
                    "cve_id, summary, severity, advisory_url, fixed_in, "
                    "first_seen_at, last_seen_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    rows,
                )
        self._commit()
        return len(vulns)

    def prune_stale_vulnerabilities(self, active_keys: set[tuple[str, str, str]]) -> int:
        """Delete vulnerability rows whose (name, ecosystem, version) tuple
        is no longer in this repo's dependency set.

        Called by the OSV poller before each scan so that, e.g., when a
        manifest constraint (`>=1.30`) is replaced by a lockfile resolution
        (`1.81.10`), the stale `1.30` advisories don't linger in the UI.
        """
        rows = self._fetchall(
            "SELECT DISTINCT package_name, ecosystem, package_version "
            "FROM vulnerabilities WHERE owner=%s AND repo=%s",
            (self._owner, self._repo),
        )
        stale = [(n, e, v) for n, e, v in rows if (n, e, v) not in active_keys]
        if not stale:
            return 0
        with self._cursor() as cur:
            cur.executemany(
                "DELETE FROM vulnerabilities WHERE owner=%s AND repo=%s "
                "AND package_name=%s AND ecosystem=%s AND package_version=%s",
                [(self._owner, self._repo, *k) for k in stale],
            )
        self._commit()
        return len(stale)

    def list_vulnerabilities(self):  # type: ignore[no-untyped-def]
        from mira.index.store import VulnerabilityRow

        rows = self._fetchall(
            "SELECT id, package_name, ecosystem, package_version, cve_id, "
            "summary, severity, advisory_url, fixed_in, first_seen_at, last_seen_at "
            "FROM vulnerabilities WHERE owner=%s AND repo=%s "
            "ORDER BY CASE severity "
            "WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
            "WHEN 'moderate' THEN 2 WHEN 'low' THEN 3 ELSE 4 END, "
            "LOWER(package_name)",
            (self._owner, self._repo),
        )
        return [
            VulnerabilityRow(
                id=r[0],
                package_name=r[1],
                ecosystem=r[2],
                package_version=r[3],
                cve_id=r[4],
                summary=r[5],
                severity=r[6],
                advisory_url=r[7],
                fixed_in=r[8],
                first_seen_at=r[9],
                last_seen_at=r[10],
            )
            for r in rows
        ]

    def count_vulnerabilities_by_severity(self) -> dict[str, int]:
        rows = self._fetchall(
            "SELECT severity, COUNT(*) FROM vulnerabilities "
            "WHERE owner=%s AND repo=%s GROUP BY severity",
            (self._owner, self._repo),
        )
        return {r[0]: r[1] for r in rows}

    def close(self) -> None:
        """No-op — connection is shared across all instances."""


def reset_learning_org_wide(url: str, include_manual: bool = False) -> dict[str, int]:
    """Start learning from zero across the whole install (rules first, then candidates)."""
    from mira.index.store import _reset_learning_sql

    delete_sql, archive_sql = _reset_learning_sql(include_manual, "%s")
    now = time.time()
    with _pg_cursor(url) as cur:
        cur.execute(archive_sql, (now, now))
        archived = cur.rowcount
        cur.execute(delete_sql)
        deleted = cur.rowcount
    return {"candidates_deleted": deleted, "rules_archived": archived}
