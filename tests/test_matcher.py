"""Integration tests for matcher.pick with lifecycle wiring."""
from __future__ import annotations

from unittest.mock import patch

import numpy as np

from skill_advisor import catalog as catalog_mod
from skill_advisor import index as index_mod
from skill_advisor import lifecycle, matcher
from skill_advisor.catalog import CatalogEntry


def _toy_catalog() -> list[CatalogEntry]:
    return [
        CatalogEntry(kind="subagent", name="Plan", namespace="builtin", description="design impl plan"),
        CatalogEntry(kind="subagent", name="feature-dev:code-reviewer", namespace="builtin", description="review code"),
        CatalogEntry(kind="skill", name="brainstorming", namespace="user", description="brainstorm"),
        CatalogEntry(kind="skill", name="fix-review", namespace="user", description="fix review findings"),
        CatalogEntry(kind="skill", name="commit", namespace="user", description="commit changes"),
        CatalogEntry(kind="skill", name="auth-implementation-patterns", namespace="user", description="auth patterns"),
    ]


def _prime_index(isolated_paths):
    entries = _toy_catalog()
    rng = np.random.default_rng(42)
    embeddings = rng.standard_normal((len(entries), 8)).astype(np.float32)
    embeddings /= np.linalg.norm(embeddings, axis=1, keepdims=True)

    catalog_mod.save(entries)
    index_mod.save(entries, embeddings, "hash")

    # Stub embedder so top_k doesn't try to load fastembed.
    class _Stub:
        def embed(self, texts):
            for _ in texts:
                yield rng.standard_normal(8).astype(np.float32)

    return _Stub()


def test_pick_starts_lifecycle_on_trigger_prompt(isolated_paths):
    stub = _prime_index(isolated_paths)
    with patch.object(index_mod, "_embed_model", return_value=stub):
        result = matcher.pick("build a rate limiter for the api", session_id="s1")

    assert result is not None
    assert result.state is not None
    assert result.state.phase == lifecycle.PLANNING
    assert any(p.entry.name == "Plan" for p in result.picks)


def test_pick_filters_negative_trigger_from_lifecycle_phase_picks(isolated_paths):
    """Lifecycle phase picks bypass pick_stateless; pick() must still apply the filter."""
    from dataclasses import replace

    stub = _prime_index(isolated_paths)
    entries = [
        replace(e, negative_triggers=(r"rate limiter",)) if e.name == "Plan" else e
        for e in _toy_catalog()
    ]
    catalog_mod.save(entries)
    index_mod.save(entries, index_mod.load().embeddings, "hash")

    with patch.object(index_mod, "_embed_model", return_value=stub):
        result = matcher.pick("build a rate limiter for the api", session_id="s1")

    assert lifecycle.load("s1").phase == lifecycle.PLANNING
    assert result is None or all(p.entry.name != "Plan" for p in result.picks)


def test_pick_no_lifecycle_marker_disables_trigger(isolated_paths):
    stub = _prime_index(isolated_paths)
    with patch.object(index_mod, "_embed_model", return_value=stub):
        result = matcher.pick(
            "[no-lifecycle] build a rate limiter for the api", session_id="s1"
        )
    # Lifecycle not started.
    assert result is None or result.state is None
    assert lifecycle.load("s1") is None


def test_pick_advances_on_continue_signal(isolated_paths):
    stub = _prime_index(isolated_paths)
    lifecycle.start("s1", "build a rate limiter for the api")  # planning

    with patch.object(index_mod, "_embed_model", return_value=stub):
        result = matcher.pick("go", session_id="s1")

    assert result is not None
    assert result.state.phase == lifecycle.IMPLEMENTATION


def test_pick_review_with_issues_advances_to_correction(isolated_paths):
    stub = _prime_index(isolated_paths)
    state = lifecycle.start("s1", "build a rate limiter")
    lifecycle.advance(state)  # implementation
    lifecycle.advance(state)  # review

    with patch.object(index_mod, "_embed_model", return_value=stub):
        result = matcher.pick("continue — fix these issues", session_id="s1")

    assert result is not None
    assert result.state.phase == lifecycle.CORRECTION
    assert any(p.entry.name == "fix-review" for p in result.picks)


