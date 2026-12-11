"""Tests for aggregator_clusterer.classification module."""
from __future__ import annotations

import json

import pytest
from unittest.mock import MagicMock, patch

from aggregator_clusterer.candidates import CandidateMatch
from aggregator_clusterer.classification import (
    ClassificationResult,
    _SYSTEM_PROMPT,
    _SYSTEM_PROMPT_V2,
    _SYSTEM_PROMPT_V3,
    _TITLE_LIMIT,
    _build_system_prompt,
    build_classify_system_prompt,
    _attempt,
    _truncate_title,
    classify_article,
    parse_classification_content,
    is_section_title_blocked,
)
from aggregator_clusterer.config import ClustererSettings
from aggregator_clusterer.worker import (
    _MERGE_SYSTEM_PROMPT_V1,
    _MERGE_SYSTEM_PROMPT_V2,
    _build_merge_messages,
)
from aggregator_common.models import ClassificationLabel

from .conftest import make_article, make_source, make_thread

_SETTINGS = ClustererSettings()


def _mock_response(content: str) -> MagicMock:
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = content
    response.usage = None
    return response


class TestClassifyArticle:
    def test_happy_path_returns_populated_result(self, db_session):
        src = make_source(db_session, url="https://cls1.test/feed.xml")
        article = make_article(
            db_session, source_id=src.id, dedup_key="k1",
            clean_title="AI Breakthrough Announced",
            summary="A major AI development.",
        )
        payload = {
            "label": "new_thread",
            "thread_id": None,
            "confidence": 0.9,
            "new_facts": ["Fact one", "Fact two"],
            "reason": "Distinct new story",
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, [], db_session, _SETTINGS)

        assert isinstance(result, ClassificationResult)
        assert result.label == ClassificationLabel.new_thread
        assert result.thread_id is None
        assert result.confidence == 0.9
        assert "Fact one" in result.new_facts
        assert result.reason == "Distinct new story"
        assert result.is_error is False

    def test_llm_exception_returns_new_thread_fallback(self, db_session):
        src = make_source(db_session, url="https://cls2.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1")
        with patch(
            "aggregator_clusterer.classification.litellm.completion",
            side_effect=Exception("timeout"),
        ):
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.label == ClassificationLabel.new_thread
        assert result.confidence == 0.0
        assert result.reason == "classification_error"
        assert result.is_error is True

    def test_json_parse_error_returns_new_thread_fallback(self, db_session):
        src = make_source(db_session, url="https://cls3.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1")
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response("not valid json {{{")
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.label == ClassificationLabel.new_thread
        assert result.confidence == 0.0
        assert result.is_error is True

    def test_empty_llm_response_signals_error(self, db_session):
        src = make_source(db_session, url="https://cls3b.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1-empty")
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response("")
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.is_error is True
        assert result.confidence == 0.0

    def test_invalid_label_signals_error(self, db_session):
        src = make_source(db_session, url="https://cls3c.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1-invalid")
        payload = {
            "label": "not_a_real_label",
            "thread_id": None,
            "confidence": 0.9,
            "new_facts": [],
            "reason": "Test",
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.is_error is True
        assert result.confidence == 0.0

    def test_new_thread_label_forces_thread_id_none(self, db_session):
        src = make_source(db_session, url="https://cls4.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1")
        thread = make_thread(db_session)
        payload = {
            "label": "new_thread",
            "thread_id": thread.id,  # LLM erroneously provides a thread_id
            "confidence": 0.8,
            "new_facts": [],
            "reason": "New story",
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.label == ClassificationLabel.new_thread
        assert result.thread_id is None

    def test_related_new_thread_forces_thread_id_none(self, db_session):
        src = make_source(db_session, url="https://cls5.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1")
        thread = make_thread(db_session)
        payload = {
            "label": "related_new_thread",
            "thread_id": thread.id,
            "confidence": 0.7,
            "new_facts": [],
            "reason": "Related but separate",
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.label == ClassificationLabel.related_new_thread
        assert result.thread_id is None

    def test_confidence_clamped_to_zero_one(self, db_session):
        src = make_source(db_session, url="https://cls6.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1")
        payload = {
            "label": "new_thread",
            "thread_id": None,
            "confidence": 1.5,  # out of range above 1.0
            "new_facts": [],
            "reason": "Test",
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.confidence == 1.0

    def test_confidence_clamped_below_zero(self, db_session):
        src = make_source(db_session, url="https://cls7.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1")
        payload = {
            "label": "new_thread",
            "thread_id": None,
            "confidence": -0.5,
            "new_facts": [],
            "reason": "Test",
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.confidence == 0.0

    def test_thread_title_parsed_from_llm_response(self, db_session):
        """thread_title field is extracted from the LLM response."""
        src = make_source(db_session, url="https://cls8.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1")
        payload = {
            "label": "new_thread",
            "thread_id": None,
            "confidence": 0.9,
            "new_facts": [],
            "reason": "New story",
            "thread_title": "Researchers publish findings on climate adaptation",
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.thread_title == "Researchers publish findings on climate adaptation"

    def test_thread_title_absent_in_response_yields_none(self, db_session):
        """Missing thread_title in LLM response produces None (backwards-compatible)."""
        src = make_source(db_session, url="https://cls9.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1")
        payload = {
            "label": "new_thread",
            "thread_id": None,
            "confidence": 0.8,
            "new_facts": [],
            "reason": "Test",
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.thread_title is None

    def test_thread_title_word_boundary_truncation(self, db_session):
        """A long title with spaces is truncated at the last whole word before the limit."""
        src = make_source(db_session, url="https://cls10.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1")
        # Craft a title that would be cut mid-word by a hard char slice but has a space before the limit.
        # "UK to ban social media for under-16s, with exemptions for messaging apps and new AI chatbots extra"
        # With limit=80, the hard slice would cut mid-word; word-boundary should stop at the last space.
        long_title = "UK to ban social media for under-16s, with exemptions for messaging apps and new AI chatbots"
        payload = {
            "label": "new_thread",
            "thread_id": None,
            "confidence": 0.8,
            "new_facts": [],
            "reason": "Test",
            "thread_title": long_title,
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.thread_title is not None
        assert result.thread_title.endswith("…")
        # Must not end mid-word: the character before '…' should not be a word character mid-token
        body = result.thread_title[:-1]  # strip the ellipsis
        assert not body.endswith(" ")  # no trailing space before ellipsis
        assert len(result.thread_title) <= _TITLE_LIMIT + 1  # TITLE_LIMIT chars + '…'

    def test_thread_title_short_title_unchanged(self, db_session):
        """A title already within the limit is returned as-is with no spurious ellipsis."""
        src = make_source(db_session, url="https://cls10b.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1b")
        short_title = "Scientists discover new treatment"
        payload = {
            "label": "new_thread",
            "thread_id": None,
            "confidence": 0.8,
            "new_facts": [],
            "reason": "Test",
            "thread_title": short_title,
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.thread_title == short_title
        assert not result.thread_title.endswith("…")

    def test_thread_title_no_space_long_token_hard_cut_fallback(self, db_session):
        """A single long token with no spaces falls back to a hard cut with ellipsis appended."""
        src = make_source(db_session, url="https://cls10c.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="k1c")
        long_no_space = "A" * 120
        payload = {
            "label": "new_thread",
            "thread_id": None,
            "confidence": 0.8,
            "new_facts": [],
            "reason": "Test",
            "thread_title": long_no_space,
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.thread_title is not None
        assert result.thread_title.endswith("…")
        assert len(result.thread_title) == _TITLE_LIMIT + 1  # hard cut at limit + '…'
        assert result.thread_title == "A" * _TITLE_LIMIT + "…"

    def test_classifier_attaches_to_non_first_candidate(self, db_session):
        """LLM picks the 2nd-ranked candidate; result carries that thread_id, not the top one."""
        src = make_source(db_session, url="https://nonfirst.test/feed.xml")
        article = make_article(
            db_session, source_id=src.id, dedup_key="nf1",
            clean_title="Update", summary="New detail.",
        )
        thread1 = make_thread(db_session, title="Thread One")
        thread2 = make_thread(db_session, title="Thread Two")
        thread3 = make_thread(db_session, title="Thread Three")

        candidates = [
            CandidateMatch(thread_id=thread1.id, composite_score=0.9, signals={}),
            CandidateMatch(thread_id=thread2.id, composite_score=0.7, signals={}),
            CandidateMatch(thread_id=thread3.id, composite_score=0.5, signals={}),
        ]
        payload = {
            "label": "same_thread_new_fact",
            "thread_id": thread2.id,
            "confidence": 0.85,
            "new_facts": ["New detail"],
            "reason": "Continues thread two",
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, candidates, db_session, _SETTINGS)

        assert result.label == ClassificationLabel.same_thread_new_fact
        assert result.thread_id == thread2.id

    def test_thread_id_not_in_presented_candidates_yields_no_attachment(self, db_session):
        """LLM returns a thread_id outside the presented candidate set; classify_article rejects it."""
        src = make_source(db_session, url="https://hallucin.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="hall1")
        thread1 = make_thread(db_session, title="Thread One")

        candidates = [
            CandidateMatch(thread_id=thread1.id, composite_score=0.9, signals={}),
        ]
        payload = {
            "label": "same_thread_new_fact",
            "thread_id": 99999,  # not in presented_ids
            "confidence": 0.8,
            "new_facts": [],
            "reason": "Hallucinated thread id",
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, candidates, db_session, _SETTINGS)

        assert result.thread_id is None

    def test_candidates_beyond_max_classifier_limit_are_excluded(self, db_session):
        """Candidates beyond clusterer_max_classifier_candidates are not presented to the LLM;
        a thread_id from them is treated as out-of-set and rejected."""
        src = make_source(db_session, url="https://maxcap.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="maxcap1")
        threads = [make_thread(db_session, title=f"Thread {i}") for i in range(5)]

        candidates = [
            CandidateMatch(thread_id=t.id, composite_score=float(5 - i), signals={})
            for i, t in enumerate(threads)
        ]
        settings = ClustererSettings(clusterer_max_classifier_candidates=2)

        # LLM returns thread_id of the 3rd candidate (index 2), which is beyond the cap of 2.
        payload = {
            "label": "same_thread_new_fact",
            "thread_id": threads[2].id,
            "confidence": 0.8,
            "new_facts": [],
            "reason": "Test",
        }
        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response(json.dumps(payload))
            result = classify_article(article, candidates, db_session, settings)

        assert result.thread_id is None

    def test_llm_exception_with_candidates_returns_new_thread(self, db_session):
        """LLM exception while candidates are present still falls back to new_thread without raising."""
        src = make_source(db_session, url="https://exc-cand.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="exc-c1")
        thread = make_thread(db_session, title="Some thread")
        candidates = [CandidateMatch(thread_id=thread.id, composite_score=0.8, signals={})]

        with patch(
            "aggregator_clusterer.classification.litellm.completion",
            side_effect=Exception("network error"),
        ):
            result = classify_article(article, candidates, db_session, _SETTINGS)

        assert result.label == ClassificationLabel.new_thread
        assert result.thread_id is None
        assert result.is_error is True

    def test_malformed_json_with_candidates_returns_new_thread(self, db_session):
        """Malformed LLM JSON while candidates are present still falls back to new_thread without raising."""
        src = make_source(db_session, url="https://badjson-cand.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key="bj-c1")
        thread = make_thread(db_session, title="Some thread")
        candidates = [CandidateMatch(thread_id=thread.id, composite_score=0.8, signals={})]

        with patch("aggregator_clusterer.classification.litellm.completion") as mock_llm:
            mock_llm.return_value = _mock_response("{not valid json")
            result = classify_article(article, candidates, db_session, _SETTINGS)

        assert result.label == ClassificationLabel.new_thread
        assert result.thread_id is None
        assert result.is_error is True


class TestTruncateTitle:
    """Unit tests for _truncate_title — pure function, no DB needed."""

    def test_short_title_returned_unchanged(self):
        title = "Short title"
        assert _truncate_title(title) == title

    def test_title_at_exact_limit_returned_unchanged(self):
        title = "x" * _TITLE_LIMIT
        assert _truncate_title(title) == title

    def test_long_title_with_spaces_truncated_at_word_boundary(self):
        title = ("word " * 20).rstrip()  # 100 chars (20 x "word " - trailing space)
        result = _truncate_title(title)
        assert result.endswith("…")
        assert len(result) <= _TITLE_LIMIT + 1
        body = result[:-1]
        assert not body.endswith(" ")

    def test_no_space_long_token_hard_cut(self):
        title = "A" * 100
        result = _truncate_title(title)
        assert result == "A" * _TITLE_LIMIT + "…"

    def test_custom_limit_respected(self):
        title = "hello world extra"
        result = _truncate_title(title, limit=11)
        # "hello world" is 11 chars, fits exactly; "hello world extra" is 17 > 11
        # hard slice "hello world" has last space at index 5, so truncates to "hello" + "…"
        assert result == "hello…"


class TestIsSectionTitleBlocked:
    def _article(self, *, clean_title=None, feed_title=None):
        from datetime import datetime, timezone
        from aggregator_common.models import Article
        return Article(
            source_id=1,
            dedup_key="stb-dummy",
            status="ready",
            raw_payload={},
            retrieved_at=datetime.now(tz=timezone.utc),
            clean_title=clean_title,
            feed_title=feed_title,
        )

    def test_exact_match_top_stories_returns_true(self):
        article = self._article(feed_title="top stories")
        assert is_section_title_blocked(article, _SETTINGS) is True

    def test_case_insensitive_match_returns_true(self):
        article = self._article(feed_title="Top Stories")
        assert is_section_title_blocked(article, _SETTINGS) is True

    def test_homepage_exact_match_returns_true(self):
        article = self._article(feed_title="homepage")
        assert is_section_title_blocked(article, _SETTINGS) is True

    def test_breaking_news_exact_match_returns_true(self):
        article = self._article(feed_title="breaking news")
        assert is_section_title_blocked(article, _SETTINGS) is True

    def test_heuristic_match_single_word_in_blocklist_returns_true(self):
        # "latest" is a single-word blocked phrase; heuristic also fires for short titles
        article = self._article(feed_title="latest")
        assert is_section_title_blocked(article, _SETTINGS) is True

    def test_real_headline_not_blocked(self):
        article = self._article(feed_title="Scientists Discover New Alzheimer's Treatment")
        assert is_section_title_blocked(article, _SETTINGS) is False

    def test_clean_title_checked_before_feed_title(self):
        # clean_title="top stories" fires even though feed_title is a real headline
        article = self._article(
            clean_title="top stories",
            feed_title="Scientists Discover New Treatment",
        )
        assert is_section_title_blocked(article, _SETTINGS) is True

    def test_custom_blocklist_used(self):
        from aggregator_clusterer.config import ClustererSettings as CS
        custom = CS(clusterer_section_title_blocklist=["custom section"])
        article = self._article(feed_title="custom section")
        assert is_section_title_blocked(article, custom) is True
        assert is_section_title_blocked(article, _SETTINGS) is False

    def test_empty_title_not_blocked(self):
        article = self._article(feed_title=None, clean_title=None)
        assert is_section_title_blocked(article, _SETTINGS) is False

    def test_section_title_article_has_no_thread_membership(self, db_session):
        """Guard returning True means no ThreadMembership is created for the article."""
        src = make_source(db_session, url="https://stb-db.test/feed.xml")
        article = make_article(
            db_session,
            source_id=src.id,
            dedup_key="stb-db-ts1",
            feed_title="Top Stories",
        )
        assert is_section_title_blocked(article, _SETTINGS) is True
        from aggregator_common.models import ThreadMembership
        membership = (
            db_session.query(ThreadMembership)
            .filter(ThreadMembership.article_id == article.id)
            .first()
        )
        assert membership is None


class TestClustererSettings:
    def test_max_classifier_candidates_default(self):
        settings = ClustererSettings()
        assert settings.clusterer_max_classifier_candidates == 5

    def test_max_classifier_candidates_from_env(self, monkeypatch):
        monkeypatch.setenv("CLUSTERER_MAX_CLASSIFIER_CANDIDATES", "3")
        settings = ClustererSettings()
        assert settings.clusterer_max_classifier_candidates == 3

    # AC4: classify variant validation
    def test_classify_variant_default_is_v1(self):
        s = ClustererSettings()
        assert s.clusterer_classify_prompt_variant == "v1"

    def test_classify_variant_v2_accepted(self, monkeypatch):
        monkeypatch.setenv("CLUSTERER_CLASSIFY_PROMPT_VARIANT", "v2")
        s = ClustererSettings()
        assert s.clusterer_classify_prompt_variant == "v2"

    def test_classify_variant_v3_accepted(self, monkeypatch):
        monkeypatch.setenv("CLUSTERER_CLASSIFY_PROMPT_VARIANT", "v3")
        s = ClustererSettings()
        assert s.clusterer_classify_prompt_variant == "v3"

    def test_classify_variant_invalid_raises(self, monkeypatch):
        monkeypatch.setenv("CLUSTERER_CLASSIFY_PROMPT_VARIANT", "v99")
        with pytest.raises(Exception) as exc_info:
            ClustererSettings()
        assert "CLUSTERER_CLASSIFY_PROMPT_VARIANT" in str(exc_info.value)

    def test_classify_variant_v4_raises(self, monkeypatch):
        monkeypatch.setenv("CLUSTERER_CLASSIFY_PROMPT_VARIANT", "v4")
        with pytest.raises(Exception) as exc_info:
            ClustererSettings()
        assert "CLUSTERER_CLASSIFY_PROMPT_VARIANT" in str(exc_info.value)

    # AC4: merge variant validation
    def test_merge_variant_default_is_v1(self):
        s = ClustererSettings()
        assert s.clusterer_merge_prompt_variant == "v1"

    def test_merge_variant_v2_accepted(self, monkeypatch):
        monkeypatch.setenv("CLUSTERER_MERGE_PROMPT_VARIANT", "v2")
        s = ClustererSettings()
        assert s.clusterer_merge_prompt_variant == "v2"

    def test_merge_variant_invalid_raises(self, monkeypatch):
        monkeypatch.setenv("CLUSTERER_MERGE_PROMPT_VARIANT", "v99")
        with pytest.raises(Exception) as exc_info:
            ClustererSettings()
        assert "CLUSTERER_MERGE_PROMPT_VARIANT" in str(exc_info.value)


# ---------------------------------------------------------------------------
# AC1: v1 system prompt is byte-identical to default (no variant)
# AC7: v2 classify prompt contains Thread scope and Examples
# ---------------------------------------------------------------------------

class TestBuildSystemPromptVariant:
    def test_v1_returns_v1_constant(self):
        assert _build_system_prompt("v1") == _SYSTEM_PROMPT

    def test_v2_returns_v2_constant(self):
        assert _build_system_prompt("v2") == _SYSTEM_PROMPT_V2

    def test_v1_and_v2_differ(self):
        assert _build_system_prompt("v1") != _build_system_prompt("v2")

    def test_v2_contains_thread_scope(self):
        prompt = _build_system_prompt("v2")
        assert "Thread scope" in prompt

    def test_v1_lacks_thread_scope(self):
        prompt = _build_system_prompt("v1")
        assert "Thread scope" not in prompt

    def test_v2_contains_examples_section(self):
        prompt = _build_system_prompt("v2")
        assert "Examples:" in prompt

    def test_v1_lacks_examples_section(self):
        prompt = _build_system_prompt("v1")
        assert "Examples:" not in prompt

    def test_v2_contains_updated_label_semantics(self):
        # v2 rewrites label semantics to be more specific
        prompt = _build_system_prompt("v2")
        assert "no candidate thread covers this story" in prompt

    def test_v1_uses_original_label_semantics(self):
        prompt = _build_system_prompt("v1")
        assert "article starts a distinct new story" in prompt

    # --- v3 tests (AC4) ---

    def test_v3_returns_v3_constant(self):
        assert _build_system_prompt("v3") is _SYSTEM_PROMPT_V3

    def test_v3_contains_how_to_decide_section(self):
        prompt = _build_system_prompt("v3")
        assert "How to decide:" in prompt

    def test_v3_contains_all_seven_examples(self):
        prompt = _build_system_prompt("v3")
        assert "Putin's territorial demands dim ceasefire hopes" in prompt
        assert "Verstappen jokes with engineer about the clutch in FP2" in prompt
        assert "Opinion: the Elder Scrolls timeline has stagnated" in prompt
        assert "Bomb threats hit several European flights" in prompt
        assert "Xbox's first COO is out after a few months" in prompt
        assert "Meta launches Muse Spaces for group collaboration" in prompt
        assert "Brazilian GP qualifying: Hamilton on pole" in prompt

    def test_v3_differs_from_v1(self):
        assert _build_system_prompt("v3") != _build_system_prompt("v1")

    def test_v3_differs_from_v2(self):
        assert _build_system_prompt("v3") != _build_system_prompt("v2")

    def test_v1_byte_identical_to_constant(self):
        assert _build_system_prompt("v1") == _SYSTEM_PROMPT

    def test_v2_byte_identical_to_constant(self):
        assert _build_system_prompt("v2") == _SYSTEM_PROMPT_V2

    def test_bogus_raises_value_error(self):
        with pytest.raises(ValueError, match="unknown classify prompt variant"):
            _build_system_prompt("bogus")


# ---------------------------------------------------------------------------
# AC1: v1 merge messages are byte-identical to default
# AC7: v2 merge prompt has more permissive same-story guidance
# ---------------------------------------------------------------------------

class TestBuildMergeMessagesVariant:
    def _make_mock_thread(self, title="Thread A", summary="Summary A"):
        from unittest.mock import MagicMock
        t = MagicMock()
        t.representative_title = title
        t.rolling_summary = summary
        return t

    def test_v1_merge_messages_use_v1_system_prompt(self):
        keep = self._make_mock_thread("T1", "S1")
        absorb = self._make_mock_thread("T2", "S2")
        msgs = _build_merge_messages(keep, absorb, variant="v1")
        assert msgs[0]["content"] == _MERGE_SYSTEM_PROMPT_V1

    def test_v2_merge_messages_use_v2_system_prompt(self):
        keep = self._make_mock_thread("T1", "S1")
        absorb = self._make_mock_thread("T2", "S2")
        msgs = _build_merge_messages(keep, absorb, variant="v2")
        assert msgs[0]["content"] == _MERGE_SYSTEM_PROMPT_V2

    def test_default_variant_is_v1(self):
        keep = self._make_mock_thread("T1", "S1")
        absorb = self._make_mock_thread("T2", "S2")
        msgs_default = _build_merge_messages(keep, absorb)
        msgs_v1 = _build_merge_messages(keep, absorb, variant="v1")
        assert msgs_default == msgs_v1

    def test_v2_contains_ongoing_story_text(self):
        assert "ongoing story" in _MERGE_SYSTEM_PROMPT_V2

    def test_v1_uses_conservative_guidance(self):
        assert "conservative" in _MERGE_SYSTEM_PROMPT_V1.lower()

    def test_v2_and_v1_differ(self):
        assert _MERGE_SYSTEM_PROMPT_V1 != _MERGE_SYSTEM_PROMPT_V2


# ---------------------------------------------------------------------------
# AC6a: classify_article passes v2 system prompt when configured
# ---------------------------------------------------------------------------

class TestClassifyWithV2Variant:
    def test_classify_uses_v2_system_prompt_when_configured(self, db_session):
        import pytest
        from aggregator_clusterer.config import ClustererSettings as _CS

        v2_settings = _CS(clusterer_classify_prompt_variant="v2")

        src = make_source(db_session, url="https://v2-cls.test/feed.xml")
        article = make_article(
            db_session, source_id=src.id, dedup_key="v2-cls-k1",
            clean_title="Some News Article",
            summary="A news development.",
        )
        payload = {
            "label": "new_thread",
            "thread_id": None,
            "confidence": 0.9,
            "new_facts": [],
            "reason": "New story",
        }
        captured_messages = []

        def _capture_llm(**kwargs):
            captured_messages.extend(kwargs.get("messages", []))
            response = MagicMock()
            response.choices = [MagicMock()]
            response.choices[0].message.content = json.dumps(payload)
            response.usage = None
            return response

        with patch("aggregator_clusterer.classification.litellm.completion", side_effect=_capture_llm):
            result = classify_article(article, [], db_session, v2_settings)

        assert result.is_error is False
        system_msgs = [m for m in captured_messages if m.get("role") == "system"]
        assert len(system_msgs) >= 1
        assert "Thread scope" in system_msgs[0]["content"]

    def test_classify_uses_v1_system_prompt_by_default(self, db_session):
        src = make_source(db_session, url="https://v1-cls.test/feed.xml")
        article = make_article(
            db_session, source_id=src.id, dedup_key="v1-cls-k1",
            clean_title="Some News Article V1",
            summary="A news development.",
        )
        payload = {
            "label": "new_thread",
            "thread_id": None,
            "confidence": 0.85,
            "new_facts": [],
            "reason": "New story",
        }
        captured_messages = []

        def _capture_llm(**kwargs):
            captured_messages.extend(kwargs.get("messages", []))
            response = MagicMock()
            response.choices = [MagicMock()]
            response.choices[0].message.content = json.dumps(payload)
            response.usage = None
            return response

        with patch("aggregator_clusterer.classification.litellm.completion", side_effect=_capture_llm):
            result = classify_article(article, [], db_session, _SETTINGS)

        assert result.is_error is False
        system_msgs = [m for m in captured_messages if m.get("role") == "system"]
        assert len(system_msgs) >= 1
        assert "Thread scope" not in system_msgs[0]["content"]


# ---------------------------------------------------------------------------
# AC5: three-row shadow output with v2 and v3 classify arms
# ---------------------------------------------------------------------------

class TestClassifyThreeRowShadow:
    """With control=v1 and arms v2+v3, three rows are written with distinct prompt_hash values."""

    def test_three_rows_v2_v3_distinct_hashes(self, db_session_factory):
        import time
        from types import SimpleNamespace

        import aggregator_common.db as db_mod
        import aggregator_common.experiment as _exp_module
        from aggregator_common.models import LlmShadowResult
        from sqlalchemy import select as sa_select

        # Capture original factory to restore after test
        original_factory = db_mod.SessionFactory

        # Reset experiment state before test
        with _exp_module._lock:
            orig_config = _exp_module._config
            orig_initialized = _exp_module._initialized
            orig_executor = _exp_module._executor
            _exp_module._config = None
            _exp_module._initialized = False
            _exp_module._executor = None
        orig_counters = _exp_module._counters
        orig_budget = _exp_module._budget
        _exp_module._counters = _exp_module._Counters()
        _exp_module._budget = _exp_module._BudgetCache()

        db_mod.SessionFactory = db_session_factory

        try:
            cfg = json.dumps({
                "enabled": True,
                "name": "cls-v3-exp",
                "until": "2030-01-01T00:00:00Z",
                "max_daily_cost_usd": 100.0,
                "operations": {
                    "clusterer.classify": {
                        "sample_rate": 1.0,
                        "arms": [
                            {"name": "v2-arm", "model": "gpt-6-luna", "params": {}, "prompt": "v2"},
                            {"name": "v3-arm", "model": "gpt-6-luna", "params": {}, "prompt": "v3"},
                        ],
                    }
                },
            })
            settings = SimpleNamespace(llm_experiment=cfg)
            _exp_module.init(settings)

            v1_msgs = [{"role": "system", "content": _SYSTEM_PROMPT}]
            v2_msgs = [{"role": "system", "content": _SYSTEM_PROMPT_V2}]
            v3_msgs = [{"role": "system", "content": _SYSTEM_PROMPT_V3}]
            ref = "cls-shadow-three-rows-ref-7"

            decision = _exp_module.Decision(
                name="cls-v3-exp", key="clusterer.classify", ref_id=ref,
                arms=[
                    _exp_module.Arm(name="v2-arm", model="gpt-6-luna", params={}, prompt="v2"),
                    _exp_module.Arm(name="v3-arm", model="gpt-6-luna", params={}, prompt="v3"),
                ],
            )
            control_outcome = _exp_module.CallOutcome(
                status="ok", value=None, output=None,
                raw_output=None, attempts=1, request_ids=[], error=None,
            )

            def fake_attempt(kw):
                return _exp_module.CallOutcome(
                    status="ok", value=None, output=None,
                    raw_output=None, attempts=1, request_ids=[], error=None,
                )

            _exp_module.submit_shadow(
                decision,
                {"model": "ctrl-model", "messages": v1_msgs},
                control_outcome,
                fake_attempt,
                control_variant="v1",
                variant_messages={"v2": v2_msgs, "v3": v3_msgs},
            )

            time.sleep(0.5)

            sess = db_session_factory()
            try:
                rows = sess.execute(
                    sa_select(LlmShadowResult).where(LlmShadowResult.ref_id == ref)
                ).scalars().all()
                assert len(rows) == 3

                by_arm = {r.arm: r for r in rows}
                assert "control" in by_arm
                assert "v2-arm" in by_arm
                assert "v3-arm" in by_arm

                hashes = {r.prompt_hash for r in rows}
                assert len(hashes) == 3, "All three rows must have distinct prompt_hash values"

                assert by_arm["v2-arm"].params.get("prompt") == "v2"
                assert by_arm["v3-arm"].params.get("prompt") == "v3"
            finally:
                sess.close()

        finally:
            # Restore experiment state
            with _exp_module._lock:
                executor = _exp_module._executor
                _exp_module._config = orig_config
                _exp_module._initialized = orig_initialized
                _exp_module._executor = orig_executor
            if executor is not None:
                executor.shutdown()
            _exp_module._counters = orig_counters
            _exp_module._budget = orig_budget
            db_mod.SessionFactory = original_factory


# ---------------------------------------------------------------------------
# AC5-AC7: classify-specific LLM settings (model, tokens, reasoning_effort)
# ---------------------------------------------------------------------------

class TestClassifyLLMSettings:
    """Verify classify_article uses classify-specific model/token/reasoning_effort settings."""

    def _capture_classify_kwargs(self, db_session, settings, payload=None):
        """Run classify_article and return the kwargs passed to litellm.completion."""
        if payload is None:
            payload = {
                "label": "new_thread",
                "thread_id": None,
                "confidence": 0.9,
                "new_facts": [],
                "reason": "Test",
            }
        from .conftest import make_source, make_article

        src = make_source(db_session, url=f"https://llm-settings-{id(settings)}.test/feed.xml")
        article = make_article(db_session, source_id=src.id, dedup_key=f"llm-s-{id(settings)}")

        captured = {}

        def _capture(**kwargs):
            captured.update(kwargs)
            response = MagicMock()
            response.choices = [MagicMock()]
            response.choices[0].message.content = json.dumps(payload)
            response.usage = None
            return response

        with patch("aggregator_clusterer.classification.litellm.completion", side_effect=_capture):
            classify_article(article, [], db_session, settings)

        return captured

    def test_defaults_unchanged(self, db_session):
        """With no classify-specific overrides, kwargs are dict-equal to the previous hardcoded values."""
        settings = ClustererSettings()
        kwargs = self._capture_classify_kwargs(db_session, settings)

        assert kwargs["model"] == "gpt-4.1"
        assert kwargs["max_tokens"] == 512
        assert kwargs["temperature"] == 0.0
        assert "reasoning_effort" not in kwargs
        assert "max_completion_tokens" not in kwargs

    def test_luna_none_v3_kwargs(self, db_session, monkeypatch):
        """With luna-none-v3 config, classify kwargs match the expected shadow arm setup (§7)."""
        monkeypatch.setenv("CLUSTERER_CLASSIFY_LLM_MODEL", "gpt-6-luna")
        monkeypatch.setenv("CLUSTERER_CLASSIFY_LLM_MAX_OUTPUT_TOKENS", "512")
        monkeypatch.setenv("CLUSTERER_CLASSIFY_LLM_REASONING_EFFORT", "none")
        settings = ClustererSettings()

        kwargs = self._capture_classify_kwargs(db_session, settings)

        assert kwargs["model"] == "gpt-6-luna"
        assert kwargs.get("max_completion_tokens") == 512
        assert "max_tokens" not in kwargs
        assert kwargs["temperature"] == 0.0
        assert kwargs["reasoning_effort"] == "none"
        assert "reasoning_effort" in kwargs.get("allowed_openai_params", [])

    def test_merge_model_does_not_affect_classify(self, db_session, monkeypatch):
        """Changing CLUSTERER_MERGE_LLM_MODEL has no effect on classify kwargs."""
        monkeypatch.setenv("CLUSTERER_MERGE_LLM_MODEL", "gpt-6-luna")
        settings = ClustererSettings()

        kwargs = self._capture_classify_kwargs(db_session, settings)

        assert kwargs["model"] == "gpt-4.1"
        assert "reasoning_effort" not in kwargs


_PARSE_CASES = [
    (
        "valid_attach",
        json.dumps({"label": "same_thread_new_fact", "thread_id": 7, "confidence": 0.8,
                    "new_facts": ["f"], "reason": "r", "thread_title": "T"}),
        "ok", None,
        {"label": "same_thread_new_fact", "thread_id": 7, "raw_thread_id": 7, "confidence": 0.8,
         "new_facts": ["f"], "reason": "r", "thread_title": "T"},
    ),
    (
        "valid_new_thread",
        json.dumps({"label": "new_thread", "thread_id": None, "confidence": 0.9, "thread_title": "N"}),
        "ok", None,
        {"label": "new_thread", "thread_id": None, "raw_thread_id": None, "confidence": 0.9,
         "new_facts": [], "reason": "", "thread_title": "N"},
    ),
    (
        "non_presented_thread_id",
        json.dumps({"label": "same_thread_new_fact", "thread_id": 99, "confidence": 0.5}),
        "ok", None,
        {"label": "same_thread_new_fact", "thread_id": None, "raw_thread_id": 99, "confidence": 0.5,
         "new_facts": [], "reason": "", "thread_title": None},
    ),
    ("empty_content", "", "parse_error", "empty_content", None),
    ("invalid_json", "not json", "parse_error", "json_parse_error: Expecting value: line 1 column 1 (char 0)", None),
    (
        "invalid_label",
        json.dumps({"label": "bogus", "thread_id": None}),
        "parse_error", "invalid_label: 'bogus' is not a valid ClassificationLabel", None,
    ),
    (
        "confidence_out_of_range",
        json.dumps({"label": "new_thread", "confidence": 5}),
        "ok", None,
        {"label": "new_thread", "thread_id": None, "raw_thread_id": None, "confidence": 1.0,
         "new_facts": [], "reason": "", "thread_title": None},
    ),
]


class TestParseClassificationContent:
    @pytest.mark.parametrize(
        "content,status,error,output",
        [c[1:] for c in _PARSE_CASES],
        ids=[c[0] for c in _PARSE_CASES],
    )
    def test_attempt_outcome_matches_parser(self, content, status, error, output):
        presented = {7, 8}
        response = _mock_response(content)
        with patch("litellm.completion", return_value=response):
            outcome = _attempt({}, presented)

        assert outcome.status == status
        assert outcome.error == error
        assert outcome.output == output
        assert outcome.raw_output == (content or "")
        assert outcome.attempts == 1
        assert outcome.request_ids == []
        assert outcome.response is response
        if status == "ok":
            assert outcome.value.label.value == output["label"]
            assert outcome.value.thread_id == output["thread_id"]
            assert outcome.value.confidence == output["confidence"]
        else:
            assert outcome.value is None

        parsed = parse_classification_content(content, presented)
        assert parsed.status == status
        assert parsed.error == error
        assert parsed.parsed == output
        assert (parsed.result is not None) == (status == "ok")


@pytest.mark.parametrize(
    "variant,expected",
    [("v1", _SYSTEM_PROMPT), ("v2", _SYSTEM_PROMPT_V2), ("v3", _SYSTEM_PROMPT_V3)],
)
def test_build_classify_system_prompt_matches_alias(variant, expected):
    assert build_classify_system_prompt(variant) == _build_system_prompt(variant) == expected
