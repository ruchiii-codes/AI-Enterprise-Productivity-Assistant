"""A planner failure must never silently bypass RAG.

Observed in production: the classifier returned HTTP 200 with empty content,
`json.loads("")` raised `Expecting value: line 1 column 1 (char 0)`, and
plan_route fell back to DIRECT_LLM. Retrieval never ran. The model answered
from its own knowledge while two uploaded documents sat unread -- HTTP 200,
9.0s, plausible prose, no sources, and nothing anywhere to tell the user
their documents had been ignored.

Empty content is intermittent, so this presented as an assistant that
occasionally forgot what it had been given. These tests pin the two halves of
the repair: the planner reports empty content as its own named error, and the
fallback route depends on whether documents are present.
"""

import json
from unittest.mock import MagicMock

import pytest

from server.services.agents import planner_service
from server.services.agents.planner_service import Route, plan_route
from server.services.providers import llm_service
from server.services.providers.llm_service import (
    EmptyPlannerResponse,
    classify_query,
)


def reply(content):
    """An OpenRouter response whose message carries `content`."""
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = content

    return response


@pytest.fixture
def planner_returns(monkeypatch):
    """Drive classify_query's API call without touching the network."""

    def set_content(content):
        monkeypatch.setattr(
            llm_service.client.chat.completions,
            "create",
            lambda **kwargs: reply(content),
        )

    return set_content


# ------------------------------------------------- empty planner content


def test_none_content_raises_the_named_error(planner_returns):
    """`.strip()` on None used to raise AttributeError instead."""
    planner_returns(None)

    with pytest.raises(EmptyPlannerResponse):
        classify_query("a question")


def test_empty_string_raises_the_named_error(planner_returns):
    """json.loads("") used to raise an opaque JSONDecodeError."""
    planner_returns("")

    with pytest.raises(EmptyPlannerResponse):
        classify_query("a question")


def test_whitespace_only_content_raises_the_named_error(planner_returns):
    planner_returns("   \n  ")

    with pytest.raises(EmptyPlannerResponse):
        classify_query("a question")


def test_malformed_json_still_raises(planner_returns):
    """Not empty, just not JSON. A different failure, still a failure."""
    planner_returns("I think you want the retrieval route!")

    with pytest.raises(json.JSONDecodeError):
        classify_query("a question")


def test_valid_json_is_parsed(planner_returns):
    # `tool` must be the string "none", not null -- the validator rejects
    # null outright.
    planner_returns(
        '{"route": "retrieval", "tool": "none", '
        '"intent": "search_knowledge", "parameters": {}}'
    )

    result = classify_query("a question", has_uploaded_documents=True)

    assert result["route"] == "retrieval"


def test_the_planner_call_is_bounded(monkeypatch, planner_returns):
    """Unbounded, it could spend its whole budget reasoning and return ''."""
    captured = {}

    def capture(**kwargs):
        captured.update(kwargs)
        return reply(
            '{"route": "direct_llm", "tool": "none", '
            '"intent": null, "parameters": {}}'
        )

    monkeypatch.setattr(
        llm_service.client.chat.completions, "create", capture
    )

    classify_query("a question")

    assert captured["max_tokens"] == llm_service.PLANNER_MAX_TOKENS
    assert captured["max_tokens"] <= llm_service.LLM_MAX_TOKENS


# ---------------------------------------------------- fallback routing


def fail_classification(monkeypatch, error):
    monkeypatch.setattr(
        planner_service,
        "classify_query",
        MagicMock(side_effect=error),
    )


@pytest.mark.parametrize(
    "error",
    [
        EmptyPlannerResponse("no content"),
        json.JSONDecodeError("Expecting value", "", 0),
        AttributeError("'NoneType' object has no attribute 'strip'"),
        RuntimeError("something else entirely"),
    ],
)
def test_documents_present_falls_back_to_retrieval(monkeypatch, error):
    """The production bug, for every way the planner can fail."""
    fail_classification(monkeypatch, error)

    plan = plan_route("whose resume is this", has_uploaded_documents=True)

    assert plan["route"] == Route.RETRIEVAL


@pytest.mark.parametrize(
    "error",
    [
        EmptyPlannerResponse("no content"),
        json.JSONDecodeError("Expecting value", "", 0),
        RuntimeError("something else entirely"),
    ],
)
def test_no_documents_still_falls_back_to_direct_llm(monkeypatch, error):
    """Unchanged where there is nothing to retrieve from."""
    fail_classification(monkeypatch, error)

    plan = plan_route("what is python", has_uploaded_documents=False)

    assert plan["route"] == Route.DIRECT_LLM