def test_pick_complete_signal_moves_to_complete(isolated_paths):
    stub = _prime_index(isolated_paths)
    state = lifecycle.start("s1", "build a rate limiter")
    lifecycle.advance(state)  # implementation
    lifecycle.advance(state)  # review

    with patch.object(index_mod, "_embed_model", return_value=stub):
        result = matcher.pick("looks good", session_id="s1")

    assert result is not None
    assert result.state.phase == lifecycle.COMPLETE
    assert any(p.entry.name == "commit" for p in result.picks)


def test_pick_cancel_signal_cancels_lifecycle(isolated_paths):
    stub = _prime_index(isolated_paths)
    lifecycle.start("s1", "build a rate limiter")

    with patch.object(index_mod, "_embed_model", return_value=stub):
        result = matcher.pick("cancel this task", session_id="s1")

    state = lifecycle.load("s1")
    assert state.phase == lifecycle.CANCELLED
    # Follow-up still routes through normal matcher if picks exist.
    assert result is None or result.state is None


def test_pick_off_topic_prompt_cancels_lifecycle(isolated_paths):
    stub = _prime_index(isolated_paths)
    lifecycle.start("s1", "build a rate limiter")

    with patch.object(index_mod, "_embed_model", return_value=stub):
        matcher.pick("write unit tests for the password reset flow", session_id="s1")

    state = lifecycle.load("s1")
    assert state.phase == lifecycle.CANCELLED


def test_pick_without_session_id_never_starts_lifecycle(isolated_paths):
    stub = _prime_index(isolated_paths)
    with patch.object(index_mod, "_embed_model", return_value=stub):
        result = matcher.pick("build a rate limiter for the api")
    # No session → no state, falls through to default matcher.
    assert result is None or result.state is None


# ---------------------------------------------------------------------------
# matcher.pick_stateless — shared helper used by `pick()` and `skill-advisor match`
# ---------------------------------------------------------------------------


def _stateless_catalog() -> list[CatalogEntry]:
    # Distinct entries with controllable embedding positions so threshold logic is testable.
    return [
        CatalogEntry(kind="skill", name="alpha", namespace="user", description="first entry"),
        CatalogEntry(kind="skill", name="beta", namespace="user", description="second entry"),
        CatalogEntry(kind="skill", name="gamma", namespace="user", description="third entry"),
    ]


def _prime_stateless_index(scores: list[float]):
    """Save a catalog + embeddings that will produce the given cosine scores for the query vector [1,0,0]."""
    import numpy as np

    entries = _stateless_catalog()
    assert len(scores) == len(entries)

    # Query vector will be [1, 0, 0]; to get target cosine S, entry vector = [S, sqrt(1-S^2), 0].
    embeddings = np.zeros((len(entries), 3), dtype=np.float32)
    for i, s in enumerate(scores):
        s_clamped = max(-1.0, min(1.0, s))
        embeddings[i, 0] = s_clamped
        embeddings[i, 1] = float(np.sqrt(max(0.0, 1.0 - s_clamped * s_clamped)))

    catalog_mod.save(entries)
    index_mod.save(entries, embeddings, "hash")

    class _FixedEmbed:
        def embed(self, texts):
            q = np.zeros(3, dtype=np.float32)
            q[0] = 1.0
            for _ in texts:
                yield q

    return _FixedEmbed()


def test_pick_stateless_returns_top_k_in_score_order(isolated_paths):
    from skill_advisor.config import Config

    stub = _prime_stateless_index([0.9, 0.7, 0.5])
    with patch.object(index_mod, "_embed_model", return_value=stub):
        picks = matcher.pick_stateless("q", Config(), top_k=3, candidates=3, threshold=0.0).picks

    assert [p.entry.name for p in picks] == ["alpha", "beta", "gamma"]
    # Reason contains the score for embedding picks.
    assert "0.90" in picks[0].reason


def test_pick_stateless_excludes_negative_trigger_before_candidate_selection(isolated_paths):
    from dataclasses import replace
    from skill_advisor.config import Config

    entries = _stateless_catalog()
    entries[0] = replace(entries[0], negative_triggers=(r"train ticket|cancel my train",))
    embeddings = np.asarray([[0.9, 0.1, 0.0], [0.8, 0.2, 0.0], [0.7, 0.3, 0.0]], dtype=np.float32)
    catalog_mod.save(entries)
    index_mod.save(entries, embeddings, "hash")

    class _FixedEmbed:
        def embed(self, texts):
            for _ in texts:
                yield np.asarray([1.0, 0.0, 0.0], dtype=np.float32)

    with patch.object(index_mod, "_embed_model", return_value=_FixedEmbed()):
        result = matcher.pick_stateless("Please cancel my train ticket", Config(), candidates=3, top_k=3)

    assert [p.entry.name for p in result.picks] == ["beta", "gamma"]


