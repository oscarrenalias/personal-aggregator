"""promptfoo Python prompt functions for the clusterer.classify eval.

Each function delegates the system prompt to the production
``build_classify_system_prompt`` so the eval tests the text production sends. The
user message is the logged ``classifier_input`` var, byte for byte.
"""

from __future__ import annotations

from aggregator_clusterer.classification import build_classify_system_prompt


def _build_messages(context: dict, variant: str) -> list[dict]:
    vars_ = context["vars"]
    return [
        {"role": "system", "content": build_classify_system_prompt(variant)},
        {"role": "user", "content": vars_["classifier_input"]},
    ]


def classify_v1(context: dict) -> list[dict]:
    return _build_messages(context, "v1")


def classify_v2(context: dict) -> list[dict]:
    return _build_messages(context, "v2")


def classify_v3(context: dict) -> list[dict]:
    return _build_messages(context, "v3")
