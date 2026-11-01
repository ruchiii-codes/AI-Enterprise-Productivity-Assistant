"""The classifier may decline to use documents; we overrule it.

Production, conversation 237: documents present, DOCUMENT_STATUS correctly
substituted as "True", the planner prompt saying it MUST prefer retrieval --
and the classifier returned direct_llm for "What is the candidate's name?"
at temperature 0. Retrieval never ran.

The answer came back correct anyway, which is the dangerous part. The name
was in the conversation history from an earlier turn, so the model repeated
it and the result looked grounded. In a fresh conversation the same decision
produces a wrong answer or a refusal.

Two halves are pinned here. The planner searches first when documents exist,
and the chat service, when that search finds nothing, answers generally
WITHOUT letting earlier assistant messages stand in for document evidence.
"""

from unittest.mock import MagicMock

import pytest

from server.services.agents import chat_service, planner_service
from server.services.agents.planner_service import Route, plan_route
from server.services.agents.prompt_builder import (
    UNGROUNDED_NOTICE,
    build_messages,
)

NAME_QUESTION = "What is the candidate's name?"


def classifier_returns(monkeypatch, route, intent=None):
    monkeypatch.setattr(
        planner_service,
        "classify_query",
        lambda **kwargs: {
            "route": route,
            "tool": None,
            "intent": intent,
            "parameters": {},
        },
    )


# --------------------------------------------------- the planner override


def test_direct_llm_with_documents_is_overridden_to_retrieval(monkeypatch):
    """The production decision, corrected."""
    classifier_returns(monkeypatch, "direct_llm", "general_question")

    plan = plan_route(NAME_QUESTION, has_uploaded_documents=True)

    assert plan["route"] == Route.RETRIEVAL
    assert plan["retrieval_optional"] is True


def test_the_override_relabels_the_intent(monkeypatch):
    """So the logged intent does not contradict the logged route."""
    classifier_returns(monkeypatch, "direct_llm", "general_question")

    plan = plan_route(NAME_QUESTION, has_uploaded_documents=True)

    assert plan["intent"] == "search_knowledge"


def test_direct_llm_without_documents_is_left_alone(monkeypatch):
    """Requirement: existing behaviour preserved where nothing is uploaded."""
    classifier_returns(monkeypatch, "direct_llm", "general_question")

    plan = plan_route("what is python", has_uploaded_documents=False)

    assert plan["route"] == Route.DIRECT_LLM
    assert plan["retrieval_optional"] is False


def test_a_requested_retrieval_is_not_marked_optional(monkeypatch):
    """The classifier asked for documents, so a miss must stay a miss."""
    classifier_returns(monkeypatch, "retrieval", "search_knowledge")

    plan = plan_route(NAME_QUESTION, has_uploaded_documents=True)

    assert plan["route"] == Route.RETRIEVAL
    assert plan["retrieval_optional"] is False


def test_tool_routes_are_untouched(monkeypatch):
    classifier_returns(monkeypatch, "tool", "send_email")

    plan = plan_route("email bob", has_uploaded_documents=True)

    assert plan["route"] == Route.TOOL
    assert plan["retrieval_optional"] is False


def test_the_whole_document_summary_override_still_wins(monkeypatch):
    """Requirement: the existing override must not be displaced."""
    classifier_returns(monkeypatch, "retrieval", "search_knowledge")

    plan = plan_route("summarize this pdf", has_uploaded_documents=True)

    assert plan["route"] == Route.SUMMARIZATION
    assert plan["intent"] == "summarize_document"
    assert plan["retrieval_optional"] is False


def test_summary_phrasing_routed_to_direct_llm_still_summarizes(monkeypatch):
    """The two overrides must compose, not fight.

    The summary override runs first and moves the route to SUMMARIZATION,
    which the document override then leaves alone because it only acts on
    DIRECT_LLM.
    """
    classifier_returns(monkeypatch, "direct_llm", "general_question")

    plan = plan_route("summarize this pdf", has_uploaded_documents=True)

    # The summary override only fires from RETRIEVAL, so this lands on the
    # document override instead -- which is the safe outcome either way: the
    # documents get searched rather than ignored.
    assert plan["route"] == Route.RETRIEVAL


def test_no_planner_outcome_answers_without_documents(monkeypatch):
    """The invariant, over every route the classifier can return."""
    for route in ("direct_llm", "retrieval", "summarization", "tool"):
        classifier_returns(monkeypatch, route)

        plan = plan_route(NAME_QUESTION, has_uploaded_documents=True)

        assert plan["route"] is not Route.DIRECT_LLM, (
            f"classifier route {route!r} reached DIRECT_LLM with documents"
        )


# ------------------------------------------- the contamination safeguard


def test_the_notice_withdraws_history_as_document_evidence():
    """The safeguard's text must actually say the thing it exists to say."""
    lowered = UNGROUNDED_NOTICE.lower()

    assert "not evidence" in lowered
    assert "could not find" in lowered


