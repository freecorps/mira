"""The staged review pipeline: context first, at most two thinking calls, never partial."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.config import MiraConfig
from mira.core.engine import ReviewEngine
from mira.core.staged_review import (
    PartOutcome,
    ReviewBudget,
    StagedSettings,
    build_context_pack,
    hedged,
    related_tests,
    review_part,
    run_lookups,
    within,
)
from mira.llm import concurrency
from mira.llm.agentic_tools import AgenticToolExecutor

SETTINGS = StagedSettings(call_timeout=5.0, degraded_seconds=2.0, max_lookups=4)
MESSAGES = [
    {"role": "system", "content": "You are a reviewer."},
    {"role": "user", "content": "### `src/a.py`\n+x = 1"},
]


def review_json(*titles: str) -> str:
    return json.dumps(
        {
            "comments": [
                {
                    "path": "src/a.py",
                    "line": 1,
                    "severity": "warning",
                    "category": "bug",
                    "title": title,
                    "body": f"{title}, shown by the diff.",
                    "confidence": 0.9,
                    "existing_code": "x = 1",
                }
                for title in titles
            ],
            "summary": "checked",
        }
    )


def submit(*titles: str) -> dict:
    """An agentic turn that submits the review."""
    return {
        "content": "",
        "tool_calls": [
            {"id": "s", "function": {"name": "submit_review", "arguments": review_json(*titles)}}
        ],
    }


def lookups(*calls: tuple[str, dict]) -> dict:
    """An agentic turn that asks for lookups."""
    return {
        "content": "",
        "reasoning_content": "I should check the callers.",
        "tool_calls": [
            {"id": f"c{i}", "function": {"name": name, "arguments": json.dumps(args)}}
            for i, (name, args) in enumerate(calls)
        ],
    }


class FakeExecutor:
    tools = [{"type": "function", "function": {"name": "read_file"}}]

    def __init__(self, delay: float = 0.0) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.delay = delay
        self.active = 0
        self.peak = 0

    async def execute(self, name: str, args: dict) -> str:
        self.calls.append((name, args))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.active -= 1
        return f"result of {name} {args}"


def _tool_names(call) -> list[str]:
    return [t["function"]["name"] for t in call.kwargs["tools"]]


# ── review_part ──


async def test_one_thinking_call_when_the_context_is_enough():
    llm = MagicMock()
    llm.complete_agentic = AsyncMock(return_value=submit("Off by one"))
    outcome = PartOutcome()
    raw = await review_part(
        llm,
        MESSAGES,
        deadline_at=time.monotonic() + 30,
        settings=SETTINGS,
        executor=FakeExecutor(),
        outcome=outcome,
    )
    assert json.loads(raw)["comments"][0]["title"] == "Off by one"
    assert outcome.thinking_calls == 1 and not outcome.degraded
    call = llm.complete_agentic.call_args
    assert _tool_names(call) == ["read_file", "submit_review"]
    system = call.args[0][0]["content"]
    assert "## Context and lookups" in system and "**one** round" in system


async def test_one_round_of_lookups_runs_together_then_the_last_turn_can_only_submit():
    llm = MagicMock()
    llm.complete_agentic = AsyncMock(
        side_effect=[
            lookups(("find_usages", {"symbol": "load"}), ("read_file", {"path": "src/b.py"})),
            submit("Confirmed", "New one"),
        ]
    )
    executor = FakeExecutor(delay=0.05)
    outcome = PartOutcome()
    raw = await review_part(
        llm,
        MESSAGES,
        deadline_at=time.monotonic() + 120,
        settings=SETTINGS,
        executor=executor,
        outcome=outcome,
    )
    assert [c["title"] for c in json.loads(raw)["comments"]] == ["Confirmed", "New one"]
    assert outcome.thinking_calls == 2
    assert [name for name, _ in executor.calls] == ["find_usages", "read_file"]
    assert executor.peak == 2  # side by side
    first, second = llm.complete_agentic.call_args_list
    assert _tool_names(second) == ["submit_review"]
    convo = second.args[0]
    # The first prompt byte for byte, then the turn, its reasoning, the results.
    assert convo[: len(MESSAGES)][1] == first.args[0][1]
    assistant = next(m for m in convo if m["role"] == "assistant")
    assert assistant["reasoning_content"] == "I should check the callers."
    tool_msgs = [m for m in convo if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c0", "c1"]
    assert "result of find_usages" in tool_msgs[0]["content"]
    assert convo[-1]["role"] == "user" and "last turn" in convo[-1]["content"]
    assert [label for label, _ in outcome.evidence] == [
        "find_usages(symbol='load')",
        "read_file(path='src/b.py')",
    ]


async def test_never_more_than_two_thinking_calls_or_one_round_of_lookups():
    llm = MagicMock()
    # The last turn asks for more lookups instead of submitting: none run.
    llm.complete_agentic = AsyncMock(
        side_effect=[
            lookups(*[("grep_repo", {"pattern": f"p{i}"}) for i in range(6)]),
            lookups(("read_file", {"path": "x"})),
            submit("never"),
        ]
    )
    degraded = MagicMock()
    degraded.review = AsyncMock(return_value=review_json("Read without thinking"))
    executor = FakeExecutor()
    outcome = PartOutcome()
    raw = await review_part(
        llm,
        MESSAGES,
        deadline_at=time.monotonic() + 120,
        settings=SETTINGS,
        executor=executor,
        degraded_llm=degraded,
        outcome=outcome,
    )
    assert llm.complete_agentic.await_count == 2 and outcome.thinking_calls == 2
    assert len(executor.calls) == 4  # capped at max_lookups, one round
    over = [m for m in llm.complete_agentic.call_args_list[1].args[0] if m["role"] == "tool"]
    assert len(over) == 6 and "not run" in over[-1]["content"]
    assert outcome.degraded
    # The degraded read carries what the lookups found.
    assert "## Lookups already made" in degraded.review.call_args.args[0][-1]["content"]
    assert json.loads(raw)["comments"][0]["title"] == "Read without thinking"


async def test_a_review_written_as_text_is_taken():
    llm = MagicMock()
    llm.complete_agentic = AsyncMock(return_value={"content": review_json("In prose")})
    raw = await review_part(
        llm, MESSAGES, deadline_at=None, settings=SETTINGS, executor=FakeExecutor()
    )
    assert json.loads(raw)["comments"][0]["title"] == "In prose"


async def test_a_thinking_call_that_times_out_is_read_once_without_thinking(monkeypatch):
    import mira.core.staged_review as module

    async def slow(*_a, **_kw):
        await asyncio.sleep(10)

    monkeypatch.setattr(module, "_MIN_THINKING_SECONDS", 0.1)
    llm = MagicMock()
    llm.complete_agentic = AsyncMock(side_effect=slow)
    degraded = MagicMock()
    degraded.review = AsyncMock(return_value=review_json("Seen without thinking"))
    outcome = PartOutcome()
    settings = StagedSettings(call_timeout=0.2, degraded_seconds=2.0, max_lookups=4)
    raw = await review_part(
        llm,
        MESSAGES,
        deadline_at=time.monotonic() + 60,
        settings=settings,
        executor=FakeExecutor(),
        degraded_llm=degraded,
        outcome=outcome,
    )
    assert json.loads(raw)["comments"][0]["title"] == "Seen without thinking"
    assert outcome.degraded and outcome.thinking_calls == 1
    assert llm.complete_agentic.await_count == 1  # never re-run from scratch
    # The degraded read gets the plain prompt (no lookup instructions).
    assert degraded.review.call_args.args[0] == MESSAGES


async def test_past_the_deadline_the_part_is_still_read_without_thinking():
    llm = MagicMock()
    llm.complete_agentic = AsyncMock(return_value=submit("never"))
    degraded = MagicMock()
    degraded.review = AsyncMock(return_value=review_json("Read late"))
    outcome = PartOutcome()
    raw = await review_part(
        llm,
        MESSAGES,
        deadline_at=time.monotonic() - 5,
        settings=SETTINGS,
        executor=FakeExecutor(),
        degraded_llm=degraded,
        outcome=outcome,
    )
    assert json.loads(raw)["comments"][0]["title"] == "Read late"
    assert outcome.thinking_calls == 0 and outcome.degraded
    llm.complete_agentic.assert_not_awaited()


@pytest.mark.parametrize(
    "answer",
    [{"content": "I think it is fine."}, {"content": "", "tool_calls": []}, RuntimeError("length")],
)
async def test_an_unusable_or_failed_answer_degrades(answer):
    llm = MagicMock()
    llm.complete_agentic = AsyncMock(
        side_effect=answer if isinstance(answer, Exception) else [answer]
    )
    degraded = MagicMock()
    degraded.review = AsyncMock(return_value=review_json("Recovered"))
    outcome = PartOutcome()
    raw = await review_part(
        llm,
        MESSAGES,
        deadline_at=time.monotonic() + 60,
        settings=SETTINGS,
        executor=FakeExecutor(),
        degraded_llm=degraded,
        outcome=outcome,
    )
    assert json.loads(raw)["comments"][0]["title"] == "Recovered"
    assert outcome.degraded and outcome.errors


async def test_a_failed_degraded_read_raises():
    llm = MagicMock()
    llm.complete_agentic = AsyncMock(side_effect=RuntimeError("offline"))
    degraded = MagicMock()
    degraded.review = AsyncMock(side_effect=RuntimeError("still offline"))
    with pytest.raises(RuntimeError, match="still offline"):
        await review_part(
            llm,
            MESSAGES,
            deadline_at=time.monotonic() + 60,
            settings=SETTINGS,
            executor=FakeExecutor(),
            degraded_llm=degraded,
        )


async def test_without_degrading_a_failure_raises_instead_of_a_third_call():
    llm = MagicMock()
    llm.complete_agentic = AsyncMock(side_effect=RuntimeError("offline"))
    llm.review = AsyncMock(return_value=review_json("never"))
    with pytest.raises(RuntimeError):
        await review_part(
            llm,
            MESSAGES,
            deadline_at=time.monotonic() + 60,
            settings=SETTINGS,
            executor=FakeExecutor(),
            degrade=False,
        )
    llm.review.assert_not_awaited()


async def test_without_an_executor_it_is_one_structured_call():
    llm = MagicMock()
    llm.complete_with_tools = AsyncMock(return_value=review_json())
    await review_part(llm, MESSAGES, deadline_at=None, settings=SETTINGS)
    assert _tool_names(llm.complete_with_tools.call_args) == ["submit_review"]
    assert "## Context and lookups" not in llm.complete_with_tools.call_args.args[0][0]["content"]


async def test_lookups_still_running_are_left_out():
    executor = FakeExecutor(delay=5)
    results = await run_lookups(executor, [("find_usages", {"symbol": "x"})], seconds=0.05)
    assert results == [("find_usages(symbol='x')", "[this lookup did not finish in time]")]


# ── hedging ──


async def test_a_silent_call_is_hedged_and_the_first_answer_wins():
    calls = 0
    cancelled = asyncio.Event()

    async def call() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise
        return "second"

    marks: list[bool] = []
    assert await hedged(call, 0.05, on_hedge=lambda: marks.append(True)) == "second"
    assert calls == 2 and marks == [True]
    await asyncio.wait_for(cancelled.wait(), 1)


async def test_a_call_that_has_started_streaming_is_not_hedged():
    calls = 0

    async def call() -> str:
        nonlocal calls
        calls += 1
        concurrency.first_response()  # the stream has begun
        await asyncio.sleep(0.15)
        return "first"

    assert await hedged(call, 0.05) == "first"
    assert calls == 1


async def test_a_hedge_waits_for_the_other_call_when_one_fails():
    calls = 0

    async def call() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(0.1)
            raise RuntimeError("first broke")
        await asyncio.sleep(0.2)
        return "second"

    assert await hedged(call, 0.05) == "second"


# ── budget ──


def test_budget_deadlines_derive_from_what_is_left():
    budget = ReviewBudget(started=100.0, total=300.0)
    assert budget.deadline(0.7) == pytest.approx(310.0)
    assert budget.left(0.9, now=200.0) == pytest.approx(170.0)
    unbounded = ReviewBudget(started=100.0, total=0)
    assert unbounded.deadline(0.7) is None and unbounded.left(0.7) is None


async def test_a_side_stage_never_fails_or_holds_the_review():
    async def slow() -> list:
        await asyncio.sleep(10)
        return ["late"]

    async def broken() -> list:
        raise RuntimeError("broke")

    audit: list = []
    started = time.monotonic()
    assert await within(slow(), 0.05, [], "Slow pass", audit) == []
    assert time.monotonic() - started < 2
    assert await within(broken(), 5, [], "Broken pass", audit) == []
    assert [e["what"] for e in audit] == ["Slow pass", "Broken pass"]


# ── the context pack ──


class SnapshotSource:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    def loaded(self):
        return SimpleNamespace(files=self.files, partial=False)

    async def fetch(self, path: str) -> str | None:
        return self.files.get(path)

    async def tree(self) -> list[str]:
        return list(self.files)


def _diff_file(path: str, start: int, added: list[str]):
    from mira.core.diff_parser import parse_diff

    body = "".join(f"+{line}\n" for line in added)
    text = (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -{start},0 +{start},{len(added)} @@\n{body}"
    )
    return parse_diff(text).files[0]


REPO = {
    "src/store.py": (
        "def load_config(path):\n    data = read_text(path)\n    return parse_settings(data)\n"
    ),
    "src/text.py": "def read_text(path):\n    with open(path) as fh:\n        return fh.read()\n",
    "src/settings.py": "def parse_settings(data):\n    return dict(line.split('=') for line in data)\n",
    "src/app.py": "from store import load_config\n\ndef main():\n    cfg = load_config('a.ini')\n",
    "tests/test_store.py": "def test_load():\n    assert load_config('x')\n",
}


async def test_the_pack_lists_callers_callees_and_related_tests():
    files = [_diff_file("src/store.py", 2, ["    data = read_text(path)"])]
    source = SnapshotSource(REPO)
    executor = AgenticToolExecutor(source_fetcher=source, repo_tree=list(REPO))
    pack = await build_context_pack(files, executor, char_budget=20_000, seconds=10)
    assert "## Code around this change" in pack.text
    assert "Callers of `load_config`" in pack.text
    assert "`src/app.py:4` in `main`" in pack.text
    assert "`read_text` — `src/text.py`" in pack.text
    assert "tests/test_store.py" in pack.text
    assert pack.symbols == ["load_config"] and "read_text" in pack.callees
    assert pack.tests == ["tests/test_store.py"]


async def test_the_pack_holds_to_its_budget_and_never_raises():
    files = [_diff_file("src/store.py", 2, ["    data = read_text(path)"])]
    executor = AgenticToolExecutor(source_fetcher=SnapshotSource(REPO), repo_tree=list(REPO))
    pack = await build_context_pack(files, executor, char_budget=900, seconds=10)
    assert len(pack.text) <= 900

    broken = MagicMock()
    broken._graph.side_effect = RuntimeError("no graph")
    empty = await build_context_pack(files, broken, char_budget=5000, seconds=1)
    assert empty.text == ""


def test_related_tests_skip_the_prs_own_files():
    files = [_diff_file("src/store.py", 1, ["x = 1"]), _diff_file("tests/test_store.py", 1, ["y"])]
    tree = [
        "tests/test_store.py",
        "tests/store_test.go",
        "src/store.spec.ts",
        "tests/test_other.py",
        "tests/fixtures/store.py",
        "tests/test_store_backup.py",
    ]
    assert related_tests(files, tree) == ["src/store.spec.ts", "tests/store_test.go"]


# ── the engine ──


def _engine_config(**review) -> MiraConfig:
    cfg = MiraConfig()
    cfg.review.walkthrough = False
    cfg.review.security_pass = False
    cfg.review.dependency_overlap = False
    cfg.review.self_critique = False
    cfg.review.include_summary = False
    cfg.review.code_context = False
    for key, value in review.items():
        setattr(cfg.review, key, value)
    return cfg


def _diff(paths: list[str], lines: int = 3) -> str:
    out = []
    for path in paths:
        body = "".join(f"+value_{i} = {i}\n" for i in range(lines))
        out.append(
            f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -0,0 +1,{lines} @@\n{body}"
        )
    return "".join(out)


def _model(staged_answer) -> MagicMock:
    model = MagicMock()
    model.count_tokens.side_effect = lambda text: (len(text) + 3) // 4
    model.complete_with_tools = AsyncMock(side_effect=staged_answer)
    model.review = AsyncMock(return_value=json.dumps({"comments": [], "summary": "degraded"}))
    model.usage = {}
    return model


async def test_a_part_out_of_time_is_degraded_not_dropped(monkeypatch):
    """No partial review: the part that cannot think in time is read without it."""
    import mira.core.engine as module
    import mira.core.staged_review as staged
    from mira.models import ReviewChunk

    monkeypatch.setattr(staged, "_MIN_THINKING_SECONDS", 0.1)
    monkeypatch.setattr(
        module, "chunk_files", lambda files, **kw: [ReviewChunk([f]) for f in files]
    )

    async def answer(messages, tools, **_kw):
        if "### `src/slow.py`" in messages[-1]["content"]:
            await asyncio.sleep(30)
        return json.dumps({"comments": [], "summary": "thought"})

    model = _model(answer)
    config = _engine_config(call_timeout_seconds=10, degraded_call_seconds=10)
    config.review.time_budget_seconds = 0
    config.review.call_timeout_seconds = 10
    # The thinking call's own bound is what cuts it here.
    monkeypatch.setattr(
        staged.StagedSettings,
        "from_config",
        classmethod(
            lambda cls, review, streams: cls(call_timeout=0.3, degraded_seconds=5, hedge_after=0)
        ),
    )
    result = await ReviewEngine(config=config, llm=model).review_diff(
        _diff(["src/fast.py", "src/slow.py"])
    )
    assert result.skipped_paths == []
    assert sorted(result.reviewed_paths) == ["src/fast.py", "src/slow.py"]
    assert result.reviewed_files == 2
    parts = [e for e in result.audit if e["stage"] == "staged_part"]
    assert sorted(e["degraded"] for e in parts) == [False, True]
    assert not any(e["stage"] in ("chunk_failed", "chunk_retry") for e in result.audit)
    # The slow part was asked once with thinking, then once without: never re-run.
    slow_calls = [
        c
        for c in model.complete_with_tools.call_args_list
        if "### `src/slow.py`" in c.args[0][-1]["content"]
    ]
    assert len(slow_calls) == 1
    assert model.review.await_count == 1


async def test_a_timed_out_agentic_part_is_not_run_again():
    """The fall-through: a part that timed out was re-run after the others finished."""
    calls = 0

    async def review(messages, temperature=None):
        nonlocal calls
        calls += 1
        await asyncio.sleep(5)
        return json.dumps({"comments": []})

    model = MagicMock()
    model.count_tokens.side_effect = lambda text: (len(text) + 3) // 4
    model.review = AsyncMock(side_effect=review)
    model.usage = {}
    config = _engine_config(pipeline="agentic", part_deadline_seconds=1, chunk_retries=1)
    config.review.system_pass = False
    with pytest.raises(TimeoutError):
        await ReviewEngine(config=config, llm=model).review_diff(_diff(["src/a.py"]))
    assert calls == 1


async def test_a_failed_agentic_part_is_not_counted_unread_after_a_retry_lands(monkeypatch):
    import mira.core.engine as module
    from mira.models import ReviewChunk

    monkeypatch.setattr(
        module, "chunk_files", lambda files, **kw: [ReviewChunk([f]) for f in files]
    )
    attempts = 0

    async def review(messages, temperature=None):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient")
        return json.dumps({"comments": []})

    model = MagicMock()
    model.count_tokens.side_effect = lambda text: (len(text) + 3) // 4
    model.review = AsyncMock(side_effect=review)
    model.usage = {}
    config = _engine_config(pipeline="agentic", chunk_retries=1)
    result = await ReviewEngine(config=config, llm=model).review_diff(_diff(["src/a.py"]))
    assert attempts == 2
    assert result.skipped_paths == [] and result.reviewed_files == 1


async def test_the_whole_pr_pass_is_one_bounded_call_only_with_several_parts(monkeypatch):
    import mira.core.engine as module
    from mira.models import ReviewChunk

    def is_system(messages):
        return "## Changed files" in messages[-1]["content"]

    async def answer(messages, tools, **_kw):
        return json.dumps({"comments": [], "summary": "ok"})

    # One part: no system pass at all.
    model = _model(answer)
    config = _engine_config(system_pass=True, multipass_min_changed_lines=0)
    result = await ReviewEngine(config=config, llm=model).review_diff(_diff(["src/a.py"]))
    assert not any(e["stage"] == "system_pass" for e in result.audit)

    # Two parts: one plain call (never the agentic loop), within the budget.
    monkeypatch.setattr(
        module, "chunk_files", lambda files, **kw: [ReviewChunk([f]) for f in files]
    )
    loop = AsyncMock(side_effect=AssertionError("no agentic loop under staged"))
    monkeypatch.setattr(module, "agentic_review_loop", loop)
    model = _model(answer)
    system_calls = []

    async def review(messages, temperature=None):
        if is_system(messages):
            system_calls.append(messages)
        return json.dumps({"comments": []})

    model.review = AsyncMock(side_effect=review)
    result = await ReviewEngine(config=config, llm=model).review_diff(
        _diff(["src/a.py", "src/b.py"])
    )
    assert len(system_calls) == 1
    assert any(e["stage"] == "system_pass" and e["status"] == "ok" for e in result.audit)
    loop.assert_not_awaited()


async def test_a_broken_security_pass_does_not_fail_a_staged_review(monkeypatch):
    import mira.core.engine as module

    async def broken(*_a, **_kw):
        raise RuntimeError("security pass broke")

    monkeypatch.setattr(module, "security_review_pass", broken)

    async def answer(messages, tools, **_kw):
        return json.dumps({"comments": [], "summary": "ok"})

    config = _engine_config(security_pass=True)
    result = await ReviewEngine(config=config, llm=_model(answer)).review_diff(_diff(["src/a.py"]))
    assert result.reviewed_files == 1
    assert any(
        e["stage"] == "stage_left_out" and e["what"] == "Security pass" for e in result.audit
    )


async def test_verification_grades_large_sets_in_parallel_batches(monkeypatch):
    import mira.core.engine as module

    batches: list[int] = []

    async def critique(llm, comments, **_kw):
        batches.append(len(comments))
        await asyncio.sleep(0.01)
        return comments

    monkeypatch.setattr(module, "self_critique", critique)
    titles = [
        "Cache never invalidated", "Token leaks into logs", "Lock held across await",
        "Queue drained twice", "Parser drops trailing field", "Socket left open",
        "Retry loops forever", "Header casing ignored", "Index off by one",
        "Timezone assumed UTC", "Division by zero possible", "Permission check skipped",
        "Migration not reversible", "Stale closure captured", "Unbounded recursion",
    ]  # fmt: skip

    async def answer(messages, tools, **_kw):
        comments = [
            {
                "path": "src/a.py",
                "line": i + 1,
                "severity": "warning",
                "category": "bug",
                "title": title,
                "body": f"{title}.",
                "confidence": 0.9,
                "existing_code": f"value_{i} = {i}",
            }
            for i, title in enumerate(titles)
        ]
        return json.dumps({"comments": comments, "summary": "ok"})

    config = _engine_config(self_critique=True, critique_batch_size=6)
    config.filter.max_comments = 50
    await ReviewEngine(config=config, llm=_model(answer)).review_diff(_diff(["src/a.py"], 30))
    assert len(batches) >= 2 and all(n <= 6 for n in batches)


def test_defaults_are_the_staged_single_pass_pipeline():
    review = MiraConfig().review
    assert review.pipeline == "staged" and review.passes == 1
    assert review.time_budget_seconds == 300
    assert review.max_lookups > 0


def _engine_with_lookups(confidence: float, verdict: str):
    """A one-part staged review that looked something up, and a critic giving ``verdict``."""
    from mira.models import PRInfo
    from mira.platforms.fetch import RepoSnapshot

    critic_prompts: list[str] = []

    async def answer(messages, tools, **_kw):
        name = tools[0]["function"]["name"]
        if name == "submit_critique":
            critic_prompts.append(messages[0]["content"])
            return json.dumps({"verdicts": [{"index": 0, "evidence": verdict, "reason": "r"}]})
        raise AssertionError(f"unexpected structured call {name}")

    body = json.loads(review_json("Caller passes None"))
    body["comments"][0]["confidence"] = confidence
    body["comments"][0]["existing_code"] = "value_0 = 0"
    turns = [
        lookups(("find_usages", {"symbol": "load"})),
        {
            "content": "",
            "tool_calls": [
                {"id": "s", "function": {"name": "submit_review", "arguments": json.dumps(body)}}
            ],
        },
    ]

    model = _model(answer)
    model.complete_agentic = AsyncMock(side_effect=turns)
    config = _engine_config(self_critique=True, code_context=True)
    source = "".join(f"value_{i} = {i}\n" for i in range(3))
    provider = MagicMock()
    provider.get_repo_snapshot = AsyncMock(
        return_value=RepoSnapshot(files={"src/a.py": source}, paths={"src/a.py"})
    )
    provider.get_file_content = AsyncMock(return_value="")
    provider.get_repo_tree = AsyncMock(return_value=["src/a.py"])
    provider.get_file_history = AsyncMock(return_value={})
    scope = PRInfo("t", "", "main", "feature", "https://github.com/o/r/pull/1", 1, "o", "r")
    scope.head_sha = "abc123"
    return ReviewEngine(config=config, llm=model, provider=provider), scope, critic_prompts


@pytest.mark.parametrize(("verdict", "posted"), [("proven", True), ("plausible", False)])
async def test_an_unsure_finding_after_lookups_is_posted_only_if_proven(
    monkeypatch, verdict, posted
):
    executor = FakeExecutor()
    monkeypatch.setattr("mira.llm.agentic_tools.AgenticToolExecutor", lambda **kw: executor)
    engine, scope, critic_prompts = _engine_with_lookups(0.4, verdict)
    result = await engine.review_diff(_diff(["src/a.py"]), repo_scope=scope)
    titles = [c.title for c in result.comments]
    assert (titles == ["Caller passes None"]) is posted
    assert ("find_usages", {"symbol": "load"}) in executor.calls
    assert critic_prompts and "## Lookups the reviewer asked for" in critic_prompts[0]
    assert "result of find_usages" in critic_prompts[0]
    assert "The reviewer was unsure of this one" in critic_prompts[0]
    if posted:
        assert result.comments[0].confidence == pytest.approx(0.7)
    else:
        # Graded only plausible: the critic drops it, since only proof could carry it.
        assert any(
            e.get("stage") == "self_critique" and e.get("title") == "Caller passes None"
            for e in result.audit
        )


async def test_a_part_is_verified_as_soon_as_it_lands(monkeypatch):
    """The fast part's findings are graded while the slow part is still thinking."""
    import mira.core.engine as module
    from mira.models import ReviewChunk

    monkeypatch.setattr(
        module, "chunk_files", lambda files, **kw: [ReviewChunk([f]) for f in files]
    )
    slow_done = asyncio.Event()
    graded_before_slow: list[bool] = []

    async def critique(llm, comments, **_kw):
        graded_before_slow.append(not slow_done.is_set())
        return comments

    monkeypatch.setattr(module, "self_critique", critique)

    async def answer(messages, tools, **_kw):
        content = messages[-1]["content"]
        path = "src/slow.py" if "### `src/slow.py`" in content else "src/fast.py"
        if path == "src/slow.py":
            await asyncio.sleep(0.3)
            slow_done.set()
        body = json.loads(review_json(f"Problem in {path}"))
        body["comments"][0]["path"] = path
        body["comments"][0]["existing_code"] = "value_0 = 0"
        return json.dumps(body)

    config = _engine_config(self_critique=True)
    result = await ReviewEngine(config=config, llm=_model(answer)).review_diff(
        _diff(["src/fast.py", "src/slow.py"])
    )
    assert sorted(c.path for c in result.comments) == ["src/fast.py", "src/slow.py"]
    # One grading per part, the fast one before the slow part finished; none after.
    assert graded_before_slow == [True, False]


