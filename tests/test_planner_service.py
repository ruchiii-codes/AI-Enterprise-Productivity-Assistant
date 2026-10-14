"""plan_route's whole-document summary override.

classify_query is replaced in every test, so nothing here reaches a model or
a network. The classifier's own decisions are taken as given -- the override
on top of them is what is under test.
"""

import pytest

from server.services.agents import planner_service
from server.services.agents.planner_service import Route, plan_route

PROMOTABLE = "Give me an overall summary of this pdf."


@pytest.fixture
def classifier(monkeypatch):
    """Pin the classifier to one decision, as if the LLM had returned it."""

    def use(route, tool="none", intent="search_knowledge", parameters=None):
        def fake(query, history=None, has_uploaded_documents=False):
            return {
                "route": route,
                "tool": tool,
                "intent": intent,
                "parameters": {} if parameters is None else parameters,
            }

        monkeypatch.setattr(planner_service, "classify_query", fake)

    return use


def test_an_explicit_whole_pdf_summary_is_promoted_to_summarization(classifier):
    classifier("retrieval")

    assert plan_route(PROMOTABLE)["route"] is Route.SUMMARIZATION


def test_an_ordinary_question_about_the_pdf_still_retrieves(classifier):
    """The regression this override must not cause.

    "the pdf" alone is not a summary request; answering it from three
    retrieved chunks is correct, and a whole-document summary would not be.
    """
    classifier("retrieval")

    plan = plan_route("What does the pdf say about Python?")

    assert plan["route"] is Route.RETRIEVAL
    assert plan["intent"] == "search_knowledge"


@pytest.mark.parametrize(
    "question",
    [
        "summarize this pdf",
        "Summarise the entire pdf",
        "SUMMARIZE THIS PDF",
        "overall summary of this pdf",
        "Could you summarize the pdf for me?",
    ],
)
def test_the_supported_spellings_are_all_promoted(classifier, question):
    classifier("retrieval")

    assert plan_route(question)["route"] is Route.SUMMARIZATION


def test_a_summary_request_without_a_document_phrase_still_retrieves(classifier):
    classifier("retrieval")

    assert plan_route("summarize my notes")["route"] is Route.RETRIEVAL


def test_a_document_phrase_without_a_summary_verb_still_retrieves(classifier):
    """Proves the verb half of the condition carries weight."""
    classifier("retrieval")

    assert plan_route("what is in this pdf")["route"] is Route.RETRIEVAL


def test_the_tool_route_is_left_alone(classifier):
    """A chained request mentioning a pdf summary is still a Gmail call."""
    classifier("tool", tool="gmail", intent="send_email")

    plan = plan_route("Email me a summary of this pdf")

    assert plan["route"] is Route.TOOL
    assert plan["tool"] == "gmail"
    assert plan["intent"] == "send_email"


def test_the_direct_llm_route_is_left_alone(classifier):
    classifier("direct_llm", intent="general_question")

    assert plan_route(PROMOTABLE)["route"] is Route.DIRECT_LLM


def test_an_already_summarization_route_is_unchanged(classifier):
    classifier("summarization", intent="summarize_resume")

    plan = plan_route(PROMOTABLE)

    assert plan["route"] is Route.SUMMARIZATION

    # Not rewritten: the override did not fire, so the classifier's own
    # intent stands.
    assert plan["intent"] == "summarize_resume"


def test_a_classifier_failure_still_falls_back_to_direct_llm(monkeypatch):
    """The override must not escape the try block."""

    def explode(query, history=None, has_uploaded_documents=False):
        raise RuntimeError("classifier unavailable")

    monkeypatch.setattr(planner_service, "classify_query", explode)

    plan = plan_route(PROMOTABLE)

    assert plan["route"] is Route.DIRECT_LLM
    assert plan["intent"] is None


def test_the_promoted_plan_keeps_the_rest_of_the_decision(classifier):
    classifier("retrieval", tool="none", parameters={"k": "v"})

    plan = plan_route(PROMOTABLE)

    assert plan["route"] is Route.SUMMARIZATION
    assert plan["tool"] == "none"
    assert plan["parameters"] == {"k": "v"}

    # Rewritten so the planner log cannot read route=summarization alongside
    # the classifier's retrieval intent.
    assert plan["intent"] == "summarize_document"


def test_a_topic_summary_naming_the_pdf_is_promoted_too(classifier):
    """An accepted limitation, pinned so it stays a decision.

    "summarize what the pdf says about X" asks for a topic summary, but the
    gate in summarization_service matches on the phrase alone and will send
    it to summarize_latest_pdf. Narrowing the override's phrase list would
    make it disagree with that gate, which is the worse trade.
    """
    classifier("retrieval")

    plan = plan_route("Summarize what the pdf says about Python")

    assert plan["route"] is Route.SUMMARIZATION
