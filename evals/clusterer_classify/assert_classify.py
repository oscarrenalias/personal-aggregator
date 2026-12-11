"""promptfoo custom assertion for clusterer.classify evaluations.

Parses the model output with the production ``parse_classification_content``
and scores the effective outcome against the human gold label.

Outcome classes:
  correct      gold new + new thread, or gold set G + a thread in G
  wrong_split  G ∩ presented non-empty + new thread
  false_attach gold new + any thread
  wrong_thread gold G + a thread not in G
  parse_error  parser status not ``ok`` (or the parser raised)

When G ∩ presented is empty the correct answer is a new thread and the case is
tagged ``gold_not_presented`` (attaching to any thread is then a false_attach).
"""

from __future__ import annotations

import json
from typing import Any, Optional

from aggregator_clusterer.classification import parse_classification_content

OUTCOME_CLASSES = ("correct", "wrong_split", "false_attach", "wrong_thread", "parse_error")


def _as_id_list(value: Any) -> list[int]:
    """Normalise a promptfoo var into a list of ints.

    Accepts a list, a single int, a ``;``/``,``-separated string, or a JSON list string.
    """
    if value is None:
        return []
    if isinstance(value, bool):
        return []
    if isinstance(value, int):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return [int(v) for v in value]
    text = str(value).strip()
    if not text:
        return []
    if text.startswith("["):
        return [int(v) for v in json.loads(text)]
    return [int(p) for p in text.replace(",", ";").split(";") if p.strip()]


def _gold_set(gold: Any) -> set[int]:
    """Return the gold thread-id set; empty set means gold is ``new``."""
    if isinstance(gold, str) and gold.strip().lower() == "new":
        return set()
    return set(_as_id_list(gold))


def classify_outcome(
    output: Any, gold: Any, presented_ids: Any
) -> tuple[str, Optional[int], bool]:
    """Return (outcome_class, effective_thread_id, gold_not_presented)."""
    presented = set(_as_id_list(presented_ids))
    gold_ids = _gold_set(gold)
    gold_not_presented = bool(gold_ids) and not (gold_ids & presented)
    # Gold not presented: the right answer is a new thread.
    effective_gold = set() if gold_not_presented else gold_ids

    try:
        parsed = parse_classification_content(
            output if isinstance(output, str) else None, presented
        )
        if parsed.status != "ok":
            return "parse_error", None, gold_not_presented
        thread_id = parsed.result.thread_id
    except Exception:
        return "parse_error", None, gold_not_presented

    if not effective_gold:
        return ("correct" if thread_id is None else "false_attach"), thread_id, gold_not_presented
    if thread_id is None:
        return "wrong_split", None, gold_not_presented
    if thread_id in effective_gold:
        return "correct", thread_id, gold_not_presented
    return "wrong_thread", thread_id, gold_not_presented


def get_assert(output: str, context: dict) -> dict:
    """promptfoo GradingResult assertion; never raises."""
    try:
        ctx = context or {}
        vars_ = ctx.get("vars", {}) or {}
        # promptfoo passes the test case as context["test"]; render_tests.py puts
        # gold/presented_ids in its metadata, not in vars. Fall back to vars.
        meta = (ctx.get("test") or {}).get("metadata") or {}
        gold = meta["gold"] if "gold" in meta else vars_.get("gold")
        presented = (
            meta["presented_ids"] if "presented_ids" in meta else vars_.get("presented_ids")
        )
        outcome, thread_id, gnp = classify_outcome(output, gold, presented)
    except Exception as exc:  # malformed vars must not crash the eval
        outcome, thread_id, gnp = "parse_error", None, False
        reason = f"assertion error: {exc}"
    else:
        reason = (
            f"outcome={outcome} effective={'new' if thread_id is None else thread_id}"
            f"{' gold_not_presented' if gnp else ''}"
        )
    passed = outcome == "correct"
    named = {k: 0 for k in OUTCOME_CLASSES}
    named[outcome] = 1
    named["gold_not_presented"] = 1 if gnp else 0
    return {
        "pass": passed,
        "score": 1 if passed else 0,
        "reason": reason,
        "namedScores": named,
        "named_scores": named,
        "metadata": {
            "outcome": outcome,
            "effective_outcome": "new" if thread_id is None else thread_id,
            "gold_not_presented": gnp,
        },
    }