async def test_lookups_cut_by_the_deadline_are_stopped_before_it_returns():
    stopped = asyncio.Event()

    class Slow:
        async def execute(self, name: str, args: dict) -> str:
            try:
                await asyncio.sleep(10)
            finally:
                stopped.set()
            return "never"

    await run_lookups(Slow(), [("read_file", {"path": "a"})], seconds=0.05)
    assert stopped.is_set()


async def test_file_absence_is_checked_across_parts(monkeypatch):
    import mira.core.engine as module
    from mira.models import ReviewChunk

    monkeypatch.setattr(
        module, "chunk_files", lambda files, **kw: [ReviewChunk([f]) for f in files]
    )
    seen = []

    async def answer(messages, tools, **kw):
        seen.append(str(messages))
        return json.dumps(
            {
                "comments": [
                    {
                        "path": "src/build.py",
                        "line": 1,
                        "title": "Bench entry point file does not exist",
                        "body": "It bundles `src/runner.py`, but that file does not exist in the repository.",
                        "confidence": 0.99,
                        "severity": "blocker",
                        "category": "bug",
                    },
                    {
                        "path": "src/build.py",
                        "line": 2,
                        "title": "Wrong export",
                        "body": "`src/runner.py` is missing a required export.",
                        "confidence": 0.99,
                        "severity": "warning",
                        "category": "bug",
                    },
                ]
            }
        )

    monkeypatch.setattr(module, "regenerate_summary", AsyncMock(side_effect=TimeoutError()))
    config = _engine_config(system_pass=False, include_summary=True)
    result = await ReviewEngine(config=config, llm=_model(answer)).review_diff(
        _diff(["src/build.py", "src/runner.py"])
    )
    assert result.summary == "Review reported 1 finding(s)."
    assert [c.title for c in result.comments] == ["Wrong export"]
    assert any(a["stage"] == "contradicted" for a in result.audit)
    assert all("src/runner.py" in m and "src/build.py" in m for m in seen)


