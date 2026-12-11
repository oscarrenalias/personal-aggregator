"""Tests for evals/clusterer_classify/prompts.py message construction."""

import pytest

from aggregator_clusterer.classification import build_classify_system_prompt
from clusterer_classify.prompts import classify_v1, classify_v2, classify_v3

_FUNCS = {"v1": classify_v1, "v2": classify_v2, "v3": classify_v3}

_INPUTS = [
    "## Article\nTitle: Foo\nSummary: line one\nline two\n\n## Candidate threads\n1. thread_id=7: Bar\n",
    "## Article\nTitle: (no title)\nSummary: (no summary)\n\n## Candidate threads\n(none)\n  trailing  \n",
    "unicode — “quotes” …\n\n",
]


@pytest.mark.parametrize("variant", ["v1", "v2", "v3"])
@pytest.mark.parametrize("classifier_input", _INPUTS)
def test_messages(variant, classifier_input):
    msgs = _FUNCS[variant]({"vars": {"classifier_input": classifier_input}})
    assert [m["role"] for m in msgs] == ["system", "user"]
    assert msgs[0]["content"] == build_classify_system_prompt(variant)
    assert msgs[1]["content"] == classifier_input


def test_system_prompts_differ_between_variants():
    prompts = {build_classify_system_prompt(v) for v in _FUNCS}
    assert len(prompts) == 3