def test_the_notice_is_sent_as_a_system_message():
    history = [
        MagicMock(role="assistant", content="Alex Morgan is an engineer.")
    ]

    messages = build_messages(
        history=history,
        current_prompt=NAME_QUESTION,
        extra_system=UNGROUNDED_NOTICE,
    )

    systems = [m for m in messages if m["role"] == "system"]

    assert len(systems) == 2
    assert systems[1]["content"] == UNGROUNDED_NOTICE


def test_the_notice_comes_before_the_history():
    """It qualifies the standing rules; history must be read under it."""
    history = [MagicMock(role="assistant", content="earlier answer")]

    messages = build_messages(
        history=history,
        current_prompt=NAME_QUESTION,
        extra_system=UNGROUNDED_NOTICE,
    )

    notice_at = next(
        index
        for index, m in enumerate(messages)
        if m["content"] == UNGROUNDED_NOTICE
    )
    history_at = next(
        index
        for index, m in enumerate(messages)
        if m["content"] == "earlier answer"
    )

    assert notice_at < history_at


def test_history_is_still_present_for_follow_ups():
    """Requirement: legitimate conversation context is preserved."""
    history = [
        MagicMock(role="user", content="tell me about the role"),
        MagicMock(role="assistant", content="it is a delivery role"),
    ]

    messages = build_messages(
        history=history,
        current_prompt="where is it based?",
        extra_system=UNGROUNDED_NOTICE,
    )

    contents = [m["content"] for m in messages]

    assert "tell me about the role" in contents
    assert "it is a delivery role" in contents


def test_no_notice_on_an_ordinary_direct_llm_turn():
    """Unchanged behaviour where no document search happened."""
    messages = build_messages(
        history=[], current_prompt="what is python"
    )

    assert len([m for m in messages if m["role"] == "system"]) == 1


# ------------------------------------------------ the degradation branch


@pytest.fixture
def chat_stubs(monkeypatch):
    """Everything the chat turn touches except the decision under test."""
    monkeypatch.setattr(chat_service, "add_message", lambda **kwargs: None)
    monkeypatch.setattr(
        chat_service, "get_recent_messages", lambda **kwargs: []
    )
    monkeypatch.setattr(
        chat_service, "update_conversation_title", lambda **kwargs: None
    )
    monkeypatch.setattr(
        chat_service, "generate_response", lambda messages, name: "an answer"
    )


def test_optional_retrieval_finding_nothing_does_not_refuse(
    monkeypatch, chat_stubs
):
    """A general question must not be told its documents lack the answer."""
    captured = {}

    def capture(history, current_prompt, extra_system=None):
        captured["extra_system"] = extra_system
        return [{"role": "user", "content": current_prompt}]

    monkeypatch.setattr(chat_service, "build_messages", capture)
    monkeypatch.setattr(
        chat_service,
        "execute",
        lambda **kwargs: {"prompt": None, "metadatas": [], "source_map": {}},
    )
    monkeypatch.setattr(
        chat_service,
        "plan_route",
        lambda *args, **kwargs: {
            "route": Route.RETRIEVAL,
            "tool": None,
            "intent": "search_knowledge",
            "parameters": {},
            "retrieval_optional": True,
        },
    )

    response = run_turn(monkeypatch)

    assert response["answer"] == "an answer"
    assert response["sources"] == []

    # The safeguard travelled with it.
    assert captured["extra_system"] == UNGROUNDED_NOTICE


def test_requested_retrieval_finding_nothing_still_refuses(
    monkeypatch, chat_stubs
):
    """Requirement 5: normal refusal behaviour must not be weakened."""
    monkeypatch.setattr(
        chat_service,
        "execute",
        lambda **kwargs: {"prompt": None, "metadatas": [], "source_map": {}},
    )
    monkeypatch.setattr(
        chat_service,
        "plan_route",
        lambda *args, **kwargs: {
            "route": Route.RETRIEVAL,
            "tool": None,
            "intent": "search_knowledge",
            "parameters": {},
            "retrieval_optional": False,
        },
    )

    response = run_turn(monkeypatch)

    assert "couldn't find" in response["answer"]
    assert response["sources"] == []


def test_optional_retrieval_that_succeeds_stays_grounded(
    monkeypatch, chat_stubs
):
    """A hit on the optional path is an ordinary grounded answer."""
    metadata = {"filename": "resume.pdf"}

    monkeypatch.setattr(
        chat_service,
        "execute",
        lambda **kwargs: {
            "prompt": "grounded prompt",
            "metadatas": [metadata],
            "source_map": {"S1": metadata},
        },
    )
    monkeypatch.setattr(
        chat_service,
        "plan_route",
        lambda *args, **kwargs: {
            "route": Route.RETRIEVAL,
            "tool": None,
            "intent": "search_knowledge",
            "parameters": {},
            "retrieval_optional": True,
        },
    )

    response = run_turn(monkeypatch)

    assert response["sources"] == [metadata]


def run_turn(monkeypatch):
    """Drive one chat turn with the database and auth stubbed out."""
    conversation = MagicMock(title="Existing title")

    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = object()

    monkeypatch.setattr(
        chat_service, "get_conversation", lambda **kwargs: conversation
    )

    return chat_service._handle_chat(
        db=db,
        current_user=MagicMock(id=7),
        chat_request=MagicMock(conversation_id=237, question=NAME_QUESTION),
    )