async def test_exact_paths_do_not_include_old_or_deleted_names():
    from mira.core.file_evidence import changed_at_head, contradicted_path
    from mira.models import FileChangeType, FileDiff, ReviewComment, Severity

    present = changed_at_head(
        [
            FileDiff("new/file.py", FileChangeType.RENAMED, old_path="old/file.py"),
            FileDiff("removed.py", FileChangeType.DELETED),
        ]
    )
    assert present == {"new/file.py"}
    for path in ("old/file.py", "removed.py", "new/File.py", "new/file.py"):
        c = ReviewComment(
            "x.py", 1, None, Severity.WARNING, "bug", "Broken import", f"`{path}` não existe.", 0.9
        )
        assert bool(contradicted_path(c, present)) == (path in present)


@pytest.mark.parametrize(
    "grade,expected,partial",
    [
        ("proven", True, False),
        ("plausible", False, False),
        ("unsupported", False, False),
        ("missing", False, True),
        ("duplicate", False, True),
        ("failure", False, True),
    ],
)
async def test_focused_blockers_require_an_unambiguous_grade(grade, expected, partial):
    prompts = []

    async def answer(messages, tools, **kw):
        if tools[0]["function"]["name"] == "submit_critique":
            prompts.append(str(messages))
            if grade == "failure":
                raise RuntimeError("provider unavailable")
            v = {
                "index": 0,
                "evidence": "proven" if grade == "duplicate" else grade,
                "reason": "guard at line 1",
            }
            return json.dumps(
                {"verdicts": [] if grade == "missing" else [v, v] if grade == "duplicate" else [v]}
            )
        body = json.loads(review_json("Broken initialization"))
        body["comments"][0].update(severity="blocker", confidence=0.99, existing_code="value_0 = 0")
        return json.dumps(body)

    cfg = _engine_config(self_critique=True, focused_review=True, system_pass=False)
    result = await ReviewEngine(config=cfg, llm=_model(answer)).review_diff(_diff(["src/a.py"]))
    assert len(prompts) == 1 and "short-circuit" in prompts[0]
    assert bool(result.comments) is expected
    assert bool(result.skipped_paths) is partial
    assert result.reviewed_files == int(not partial)
    assert any(e["stage"] == "unverified" for e in result.audit) is partial
    if partial:
        assert "Verification incomplete" in result.summary


