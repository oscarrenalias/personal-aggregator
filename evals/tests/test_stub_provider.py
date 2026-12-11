import json

from shared.stub_provider import call_api


def _prompt(system: str, user: str = "") -> str:
    return json.dumps(
        [{"role": "system", "content": system}, {"role": "user", "content": user}]
    )


def _out(prompt: str, vars_: dict | None = None) -> dict:
    return json.loads(call_api(prompt, {}, {"vars": vars_ or {}})["output"])


USER_WITH = "Article X\n\n## Candidate threads\n- thread_id=42 Foo\n- thread_id=7 Bar\n"
USER_WITHOUT = "Article X\n\n## Candidate threads\n(none)\n"


def test_classify_with_candidates():
    assert _out(_prompt("classify", USER_WITH)) == {
        "label": "same_thread_new_fact",
        "thread_id": 42,
        "confidence": 0.9,
        "new_facts": [],
        "reason": "stub",
    }


def test_classify_without_candidates():
    assert _out(_prompt("classify", USER_WITHOUT)) == {
        "label": "new_thread",
        "thread_id": None,
        "confidence": 0.9,
        "new_facts": [],
        "reason": "stub",
    }


def test_classify_v2_v3_prompts_with_same_story_route_to_classify():
    for system in (
        "v2: decide whether this is the same story as a thread",
        "v3: same underlying story? RankResult importance_score",
    ):
        out = _out(_prompt(system, USER_WITH), {"thread_a_title": "MERGE x"})
        assert out["label"] == "same_thread_new_fact"
        assert "same_story" not in out


def test_merge_unchanged():
    system = "Decide if these are the same story."
    assert _out(_prompt(system), {"thread_a_title": "MERGE a"}) == {
        "same_story": True,
        "reason": "stub",
    }
    assert _out(_prompt(system), {"thread_a_title": "other"}) == {
        "same_story": False,
        "reason": "stub",
    }


def test_rank_unchanged():
    out = _out(
        _prompt("Return RankResult"),
        {"production_score": 77, "title": "T"},
    )
    assert out == {
        "summary": "Stub summary for: T",
        "topics": ["stub-topic"],
        "importance_score": 77,
        "importance_reason": "stub",
        "categories": [],
        "entities": ["StubEntity"],
    }