def test_a_planner_failure_cannot_bypass_rag(monkeypatch):
    """The invariant, stated directly.

    If documents exist, no planner failure may produce a route that answers
    without consulting them.
    """
    for error in (
        EmptyPlannerResponse("no content"),
        json.JSONDecodeError("Expecting value", "", 0),
        AttributeError("strip"),
        TypeError("unexpected"),
        RuntimeError("boom"),
    ):
        fail_classification(monkeypatch, error)

        plan = plan_route("a question", has_uploaded_documents=True)

        assert plan["route"] is not Route.DIRECT_LLM, (
            f"{type(error).__name__} bypassed retrieval"
        )


def test_the_retrieval_fallback_carries_a_matching_intent(monkeypatch):
    """So the logged intent does not contradict the logged route."""
    fail_classification(monkeypatch, EmptyPlannerResponse("no content"))

    plan = plan_route("a question", has_uploaded_documents=True)

    assert plan["intent"] == "search_knowledge"
    assert plan["tool"] is None
    assert plan["parameters"] == {}


def test_direct_llm_fallback_carries_no_intent(monkeypatch):
    fail_classification(monkeypatch, EmptyPlannerResponse("no content"))

    plan = plan_route("a question", has_uploaded_documents=False)

    assert plan["intent"] is None


def test_the_fallback_is_logged_with_the_route_it_chose(
    monkeypatch, caplog
):
    """This line is the only signal that a turn skipped the classifier."""
    fail_classification(monkeypatch, EmptyPlannerResponse("no content"))

    with caplog.at_level("ERROR"):
        plan_route("a question", has_uploaded_documents=True)

    assert "retrieval" in caplog.text
    assert "Intelligent routing failed" in caplog.text


# ------------------------------------------------------- the real seam


def test_empty_planner_content_reaches_retrieval_end_to_end(planner_returns):
    """The production incident, reproduced through both layers.

    Every other fallback test mocks classify_query and asserts what
    plan_route does with the exception. This one lets the real function
    receive the real empty reply from the API, raise its own error, and be
    caught by the real handler -- so the seam between them is covered, not
    just the two sides of it.

    OpenRouter returned 200 with no content; json.loads("") raised; the
    planner fell back to DIRECT_LLM; retrieval never ran; and the model
    answered from its own knowledge while two uploaded documents sat unread.
    """
    planner_returns("")

    plan = plan_route(
        "What is the candidate's blood type?",
        has_uploaded_documents=True,
    )

    assert plan["route"] == Route.RETRIEVAL
    assert plan["intent"] == "search_knowledge"


def test_empty_planner_content_without_documents_stays_direct(
    planner_returns,
):
    """Same seam, nothing to retrieve from."""
    planner_returns("")

    plan = plan_route("what is python", has_uploaded_documents=False)

    assert plan["route"] == Route.DIRECT_LLM


def test_none_planner_content_reaches_retrieval_end_to_end(planner_returns):
    """The AttributeError variant of the same fault."""
    planner_returns(None)

    plan = plan_route("whose resume is this", has_uploaded_documents=True)

    assert plan["route"] == Route.RETRIEVAL


# --------------------------------------------- unknown route from classifier


def test_unknown_route_with_documents_falls_back_to_retrieval(monkeypatch):
    """The success path's own route to DIRECT_LLM.

    Unreachable while classify_query validates routes, but it is the one
    branch that does not pass through the exception handler, so it is pinned
    rather than trusted.
    """
    monkeypatch.setattr(
        planner_service,
        "classify_query",
        lambda **kwargs: {
            "route": "something_new",
            "tool": None,
            "intent": None,
            "parameters": {},
        },
    )

    plan = plan_route("a question", has_uploaded_documents=True)

    assert plan["route"] == Route.RETRIEVAL


def test_unknown_route_without_documents_stays_direct(monkeypatch):
    monkeypatch.setattr(
        planner_service,
        "classify_query",
        lambda **kwargs: {
            "route": "something_new",
            "tool": None,
            "intent": None,
            "parameters": {},
        },
    )

    plan = plan_route("a question", has_uploaded_documents=False)

    assert plan["route"] == Route.DIRECT_LLM


# ------------------------------------------------- successful routing

def test_successful_classification_is_unaffected(monkeypatch):
    """The fallback must not shadow a working planner."""
    monkeypatch.setattr(
        planner_service,
        "classify_query",
        lambda **kwargs: {
            "route": "direct_llm",
            "tool": None,
            "intent": None,
            "parameters": {},
        },
    )

    plan = plan_route("what is python", has_uploaded_documents=True)

    # Documents present, but the classifier succeeded and chose direct_llm.
    # That is its decision to make; only FAILURE triggers the fallback.
    assert plan["route"] == Route.DIRECT_LLM