@pytest.fixture
def expired_critic(monkeypatch):
    import mira.core.engine as engine

    original = ReviewBudget.left

    def expired(self, fraction, now=None):
        return 0 if fraction == engine.CRITIQUE_FRACTION else original(self, fraction, now)

    monkeypatch.setattr(ReviewBudget, "left", expired)
    critic = AsyncMock()
    monkeypatch.setattr(engine, "self_critique", critic)
    return critic


async def test_expired_critic_withholds_warning_without_approving(expired_critic):
    from mira.core.verdict import decide_verdict
    from mira.models import PRInfo

    async def answer(messages, tools, **kw):
        body = json.loads(review_json("Unchecked warning"))
        body["comments"][0].update(severity="warning", existing_code="value_0 = 0")
        return json.dumps(body)

    cfg = _engine_config(self_critique=True, focused_review=True, system_pass=False)
    cfg.review.verdict.mode = "approve"
    cfg.review.verdict.require_all_files_reviewed = False
    pr = PRInfo(
        "t", "", "main", "feature", "https://github.com/o/r/pull/1", 1, "o", "r", author="alice"
    )
    result = await ReviewEngine(config=cfg, llm=_model(answer)).review_diff(
        _diff(["src/a.py", "src/b.py"])
    )

    expired_critic.assert_not_awaited()
    assert not result.all_findings
    assert result.skipped_paths == ["src/a.py"] and result.reviewed_paths == ["src/b.py"]
    assert "Verification incomplete" in result.summary
    assert decide_verdict(result, cfg, pr, "mira") is None
    [entry] = [e for e in result.audit if e["stage"] == "unverified"]
    assert entry["severity"] == "WARNING" and entry["path"] == "src/a.py"
    assert entry["reason"] == "Critique budget exhausted before grading"