def test_pick_stateless_threshold_filters(isolated_paths):
    from skill_advisor.config import Config

    stub = _prime_stateless_index([0.9, 0.5, 0.2])
    with patch.object(index_mod, "_embed_model", return_value=stub):
        picks = matcher.pick_stateless("q", Config(), top_k=3, candidates=3, threshold=0.6).picks

    assert [p.entry.name for p in picks] == ["alpha"]


def test_pick_stateless_top_k_cannot_exceed_candidates(isolated_paths):
    from skill_advisor.config import Config

    stub = _prime_stateless_index([0.9, 0.7, 0.5])
    with patch.object(index_mod, "_embed_model", return_value=stub):
        picks = matcher.pick_stateless("q", Config(), top_k=100, candidates=2, threshold=0.0).picks

    assert len(picks) == 2


def test_pick_stateless_force_judge_true_calls_judge(isolated_paths):
    from skill_advisor.config import Config
    from skill_advisor.judge import JudgeResult
    from skill_advisor.judge import Pick as JudgePick

    stub = _prime_stateless_index([0.9, 0.7, 0.5])
    with patch.object(index_mod, "_embed_model", return_value=stub), \
         patch("skill_advisor.matcher.judge.rank") as mock_rank:
        mock_rank.return_value = JudgeResult(
            picks=[JudgePick(name="beta", reason="because reasons")]
        )
        result = matcher.pick_stateless(
            "q", Config(), force_judge=True, top_k=3, candidates=3, threshold=0.0,
        )

    mock_rank.assert_called_once()
    picks = result.picks
    assert [p.entry.name for p in picks] == ["beta"]
    assert picks[0].reason == "because reasons"


def test_pick_stateless_force_judge_false_overrides_config(isolated_paths):
    from skill_advisor.config import Config, MatcherConfig

    stub = _prime_stateless_index([0.9, 0.7, 0.5])
    cfg_with_judge = Config(matcher=MatcherConfig(use_judge=True))
    with patch.object(index_mod, "_embed_model", return_value=stub), \
         patch("skill_advisor.matcher.judge.rank") as mock_rank:
        picks = matcher.pick_stateless(
            "q", cfg_with_judge, force_judge=False, top_k=3, candidates=3, threshold=0.0,
        ).picks

    mock_rank.assert_not_called()
    assert [p.entry.name for p in picks] == ["alpha", "beta", "gamma"]


def test_pick_stateless_falls_back_to_embedding_on_hook_contamination(isolated_paths):
    """End-to-end: a nested `claude -p` hijacked by an inherited hook must
    still surface embedding picks, not go silent. Exercises the real
    judge.rank() -> matcher.pick_stateless() path (subprocess.run mocked at
    the judge module boundary), not a mocked judge.rank."""
    import json

    from skill_advisor.config import Config
    from skill_advisor import judge

    stub = _prime_stateless_index([0.9, 0.7, 0.5])
    stdout = json.dumps(
        {"num_turns": 5, "result": "Sure — here's a code review of your last change: ..."}
    )
    completed = type("R", (), {"returncode": 0, "stdout": stdout, "stderr": ""})()
    with (
        patch.object(index_mod, "_embed_model", return_value=stub),
        patch("skill_advisor.judge.shutil.which", return_value="/usr/bin/claude"),
        patch("skill_advisor.judge.subprocess.run", return_value=completed),
    ):
        result = matcher.pick_stateless(
            "q", Config(), force_judge=True, top_k=3, candidates=3, threshold=0.0
        )

    assert result.judge_ran is False
    assert result.judge_failure == judge.FAILURE_HOOK_CONTAMINATED
    assert [p.entry.name for p in result.picks] == ["alpha", "beta", "gamma"]
    assert all(p.reason.startswith("embedding fallback") for p in result.picks)


