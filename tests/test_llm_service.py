"""generate_response always returns a string.

The SDK types message.content as Optional[str], and gpt-oss-20b returns its
reasoning in a separate field -- so a reply can arrive with content null while
every caller here treats the result as a string and calls .strip() or
.splitlines() on it. The client is stubbed, so nothing reaches OpenRouter.
"""

import logging
from types import SimpleNamespace

import pytest

from server.services.agents.orchestrator_service import execute
from server.services.agents.planner_service import Route
from server.services.providers import llm_service
from server.services.providers.llm_service import generate_response


@pytest.fixture
def reply(monkeypatch):
    """Stub the OpenRouter client with one fixed completion.

    Returns the list of calls made, so a test can assert on what was sent.
    """

    def use(content):
        calls = []

        def create(**kwargs):
            calls.append(kwargs)

            return SimpleNamespace(
                choices=[
                    SimpleNamespace(message=SimpleNamespace(content=content))
                ]
            )

        monkeypatch.setattr(
            llm_service,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=create)
                )
            ),
        )

        return calls

    return use


def test_a_null_reply_becomes_an_empty_string(reply):
    """The crash this fixes: callers immediately call .strip() on the result."""
    reply(None)

    assert generate_response("anything") == ""


def test_an_empty_reply_stays_an_empty_string(reply):
    reply("")

    assert generate_response("anything") == ""


def test_a_normal_reply_is_returned_unchanged(reply):
    reply("  the answer  ")

    # Not stripped or otherwise coerced -- callers that want that do it
    # themselves, and changing it here would alter every existing result.
    assert generate_response("anything") == "  the answer  "


def test_a_null_reply_is_logged_with_the_call_name(reply, caplog):
    reply(None)

    with caplog.at_level(logging.WARNING, logger=llm_service.__name__):
        generate_response("anything", name="answer")

    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]

    assert len(warnings) == 1
    assert "answer" in warnings[0].getMessage()


def test_a_normal_reply_logs_no_warning(reply, caplog):
    reply("the answer")

    with caplog.at_level(logging.WARNING, logger=llm_service.__name__):
        generate_response("anything", name="answer")

    assert [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
    ] == []


def test_the_warning_carries_no_prompt_or_reply_content(reply, caplog):
    """The prompt holds document and conversation text; it must not be logged.

    These lines reach Elastic Beanstalk and on to CloudWatch, where a user's
    document would outlive the request.
    """
    reply(None)

    secret = "CONFIDENTIAL quarterly salary figures"

    with caplog.at_level(logging.WARNING, logger=llm_service.__name__):
        generate_response(secret, name="answer")

    for record in caplog.records:
        assert secret not in record.getMessage()


def test_a_string_prompt_is_still_wrapped_into_one_user_message(reply):
    calls = reply("the answer")

    generate_response("just a string")

    assert calls[0]["messages"] == [
        {"role": "user", "content": "just a string"}
    ]


def test_an_empty_summary_reaches_the_no_information_message(monkeypatch):
    """Pins the orchestrator change.

    generate_response now coerces a null reply to "", so the orchestrator can
    no longer test `is None`: an empty summary would otherwise be handed to the
    user as a blank answer rather than this message.
    """
    monkeypatch.setattr(
        "server.services.agents.orchestrator_service.summarize",
        lambda question, user_id=None, conversation_id=None: "",
    )

    result = execute(
        plan={
            "route": Route.SUMMARIZATION,
            "tool": "none",
            "intent": "summarize_document",
            "parameters": {},
        },
        question="summarize this pdf",
    )

    assert result == {
        "answer": "No relevant information found.",
        "sources": [],
    }