async def test_expired_critic_withholds_blocker_and_preserves_selected_scope(
    monkeypatch, expired_critic
):
    import mira.core.engine as engine
    from mira.models import ReviewComment, Severity

    side = ReviewComment(
        "external.py",
        1,
        None,
        Severity.BLOCKER,
        "bug",
        "Outside scope",
        "Side draft",
        0.99,
        source_pass="security",
    )
    scanner = ReviewComment(
        "src/a.py", 2, None, Severity.WARNING, "bug", "Scan", "Scanner", 0.99, source_pass="osv"
    )
    monkeypatch.setattr(engine, "security_review_pass", AsyncMock(return_value=[side, scanner]))

    async def answer(messages, tools, **kw):
        body = json.loads(review_json("In scope"))
        body["comments"][0].update(severity="blocker", confidence=0.99, existing_code="value_0 = 0")
        return json.dumps(body)

    cfg = _engine_config(
        self_critique=True, focused_review=True, security_pass=True, system_pass=False
    )
    result = await ReviewEngine(config=cfg, llm=_model(answer)).review_diff(
        _diff(["src/a.py", "src/b.py"])
    )
    expired_critic.assert_not_awaited()
    assert side.require_proven
    assert result.comments == [scanner]
    assert result.skipped_paths == ["src/a.py"] and result.reviewed_paths == ["src/b.py"]
    assert result.reviewed_files == 1
    assert {e["path"] for e in result.audit if e["stage"] == "unverified"} == {
        "external.py",
        "src/a.py",
    }