def test_pick_stateless_falls_back_to_embedding_on_genuine_unparseable_reply(
    isolated_paths,
):
    """Counterpart: a clean single-turn session with a malformed reply must
    still fall back the same way, under the pre-existing failure mode."""
    import json

    from skill_advisor.config import Config
    from skill_advisor import judge

    stub = _prime_stateless_index([0.9, 0.7, 0.5])
    stdout = json.dumps({"num_turns": 1, "result": "not json at all"})
    completed = type("R", (), {"returncode": 0, "stdout": stdout, "stderr": ""})()
    with (
        patch.object(index_mod, "_embed_model", return_value=stub),
        patch("skill_advisor.judge.shutil.which", return_value="/usr/bin/claude"),
        patch("skill_advisor.judge.subprocess.run", return_value=completed),
    ):
        result = matcher.pick_stateless(
            "q", Config(), force_judge=True, top_k=3, candidates=3, threshold=0.0
        )

    assert result.judge_ran is False
    assert result.judge_failure == judge.FAILURE_UNPARSEABLE
    assert [p.entry.name for p in result.picks] == ["alpha", "beta", "gamma"]


def test_pick_stateless_no_index_returns_empty(isolated_paths):
    from skill_advisor.config import Config

    # No catalog.json / embeddings.npz written.
    result = matcher.pick_stateless("q", Config(), top_k=3, candidates=3, threshold=0.0)
    assert result.picks == []


def test_pick_stateless_populates_trace_query_embedding(isolated_paths):
    """Task 11 (deferred): the query vector pick_stateless already builds to
    rank candidates must be exposed to the caller via `trace`, not just
    discarded — so hook.py can fold it into the centroid sketch instead of
    embedding the same prompt a second time. `PickResult`/`StatelessResult`
    can't carry it because many `_pick_inner` branches return None or a
    PickResult without ever calling pick_stateless."""
    from skill_advisor.config import Config

    stub = _prime_stateless_index([0.9, 0.7, 0.5])
    trace = matcher.JudgeTrace()
    with patch.object(index_mod, "_embed_model", return_value=stub):
        matcher.pick_stateless("q", Config(), top_k=3, candidates=3, threshold=0.0, trace=trace)

    assert trace.query_embedding is not None
    assert trace.query_embedding.shape == (3,)
    # The fixed stub always embeds to [1, 0, 0].
    assert trace.query_embedding[0] == 1.0


def test_pick_stateless_leaves_trace_query_embedding_none_when_there_is_no_index(
    isolated_paths,
):
    """No catalog.json/embeddings.npz on disk -> pick_stateless returns before
    ever computing an embedding. trace must stay at its None default, not
    some stale/default vector."""
    from skill_advisor.config import Config

    trace = matcher.JudgeTrace()
    matcher.pick_stateless("q", Config(), top_k=3, candidates=3, threshold=0.0, trace=trace)

    assert trace.query_embedding is None


def test_pick_stateless_parity_with_pick_on_nonlifecycle(isolated_paths):
    """Property: for a prompt that doesn't trigger lifecycle, stateless and pick()
    return the same list of (name, reason) tuples."""
    from skill_advisor.config import Config

    stub = _prime_stateless_index([0.9, 0.7, 0.5])
    cfg = Config()
    # Prompt is long enough + tech-enough to clear triage, but session_id=None so
    # the lifecycle path is never taken even though "refactor" is a trigger verb.
    prompt = "review the authentication middleware for subtle security bugs"
    with patch.object(index_mod, "_embed_model", return_value=stub):
        stateless = matcher.pick_stateless(prompt, cfg, threshold=0.0).picks
        full = matcher.pick(prompt, cfg, session_id=None)

    assert full is not None
    assert [(p.entry.name, p.reason) for p in stateless] == [(p.entry.name, p.reason) for p in full.picks]


