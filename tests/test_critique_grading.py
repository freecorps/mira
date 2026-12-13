"""Evidence-graded self-critique: keep rule, hunk evidence, verdict parsing."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from mira.core.passes import (
    _MAX_HUNK_EVIDENCE_CHARS,
    _critique_keep,
    _hunk_evidence,
    self_critique,
)
from mira.models import FileChangeType, FileDiff, HunkInfo, ReviewComment, Severity


def _comment(
    severity: Severity = Severity.WARNING,
    confidence: float = 0.9,
    line: int = 10,
    title: str = "t",
) -> ReviewComment:
    return ReviewComment(
        path="app.py",
        line=line,
        end_line=None,
        severity=severity,
        category="bug",
        title=title,
        body="body",
        confidence=confidence,
    )


class TestKeepRule:
    def test_proven_always_kept(self):
        c = _comment(severity=Severity.NITPICK, confidence=0.1)
        assert _critique_keep({"evidence": "proven"}, c)

    def test_unsupported_always_dropped(self):
        c = _comment(severity=Severity.BLOCKER, confidence=1.0)
        assert not _critique_keep({"evidence": "unsupported"}, c)

    def test_plausible_kept_only_when_severe_and_confident(self):
        assert _critique_keep({"evidence": "plausible"}, _comment(Severity.WARNING, confidence=0.8))
        assert _critique_keep({"evidence": "plausible"}, _comment(Severity.BLOCKER, 0.95))
        assert _critique_keep({"evidence": "plausible"}, _comment(Severity.WARNING, 0.7))
        assert not _critique_keep({"evidence": "plausible"}, _comment(Severity.WARNING, 0.65))
        assert not _critique_keep({"evidence": "plausible"}, _comment(Severity.SUGGESTION, 0.95))

    def test_plausible_floor_is_a_dial(self):
        """review.critique_plausible_min_confidence trades recall for precision."""
        c = _comment(Severity.WARNING, 0.7)
        assert not _critique_keep({"evidence": "plausible"}, c, plausible_min_confidence=0.8)
        assert _critique_keep({"evidence": "proven"}, c, plausible_min_confidence=0.99)

    def test_legacy_keep_boolean_honored(self):
        c = _comment()
        assert _critique_keep({"keep": True}, c)
        assert not _critique_keep({"keep": False}, c)
        assert not _critique_keep({}, c)


class TestHunkEvidence:
    def _file(self) -> FileDiff:
        return FileDiff(
            path="app.py",
            change_type=FileChangeType.MODIFIED,
            hunks=[
                HunkInfo(1, 5, 1, 5, "hunk-one content"),
                HunkInfo(20, 10, 8, 10, "hunk-two content"),
            ],
        )

    def test_picks_covering_hunk(self):
        c = _comment(line=10)
        evidence = _hunk_evidence(c, [self._file()])
        assert "hunk-two content" in evidence
        assert "hunk-one" not in evidence
        # Numbered like the reviewer's diff: the hunk starts at new line 8.
        assert evidence.lstrip().startswith("8 ")

    def test_no_match_returns_empty(self):
        c = _comment(line=100)
        assert _hunk_evidence(c, [self._file()]) == ""
        assert _hunk_evidence(c, None) == ""
        assert _hunk_evidence(c, []) == ""

    def test_long_hunks_truncated(self):
        f = FileDiff(
            path="app.py",
            change_type=FileChangeType.MODIFIED,
            hunks=[HunkInfo(1, 5, 1, 50, "x" * 5000)],
        )
        out = _hunk_evidence(_comment(line=10), [f])
        assert len(out) <= _MAX_HUNK_EVIDENCE_CHARS + 1
        assert out.endswith("…")


class TestEvidenceGradedCritique:
    @pytest.mark.asyncio
    async def test_grades_applied_through_llm_flow(self, monkeypatch):
        comments = [
            _comment(title="proven bug"),
            _comment(title="plausible low-sev", severity=Severity.SUGGESTION),
            _comment(title="unsupported claim", severity=Severity.BLOCKER),
        ]
        response = json.dumps(
            {
                "verdicts": [
                    {"index": 0, "evidence": "proven", "reason": "shown in diff"},
                    {"index": 1, "evidence": "plausible", "reason": "depends on caller"},
                    {"index": 2, "evidence": "unsupported", "reason": "code contradicts"},
                ]
            }
        )
        from mira.llm import provider as provider_mod

        captured = {}

        async def fake_complete_with_tools(self, messages, tools, temperature=None):
            captured["prompt"] = messages[0]["content"]
            return response

        monkeypatch.setattr(
            provider_mod.LLMProvider, "complete_with_tools", fake_complete_with_tools
        )

        diff_files = [
            FileDiff(
                path="app.py",
                change_type=FileChangeType.MODIFIED,
                hunks=[HunkInfo(1, 5, 1, 50, "+    def should_block?(email)")],
            )
        ]
        kept = await self_critique(AsyncMock(), comments, diff_files=diff_files)

        assert [c.title for c in kept] == ["proven bug"]
        # The critic saw the actual hunk, not just the citation.
        assert "should_block?" in captured["prompt"]

    @pytest.mark.asyncio
    async def test_audit_records_dropped_with_evidence_and_reason(self, monkeypatch):
        comments = [
            _comment(title="kept bug"),
            _comment(title="dropped claim", severity=Severity.BLOCKER),
        ]
        response = json.dumps(
            {
                "verdicts": [
                    {"index": 0, "evidence": "proven", "reason": "shown"},
                    {"index": 1, "evidence": "unsupported", "reason": "code contradicts"},
                ]
            }
        )
        from mira.llm import provider as provider_mod

        async def fake(self, messages, tools, temperature=None):
            return response

        monkeypatch.setattr(provider_mod.LLMProvider, "complete_with_tools", fake)

        audit: list[dict] = []
        await self_critique(AsyncMock(), comments, audit=audit)

        assert len(audit) == 1
        entry = audit[0]
        assert entry["stage"] == "self_critique"
        assert entry["title"] == "dropped claim"
        assert entry["reason"] == "unsupported: code contradicts"

    @pytest.mark.asyncio
    async def test_audit_records_missing_verdict(self, monkeypatch):
        comments = [_comment(title="no verdict for me")]
        from mira.llm import provider as provider_mod

        async def fake(self, messages, tools, temperature=None):
            return json.dumps({"verdicts": []})

        monkeypatch.setattr(provider_mod.LLMProvider, "complete_with_tools", fake)

        audit: list[dict] = []
        kept = await self_critique(AsyncMock(), comments, audit=audit)

        assert kept == []
        assert audit[0]["reason"].startswith("no-verdict:")


class _Source:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files
        self.asked: list[str] = []

    async def fetch(self, path: str) -> str:
        self.asked.append(path)
        return self.files.get(path, "")


@pytest.mark.asyncio
async def test_a_draft_dropped_for_want_of_another_file_is_graded_again_with_it():
    """50 of 74 critique drops in a week were `plausible`: the proof was elsewhere."""
    comments = [_comment(Severity.SUGGESTION, title="stale caller")]
    critic = AsyncMock()
    critic.complete_with_tools = AsyncMock(
        side_effect=[
            json.dumps(
                {
                    "verdicts": [
                        {
                            "index": 0,
                            "evidence": "plausible",
                            "reason": "depends on the caller",
                            "settle_with": {"path": "caller.py", "symbol": "run("},
                        }
                    ]
                }
            ),
            json.dumps({"verdicts": [{"index": 0, "evidence": "proven", "reason": "shown"}]}),
        ]
    )
    source = _Source({"app.py": "x\n" * 20, "caller.py": "a\nrun(1, 2, 3)\nb\n"})

    kept = await self_critique(AsyncMock(), comments, source_fetcher=source, critic_llm=critic)

    assert [c.title for c in kept] == ["stale caller"]
    second = critic.complete_with_tools.await_args_list[1].kwargs["messages"][0]["content"]
    assert "run(1, 2, 3)" in second
    assert "caller.py" in source.asked


@pytest.mark.asyncio
async def test_a_plausible_draft_naming_no_file_gets_no_second_call():
    comments = [_comment(Severity.SUGGESTION)]
    critic = AsyncMock()
    critic.complete_with_tools = AsyncMock(
        return_value=json.dumps(
            {"verdicts": [{"index": 0, "evidence": "plausible", "reason": "runtime value"}]}
        )
    )
    kept = await self_critique(AsyncMock(), comments, source_fetcher=_Source({}), critic_llm=critic)
    assert kept == []
    assert critic.complete_with_tools.await_count == 1


def test_focused_indices_normalize_before_rejecting_duplicate_grades():
    from mira.core.passes import _unique_grades

    def grade(index):
        return {"index": index, "evidence": "proven", "reason": "confirmed"}

    assert _unique_grades([grade("0")]) == [grade(0)]
    assert _unique_grades([grade(0), grade("0"), grade("1")]) == [grade(1)]
    for invalid in (True, False, -1, 0.0, "0.0", "-1", "0e0", "0" * 5000):
        assert _unique_grades([grade(invalid)]) == []