async def test_failed_critic_batch_leaves_sibling_batch_verified(monkeypatch):
    import mira.core.engine as engine

    async def grade(llm, comments, **kw):
        [c] = comments
        if c.title == "Failure":
            raise RuntimeError("one batch failed")
        c.critique_grade = "proven"
        c.require_proven = False
        return comments

    monkeypatch.setattr(engine, "self_critique", grade)

    async def answer(messages, tools, **kw):
        body = json.loads(review_json("Failure", "Success"))
        for c in body["comments"]:
            c.update(severity="blocker", confidence=0.99, existing_code="value_0 = 0")
        body["comments"][1]["path"] = "src/b.py"
        return json.dumps(body)

    cfg = _engine_config(self_critique=True, focused_review=True, system_pass=False)
    result = await ReviewEngine(config=cfg, llm=_model(answer)).review_diff(
        _diff(["src/a.py", "src/b.py"])
    )
    assert [c.title for c in result.comments] == ["Success"]
    assert result.skipped_paths == ["src/a.py"]
    assert any(
        e["stage"] == "stage_left_out" and e["what"] == "Self-critique batch" for e in result.audit
    )
    assert not any(e["stage"] == "chunk_failed" for e in result.audit)


@pytest.mark.parametrize("group", [True, False])
async def test_focused_distinct_claims_survive_and_exact_copies_collapse(group):
    async def answer(messages, tools, **kw):
        if tools[0]["function"]["name"] == "submit_critique":
            return json.dumps(
                {"verdicts": [{"index": "0", "evidence": "proven", "reason": "line one"}]}
            )
        body = json.loads(review_json("Claim A", "Claim B", "Claim B", "Claim B"))
        for c in body["comments"]:
            c.update(severity="blocker", confidence=0.99, existing_code="value_0 = 0")
        body["comments"][-1]["path"] = "src/b.py"
        return json.dumps(body)

    cfg = _engine_config(
        self_critique=True, focused_review=True, system_pass=False, group_findings=group
    )
    result = await ReviewEngine(config=cfg, llm=_model(answer)).review_diff(
        _diff(["src/a.py", "src/b.py"])
    )
    assert len(result.comments) == (2 if group else 3)
    locations = [
        (member.title, member.path) for c in result.comments for member in (c, *c.occurrences)
    ]
    assert sorted(locations) == [
        ("Claim A", "src/a.py"),
        ("Claim B", "src/a.py"),
        ("Claim B", "src/b.py"),
    ]
    assert not result.skipped_paths
    assert sum(e["stage"] == "noise_filter" for e in result.audit) == 1