def test_matcher_parallel_yes_routes_to_parallel_skills(monkeypatch, tmp_path):
    from skill_advisor import catalog, index, lifecycle, matcher, parallelization
    from skill_advisor.config import Config, ParallelizationConfig

    entries = [
        catalog.CatalogEntry(
            kind="skill",
            name="superpowers:dispatching-parallel-agents",
            namespace="plugin:superpowers",
            description="Dispatch parallel subagents for independent tasks.",
        ),
        catalog.CatalogEntry(
            kind="skill",
            name="superpowers:using-git-worktrees",
            namespace="plugin:superpowers",
            description="Set up isolated worktrees for parallel work.",
        ),
    ]
    fake_index = index.Index(catalog=entries, embeddings=None)  # type: ignore[arg-type]
    monkeypatch.setattr("skill_advisor.matcher._load_index", lambda: fake_index)

    cfg = Config(parallelization=ParallelizationConfig(enabled=True, min_tasks=3))
    state = lifecycle.start("sess-m1", "build feature")
    lifecycle.enter_parallelization_check(state, ["A", "B", "C"])

    def _fake_detect(tasks, _cfg, **_kw):
        return parallelization.ParallelizationResult(
            parallel=True, groups=[[0, 2], [1]], reason="disjoint files"
        )
    monkeypatch.setattr("skill_advisor.matcher.parallelization.detect", _fake_detect)

    result = matcher.pick("go", cfg, session_id="sess-m1")
    assert result is not None
    names = [p.entry.name for p in result.picks]
    assert "superpowers:dispatching-parallel-agents" in names
    assert "superpowers:using-git-worktrees" in names
    # Auto-advanced to implementation after the nudge.
    reloaded = lifecycle.load("sess-m1")
    assert reloaded is not None
    assert reloaded.phase == lifecycle.IMPLEMENTATION
    assert reloaded.pending_todos == []


def test_matcher_parallel_no_advances_and_uses_implementation_picks(monkeypatch):
    from skill_advisor import catalog, index, lifecycle, matcher, parallelization
    from skill_advisor.config import Config, ParallelizationConfig

    entries = [
        catalog.CatalogEntry(
            kind="skill", name="superpowers:executing-plans",
            namespace="plugin:superpowers",
            description="Execute plans task-by-task.",
        ),
    ]
    fake_index = index.Index(catalog=entries, embeddings=None)  # type: ignore[arg-type]
    monkeypatch.setattr("skill_advisor.matcher._load_index", lambda: fake_index)

    cfg = Config(parallelization=ParallelizationConfig(enabled=True, min_tasks=3))
    state = lifecycle.start("sess-m2", "build feature")
    lifecycle.enter_parallelization_check(state, ["A", "B", "C"])

    def _fake_detect(tasks, _cfg, **_kw):
        return parallelization.ParallelizationResult(parallel=False, groups=[], reason="sequential")
    monkeypatch.setattr("skill_advisor.matcher.parallelization.detect", _fake_detect)

    result = matcher.pick("go", cfg, session_id="sess-m2")
    assert result is not None
    names = [p.entry.name for p in result.picks]
    assert "superpowers:executing-plans" in names
    reloaded = lifecycle.load("sess-m2")
    assert reloaded is not None
    assert reloaded.phase == lifecycle.IMPLEMENTATION
    assert reloaded.pending_todos == []


def test_matcher_detector_returns_none_silently_advances(monkeypatch):
    """Judge failure (timeout, no PATH) must not fail the hook — just advance."""
    from skill_advisor import catalog, index, lifecycle, matcher
    from skill_advisor.config import Config, ParallelizationConfig

    entries = [
        catalog.CatalogEntry(
            kind="skill", name="superpowers:executing-plans",
            namespace="plugin:superpowers",
            description="Execute plans task-by-task.",
        ),
    ]
    fake_index = index.Index(catalog=entries, embeddings=None)  # type: ignore[arg-type]
    monkeypatch.setattr("skill_advisor.matcher._load_index", lambda: fake_index)

    cfg = Config(parallelization=ParallelizationConfig(enabled=True, min_tasks=3))
    state = lifecycle.start("sess-m3", "build feature")
    lifecycle.enter_parallelization_check(state, ["A", "B", "C"])

    monkeypatch.setattr("skill_advisor.matcher.parallelization.detect", lambda *a, **k: None)

    result = matcher.pick("go", cfg, session_id="sess-m3")
    assert result is not None  # We still produce picks from the implementation phase.
    reloaded = lifecycle.load("sess-m3")
    assert reloaded is not None
    assert reloaded.phase == lifecycle.IMPLEMENTATION


def test_judge_verdict_returned_explicitly_not_via_module_state():
    assert not hasattr(matcher, "_LAST_JUDGE_EFFORT")
    assert "judge_effort" in matcher.StatelessResult.__dataclass_fields__
    assert "judge_effort" in matcher.PickResult.__dataclass_fields__


