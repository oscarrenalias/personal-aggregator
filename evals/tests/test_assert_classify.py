"""Tests for evals/clusterer_classify/assert_classify.py."""

import json

import pytest

from clusterer_classify import assert_classify as ac


def _out(label, thread_id=None):
    return json.dumps({"label": label, "thread_id": thread_id, "confidence": 0.9,
                       "new_facts": [], "reason": "r"})


def _run(output, gold, presented):
    return ac.get_assert(output, {"vars": {"gold": gold, "presented_ids": presented}})


def _outcome(res):
    return res["metadata"]["outcome"]


def test_correct_new():
    r = _run(_out("new_thread"), "new", [1, 2])
    assert r["pass"] and _outcome(r) == "correct"
    assert r["metadata"]["effective_outcome"] == "new"
    assert r["named_scores"]["correct"] == 1


def test_correct_attach_in_gold_set():
    r = _run(_out("same_thread_new_fact", 43), "42;43", [42, 43])
    assert r["pass"] and _outcome(r) == "correct"
    assert r["metadata"]["effective_outcome"] == 43


def test_wrong_split_requirement_scenario():
    r = _run(_out("new_thread"), "42", [42, 7])
    assert not r["pass"] and _outcome(r) == "wrong_split"
    assert r["metadata"]["gold_not_presented"] is False


def test_false_attach():
    r = _run(_out("same_thread_new_fact", 7), "new", [7])
    assert not r["pass"] and _outcome(r) == "false_attach"
    assert r["metadata"]["effective_outcome"] == 7


def test_wrong_thread():
    r = _run(_out("same_thread_new_fact", 7), "42", [42, 7])
    assert not r["pass"] and _outcome(r) == "wrong_thread"


def test_parse_error_invalid_json():
    r = _run("not json", "new", [1])
    assert not r["pass"] and _outcome(r) == "parse_error"


def test_parse_error_non_integer_thread_id():
    r = _run(_out("same_thread_new_fact", "abc"), "42", [42])
    assert not r["pass"] and _outcome(r) == "parse_error"


def test_never_raises_on_bad_inputs():
    r = ac.get_assert(None, {"vars": {}})
    assert _outcome(r) == "parse_error"
    r = ac.get_assert("{}", {})
    assert _outcome(r) == "parse_error"


def test_gold_not_presented_correct_new():
    r = _run(_out("new_thread"), "99", [1, 2])
    assert r["pass"] and _outcome(r) == "correct"
    assert r["metadata"]["gold_not_presented"] is True


def test_gold_not_presented_false_attach():
    r = _run(_out("same_thread_new_fact", 1), "99", [1, 2])
    assert not r["pass"] and _outcome(r) == "false_attach"
    assert r["metadata"]["gold_not_presented"] is True


def test_presented_ids_as_string_and_list_gold():
    r = _run(_out("same_thread_new_fact", 42), [42], "[42, 7]")
    assert r["pass"]


@pytest.mark.parametrize("label", ["same_thread_new_fact", "related_new_thread"])
def test_labels_other_than_new_thread(label):
    r = _run(_out(label, 5), "new", [5])
    assert _outcome(r) == ("false_attach" if label == "same_thread_new_fact" else "correct")


def test_promptfoo_context_shape_reads_test_metadata():
    """promptfoo passes gold/presented_ids via context['test']['metadata'], not vars."""
    from clusterer_classify import render_tests as rt

    dataset = {101: {"classifier_input": "x", "presented_ids": [11, 12, 13],
                     "strata": [], "created_thread": False, "result_thread_id": 11}}
    labels = {101: {"gold": "11", "labeled_by": "human"}}
    cases, _ = rt.build_test_cases(dataset, labels)
    case = cases[0]
    assert "gold" not in case["vars"]
    context = {"vars": dict(case["vars"]), "test": case, "prompt": "p"}
    res = ac.get_assert(_out("same_thread_new_fact", 11), context)
    assert res["metadata"]["outcome"] == "correct"
    assert res["metadata"]["effective_outcome"] == 11
    assert res["reason"].startswith("outcome=correct effective=11")