async def test_focused_grade_before_duplicate_filter():
    calls = []

    async def answer(messages, tools, **kw):
        if tools[0]["function"]["name"] == "submit_critique":
            calls.append(str(messages))
            grade = "proven" if "Real bug" in str(messages) else "unsupported"
            return json.dumps(
                {"verdicts": [{"index": 0, "evidence": grade, "reason": "expression on line 1"}]}
            )
        body = json.loads(review_json("False alarm", "Real bug"))
        for c in body["comments"]:
            c.update(severity="blocker", confidence=0.99, existing_code="value_0 = 0")
        return json.dumps(body)

    cfg = _engine_config(self_critique=True, focused_review=True, system_pass=False)
    result = await ReviewEngine(config=cfg, llm=_model(answer)).review_diff(_diff(["src/a.py"]))
    assert len(calls) == 2
    assert [c.title for c in result.comments] == ["Real bug"]


def test_questions_track_new_line_numbers_without_copying_source():
    from mira.core.diff_parser import parse_diff
    from mira.core.review_questions import review_questions

    [file] = parse_diff(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1,2 +40,3 @@\n-release()\n context\n+await gather(secret_input)\n+retry()\n"
    ).files
    questions = review_questions([file])
    assert "a.py:41" in questions and "a.py:42" in questions
    assert "secret_input" not in questions and "acquired resource" not in questions
    assert review_questions([_diff_file("b.py", 1, ["mycache = 1"])]) == ""


@pytest.mark.parametrize(
    "code",
    [
        "# type: ignore",
        "def gather(items):",
        "// retry on timeout",
        "value = type(x)",
        "x: type",
        "gather_metrics()",
    ],
)
def test_no_contract_or_task_question_for_incidental_tokens(code):
    from mira.core.review_questions import review_questions

    assert review_questions([_diff_file("a.py", 1, [code])]) == ""


@pytest.mark.parametrize(
    ("path", "line"),
    [
        ("a.py", "async def spawn(items):"),
        ("a.py", "def gather (items):"),
        ("a.go", "func spawn(data int) {"),
        ("a.go", "func (s Server) gather() {"),
        ("a.go", "type Foo int"),
        ("a.go", "type Handler func(int) error"),
        ("a.ts", "export async function spawn(items) {"),
        ("a.js", "function gather(items) {"),
        ("a.js", "function*spawn(items) {"),
        ("a.rs", "pub async fn spawn(items: &str) {"),
        ("a.py", "value = 1  # retry on timeout"),
        ("a.go", "n := 2 // spawn()"),
        ("a.ts", "let x = 1 /* gather() */"),
        ("a.sql", "SELECT 1 -- retry on timeout"),
        ("a.php", "$x = 1; # retry on timeout"),
        ("a.php", "$x = 1; // retry on timeout"),
        ("a.pl", "my $x = 1; # retry on timeout"),
        ("a.pm", "my $n = $#items; # spawn()"),
        ("a.sh", "x=1 # retry on timeout"),
        ("a.tf", "count = 1 # retry on timeout"),
        ("a.js", 'const text = "spawn()";'),
    ],
)
def test_question_anchors_ignore_declarations_and_trailing_comments(path, line):
    from mira.core.review_questions import review_questions

    assert not review_questions([_diff_file(path, 1, [line])])