def test_judge_timeout_falls_back_to_embedding_picks(isolated_paths):
    """The 432-empty-timeouts bug. Must fail against today's code."""
    from skill_advisor.config import Config
    from skill_advisor.judge import FAILURE_TIMEOUT, JudgeResult

    stub = _prime_stateless_index([0.9, 0.7, 0.5])
    with patch.object(index_mod, "_embed_model", return_value=stub), \
         patch("skill_advisor.matcher.judge.rank") as mock_rank:
        mock_rank.return_value = JudgeResult(picks=[], failure=FAILURE_TIMEOUT)
        result = matcher.pick_stateless(
            "q", Config(), force_judge=True, top_k=3, candidates=3, threshold=0.0,
        )

    assert [p.entry.name for p in result.picks] == ["alpha", "beta", "gamma"]
    assert result.judge_failure == FAILURE_TIMEOUT
    assert result.judge_ran is False
    assert "fallback" in result.picks[0].reason


def test_judge_decline_still_returns_nothing(isolated_paths):
    """The judge's 1,251 real declines are its value. Do not convert them to picks."""
    from skill_advisor.config import Config
    from skill_advisor.judge import JudgeResult

    stub = _prime_stateless_index([0.9, 0.7, 0.5])
    with patch.object(index_mod, "_embed_model", return_value=stub), \
         patch("skill_advisor.matcher.judge.rank") as mock_rank:
        mock_rank.return_value = JudgeResult(picks=[], failure=None)
        result = matcher.pick_stateless(
            "q", Config(), force_judge=True, top_k=3, candidates=3, threshold=0.0,
        )

    assert result.picks == []
    assert result.judge_ran is True
    assert result.judge_failure is None


def test_fallback_respects_min_embedding_score(isolated_paths):
    """A fallback must not surface junk the confident path would have suppressed."""
    from skill_advisor.config import Config
    from skill_advisor.judge import FAILURE_TIMEOUT, JudgeResult

    stub = _prime_stateless_index([0.9, 0.1, 0.05])
    with patch.object(index_mod, "_embed_model", return_value=stub), \
         patch("skill_advisor.matcher.judge.rank") as mock_rank:
        mock_rank.return_value = JudgeResult(picks=[], failure=FAILURE_TIMEOUT)
        result = matcher.pick_stateless(
            "q", Config(), force_judge=True, top_k=3, candidates=3, threshold=0.35,
        )

    assert [p.entry.name for p in result.picks] == ["alpha"]


def test_judge_success_marks_judge_ran(isolated_paths):
    from skill_advisor.config import Config
    from skill_advisor.judge import JudgeResult
    from skill_advisor.judge import Pick as JudgePick

    stub = _prime_stateless_index([0.9, 0.7, 0.5])
    with patch.object(index_mod, "_embed_model", return_value=stub), \
         patch("skill_advisor.matcher.judge.rank") as mock_rank:
        mock_rank.return_value = JudgeResult(picks=[JudgePick(name="beta", reason="fits")])
        result = matcher.pick_stateless(
            "q", Config(), force_judge=True, top_k=3, candidates=3, threshold=0.0,
        )

    assert result.judge_ran is True
    assert result.judge_failure is None
    assert [p.entry.name for p in result.picks] == ["beta"]


def test_matcher_never_picks_a_disabled_skill(isolated_paths):
    """58.6% of live picks named a skill Claude Code cannot invoke. Zero now."""
    import numpy as np

    from skill_advisor import catalog as catalog_mod
    from skill_advisor.catalog import CatalogEntry
    from skill_advisor.config import Config

    entries = [
        CatalogEntry(kind="skill", name="disabled-but-relevant", namespace="user",
                     description="d", path="/s/disabled-but-relevant/SKILL.md", enabled=False),
        CatalogEntry(kind="skill", name="enabled-alternative", namespace="user",
                     description="d", path="/s/enabled-alternative/SKILL.md", enabled=True),
    ]
    emb = np.array([[1.0, 0.0], [0.7, 0.714]], dtype=np.float32)
    catalog_mod.save(entries)
    index_mod.save(entries, emb, "h")

    class _Fixed:
        def embed(self, texts):
            for _ in texts:
                yield np.array([1.0, 0.0], dtype=np.float32)

    with patch.object(index_mod, "_embed_model", return_value=_Fixed()):
        result = matcher.pick_stateless("q", Config(), top_k=2, candidates=2, threshold=0.0)

    names = [p.entry.name for p in result.picks]
    assert "disabled-but-relevant" not in names
    assert names == ["enabled-alternative"]