@pytest.mark.parametrize(
    ("path", "line"),
    [
        ("a.py", "async def spawn(): return await gather(tasks)"),
        ("a.py", "n = count // 2 + spawn() # retry"),
        ("a.ts", 'const url = "https://example.com"; spawn(); // retry'),
        ("a.go", "func gather() { spawn() }"),
        ("a.php", '$url = "https://site/#retry"; spawn(); # retry'),
        ("a.php", "$x = 1; /* retry */ spawn();"),
        ("a.pl", "my $n = $#items; spawn($x); # retry"),
        ("a.pm", 'my $tag = "#retry"; spawn($items[$#items]); # retry'),
        ("a.rs", "/* retry */ spawn(work);"),
        ("a.py", "x = '# retry'; await asyncio.gather(*tasks)"),
    ],
)
def test_question_anchors_keep_real_calls_on_mixed_lines(path, line):
    from mira.core.review_questions import review_questions

    questions = review_questions([_diff_file(path, 17, [line])])
    assert f"{path}:17" in questions and "awaits every sibling" in questions
    assert "timed-out attempt" not in questions


def test_questions_bounded_and_prioritize_lifecycle_across_files():
    from mira.core.review_questions import review_questions

    files = [
        _diff_file("a.py", 1, ["close()", "cache()", "schema()", "rollback()", "retry()"]),
        _diff_file("b.py", 3, ["task.cancel()", "task.cancel()"]),
    ]
    questions = review_questions(files)
    assert questions.count("\n- ") == 4
    assert questions.count("b.py:") == 1 and "b.py:3" in questions
    assert "a.py:1" in questions and "a.py:2" in questions and "a.py:3" in questions
    assert "a.py:4" not in questions and "a.py:5" not in questions
    files[0].path = "a\nb.py"
    assert review_questions(files[:1]) == ""


@pytest.mark.parametrize("enabled", [True, False])
async def test_directed_questions_are_part_of_the_first_read_only_when_enabled(enabled):
    prompts = []

    async def answer(messages, tools, **kw):
        prompts.append(str(messages))
        return review_json()

    cfg = _engine_config(self_critique=True, focused_review=enabled, system_pass=False)
    diff = _diff(["src/a.py"]).replace("value_0 = 0", "task.cancel()")
    await ReviewEngine(config=cfg, llm=_model(answer)).review_diff(diff)
    assert len(prompts) == 1
    assert ("awaits every sibling" in prompts[0]) is enabled


@pytest.mark.parametrize("has_patch", [True, False])
async def test_omitted_patches_are_counted_even_when_no_hunks_survive(has_patch):
    from mira.models import FileChangeType, FileDiff, PartialDiff

    cfg = _engine_config(system_pass=False)
    cfg.filter.exclude_patterns = ["*.log"]
    files = tuple(FileDiff(p, FileChangeType.ADDED) for p in ["src/missing.py", "hidden.log"])
    diff = PartialDiff(_diff(["src/a.py"]) if has_patch else "", files)

    async def answer(messages, tools, **kw):
        return review_json()

    result = await ReviewEngine(config=cfg, llm=_model(answer)).review_diff(diff)
    assert result.skipped_paths == ["src/missing.py"]
    assert len(result.total_paths) == 1 + int(has_patch)
    assert result.reviewed_files == int(has_patch)
    assert "omitted patches" in result.summary
    assert bool(result.skipped_reason) is not has_patch
    assert {"stage": "missing_patch", "path": "src/missing.py"} in result.audit


def test_focused_checks_skip_runtime_type_calls_and_preserve_cleanup():
    from mira.core.review_questions import review_questions

    assert review_questions([_diff_file("app.py", 1, ["result = type(x)"])]) == ""
    for path, declaration in [
        ("app.ts", "type Item = string"),
        ("app.ts", "type Box<T> = {value:T}"),
        ("app.go", "type Item struct {"),
        ("app.go", "type Box[T any] struct {"),
        ("app.go", "type Handler = func(int) error"),
    ]:
        assert "producer" in review_questions([_diff_file(path, 1, [declaration])])
    assert not review_questions([_diff_file("app.py", 1, ["# gather data and spawn another job"])])
    questions = review_questions(
        [_diff_file("app.py", 1, ["cache()", "schema()", "rollback()", "retry()", "release()"])]
    )
    assert "acquired resource" in questions


async def test_omitted_patches_preserve_an_incomplete_verification_notice_without_comments():
    from mira.models import FileChangeType, FileDiff, PartialDiff

    async def answer(messages, tools, **kw):
        if tools[0]["function"]["name"] == "submit_critique":
            return '{"verdicts":[]}'
        return review_json("Suspect value").replace("x = 1", "value_0 = 0")

    cfg = _engine_config(system_pass=False, focused_review=True, self_critique=True)
    diff = PartialDiff(_diff(["src/a.py"]), (FileDiff("src/b.py", FileChangeType.ADDED),))
    result = await ReviewEngine(config=cfg, llm=_model(answer)).review_diff(diff)
    assert not result.comments
    assert "omitted patches" in result.summary and "Verification incomplete" in result.summary
    assert "No issues found" not in result.summary
    # The first file was read but its draft was never graded. Only the second
    # file was omitted by the provider.
    assert any(e.get("path") == "src/a.py" and e["stage"] == "unverified" for e in result.audit)
    assert {"stage": "missing_patch", "path": "src/b.py"} in result.audit
    assert result.skipped_paths == ["src/a.py", "src/b.py"]
