"""Integrations, chained and disconnected, and what a push event counts as.

Three failures from the seventh round of production testing.

BUG-09. "Find my recent GitHub activity and email me a summary of it" was
answered with general instructions on how to use the GitHub API, by an
assistant holding live GitHub and Gmail connections. The chained workflow
existed in the orchestrator and was never reached: it sits inside the TOOL
branch, and the classifier -- whose schema holds one tool and one intent --
could not represent a request naming two integrations, so it routed the turn
somewhere else. With a document uploaded, the documents override then turned
that into a search, which found nothing about GitHub and answered generally.

BUG-10. A disconnected GitHub raised a bare ValueError, which the
orchestrator guard caught as an unexpected fault and reported as "Unable to
complete that request right now. Please try again." Trying again cannot
reconnect an integration, and nothing in that sentence says what went wrong.

BUG-11. Push events reported "Pushed 0 commit(s)" against real pushes. The
count came from len(payload["commits"]), and that array is a capped sample
the Events API often returns empty; the push's actual commit count is
payload["size"].

No network and no mail. Every integration boundary here is a recorded fake,
and the send test asserts on what the fake was called with rather than on
anything the model said about it.
"""

import pytest
from fastapi import HTTPException

from server.services.agents import chat_service, orchestrator_service
from server.services.agents.orchestrator_service import execute
from server.services.agents.planner_service import (
    Route,
    is_github_email_request,
    plan_route,
)
from server.services.integrations.errors import IntegrationNotConnected
from server.services.integrations.github.github_tool import (
    _push_commit_count,
    github_get_recent_activity,
)

REQUEST = "Find my recent GitHub activity and email me a summary of it."


# ======================================================== BUG-11: counting


def test_the_reported_push_is_not_reported_as_zero():
    """An empty commits array beside a real size. The reported failure."""
    assert _push_commit_count({"size": 3, "commits": []}) == 3


def test_size_is_preferred_over_the_commits_sample():
    """The array is capped at 20; size is the push's real count."""
    assert _push_commit_count({"size": 47, "commits": [{}] * 20}) == 47


def test_a_missing_size_falls_back_to_the_array():
    assert _push_commit_count({"commits": [{}, {}]}) == 2


def test_an_empty_payload_counts_nothing():
    assert _push_commit_count({}) == 0


def test_a_push_of_no_commits_is_reported_as_zero():
    """A forced update to an existing ref. Zero is the correct answer."""
    assert _push_commit_count({"size": 0, "commits": []}) == 0


def test_a_null_commits_array_does_not_raise():
    assert _push_commit_count({"commits": None}) == 0


def test_a_non_integer_size_falls_back_rather_than_trusting_it():
    assert _push_commit_count({"size": "3", "commits": [{}, {}]}) == 2


def test_a_negative_size_is_not_trusted():
    assert _push_commit_count({"size": -1, "commits": [{}]}) == 1


@pytest.fixture
def activity(monkeypatch):
    """github_get_recent_activity over canned events."""

    def run(events):
        monkeypatch.setattr(
            "server.services.integrations.github.github_tool."
            "get_recent_activity",
            lambda user_id, max_results: events,
        )

        return github_get_recent_activity(user_id=7)

    return run


def push(size, commits, repo="alex/AI-Video-Assistant", when="2026-12-13"):
    return {
        "type": "PushEvent",
        "repo": {"name": repo},
        "created_at": when,
        "payload": {"size": size, "commits": commits},
    }


def test_the_summary_reports_the_real_commit_count(activity):
    """The AI-Video-Assistant case, end to end through the formatter."""
    summary = activity([push(size=3, commits=[])])

    assert "Pushed 3 commits" in summary
    assert "0 commit" not in summary
    assert "AI-Video-Assistant" in summary


def test_one_commit_reads_as_singular(activity):
    assert "Pushed 1 commit in" in activity([push(size=1, commits=[{}])])


def test_several_push_events_are_counted_separately(activity):
    """A push event is one event however many commits it carried.

    Three pushes of 2, 5 and 1 are three lines, not one line of eight.
    """
    summary = activity(
        [
            push(size=2, commits=[]),
            push(size=5, commits=[]),
            push(size=1, commits=[]),
        ]
    )

    assert summary.count("- Pushed") == 3
    assert "Pushed 2 commits" in summary
    assert "Pushed 5 commits" in summary
    assert "Pushed 1 commit in" in summary


def test_other_event_types_are_unaffected(activity):
    """The change must touch pushes and nothing else."""
    summary = activity(
        [
            {
                "type": "WatchEvent",
                "repo": {"name": "alex/WorkMind"},
                "created_at": "2026-12-12",
                "payload": {},
            }
        ]
    )

    assert "Starred repository" in summary


def test_no_activity_still_says_so(activity):
    assert activity([]) == "No recent GitHub activity found."


# ================================================ BUG-09: two integrations


@pytest.mark.parametrize(
    "question",
    [
        REQUEST,
        "find my recent github activity and email it to me",
        "send me an email with my latest github activity",
        "mail me a summary of my most recent activity on github",
        "email a summary of my github activity",
    ],
)
def test_a_two_integration_request_is_recognised(question):
    assert is_github_email_request(question) is True


@pytest.mark.parametrize(
    "question",
    [
        "what is my recent github activity",
        "email me a summary of my resume",
        "send an email to my manager",
        "what projects are on my github",
        "summarize this pdf",
    ],
)
def test_a_single_integration_request_is_left_to_the_classifier(question):
    assert is_github_email_request(question) is False


@pytest.fixture
def classifier(monkeypatch):
    """Pin what the LLM classifier returns for a turn."""

    def returns(route, tool=None, intent=None):
        monkeypatch.setattr(
            "server.services.agents.planner_service.classify_query",
            lambda **kwargs: {
                "route": route,
                "tool": tool,
                "intent": intent,
                "parameters": {},
            },
        )

    return returns


def test_the_request_routes_to_tool_whatever_the_classifier_said(classifier):
    """The reported failure: the classifier declined to pick a tool."""
    classifier("direct_llm", intent="general_question")

    plan = plan_route(REQUEST, has_uploaded_documents=False)

    assert plan["route"] == Route.TOOL
    assert plan["tool"] == "github"


def test_the_override_wins_over_the_documents_override(classifier):
    """The production shape: a resume uploaded, so direct_llm became search.

    That is how a GitHub request came to be answered from general knowledge --
    it was sent to document retrieval, found nothing, and answered anyway.
    """
    classifier("direct_llm", intent="general_question")

    plan = plan_route(REQUEST, has_uploaded_documents=True)

    assert plan["route"] == Route.TOOL
    assert plan["retrieval_optional"] is False


def test_the_override_also_corrects_a_retrieval_decision(classifier):
    classifier("retrieval", intent="search_knowledge")

    assert plan_route(REQUEST, has_uploaded_documents=True)["route"] == (
        Route.TOOL
    )


def test_the_plan_carries_an_intent_the_orchestrator_accepts(classifier):
    """The TOOL branch rejects a plan missing either field."""
    classifier("direct_llm")

    plan = plan_route(REQUEST, has_uploaded_documents=False)

    assert plan["tool"]
    assert plan["intent"]


def test_an_ordinary_github_question_is_not_hijacked(classifier):
    """A single-integration request must still route as the classifier said."""
    classifier("tool", tool="github", intent="recent_activity")

    plan = plan_route(
        "what is my recent github activity", has_uploaded_documents=False
    )

    assert plan["route"] == Route.TOOL
    assert plan["intent"] == "recent_activity"


@pytest.fixture
def integrations(monkeypatch):
    """Recorded fakes for both integrations. Nothing leaves the process."""
    calls = {"activity": [], "sent": [], "profile": []}

    def fake_activity(user_id, max_results=20):
        calls["activity"].append({"user_id": user_id})
        return "## Recent GitHub Activity\n\n- Pushed 3 commits in `repo`"

    def fake_profile(user_id):
        calls["profile"].append({"user_id": user_id})
        return {"email": "alex@example.com"}

    def fake_send(user_id, to, subject, body):
        calls["sent"].append(
            {
                "user_id": user_id,
                "to": to,
                "subject": subject,
                "body": body,
            }
        )
        return {"success": True, "to": to, "subject": subject}

    monkeypatch.setattr(
        orchestrator_service, "github_get_recent_activity", fake_activity
    )
    monkeypatch.setattr(orchestrator_service, "gmail_get_profile", fake_profile)
    monkeypatch.setattr(orchestrator_service, "gmail_send_email", fake_send)
    monkeypatch.setattr(
        orchestrator_service,
        "generate_response",
        lambda prompt: "Three commits were pushed this week.",
    )

    return calls


def chained_plan():
    return {
        "route": Route.TOOL,
        "tool": "github",
        "intent": "github_activity_email",
        "parameters": {},
    }


def test_both_integrations_are_actually_invoked(integrations):
    """Not a claim of success in prose -- the recorded calls themselves."""
    execute(plan=chained_plan(), question=REQUEST, user_id=7)

    assert len(integrations["activity"]) == 1
    assert len(integrations["sent"]) == 1


def test_the_email_carries_the_summary_of_the_retrieved_activity(
    integrations,
):
    """The GitHub result must reach the send, not be fetched and dropped."""
    execute(plan=chained_plan(), question=REQUEST, user_id=7)

    sent = integrations["sent"][0]

    assert sent["body"] == "Three commits were pushed this week."
    assert sent["subject"] == "GitHub Activity Summary"


def test_the_email_goes_to_the_connected_account(integrations):
    execute(plan=chained_plan(), question=REQUEST, user_id=7)

    assert integrations["sent"][0]["to"] == "alex@example.com"


def test_both_integrations_act_for_the_authenticated_user(integrations):
    """A user id from the token, carried through both calls."""
    execute(plan=chained_plan(), question=REQUEST, user_id=7)

    assert integrations["activity"][0]["user_id"] == 7
    assert integrations["sent"][0]["user_id"] == 7


def test_success_is_confirmed_only_after_the_send(integrations):
    answer = execute(plan=chained_plan(), question=REQUEST, user_id=7)

    assert "emailed successfully" in answer["answer"]
    assert "alex@example.com" in answer["answer"]


def test_a_failed_send_is_not_reported_as_success(monkeypatch, integrations):
    """The confirmation must describe what happened, not what was planned."""

    def refuses(**kwargs):
        raise RuntimeError("Gmail API rejected the message")

    monkeypatch.setattr(orchestrator_service, "gmail_send_email", refuses)

    with pytest.raises(RuntimeError):
        execute(plan=chained_plan(), question=REQUEST, user_id=7)


def test_nothing_is_sent_when_no_gmail_address_is_known(
    monkeypatch, integrations
):
    monkeypatch.setattr(
        orchestrator_service, "gmail_get_profile", lambda user_id: {}
    )

    with pytest.raises(ValueError):
        execute(plan=chained_plan(), question=REQUEST, user_id=7)

    assert integrations["sent"] == []


def test_a_github_only_request_sends_no_email(monkeypatch, integrations):
    """Each integration must still work alone."""
    monkeypatch.setattr(
        "server.services.tools.tool_dispatcher.dispatch_tool",
        lambda **kwargs: "## Recent GitHub Activity\n\n- Pushed 3 commits",
    )

    result = execute(
        plan={
            "route": Route.TOOL,
            "tool": "github",
            "intent": "recent_activity",
            "parameters": {},
        },
        question="what is my recent github activity",
        user_id=7,
    )

    assert integrations["sent"] == []
    assert "Pushed 3 commits" in result["answer"]


def test_a_gmail_only_request_touches_no_github(monkeypatch, integrations):
    monkeypatch.setattr(
        "server.services.tools.tool_dispatcher.dispatch_tool",
        lambda **kwargs: "You have 3 unread emails.",
    )

    result = execute(
        plan={
            "route": Route.TOOL,
            "tool": "gmail",
            "intent": "list_messages",
            "parameters": {},
        },
        question="what is in my inbox",
        user_id=7,
    )

    assert integrations["activity"] == []
    assert result["answer"] == "You have 3 unread emails."


# ============================================= BUG-10: disconnected state


def test_a_disconnected_github_raises_its_own_type(monkeypatch):
    """Not a bare ValueError the generic handler cannot recognise."""

    class NoConnection:
        def query(self, *args):
            return self

        def filter(self, *args):
            return self

        def first(self):
            return None

        def close(self):
            pass

    monkeypatch.setattr(
        "server.services.integrations.github.github_service.SessionLocal",
        lambda: NoConnection(),
    )

    from server.services.integrations.github.github_service import (
        get_github_headers,
    )

    with pytest.raises(IntegrationNotConnected) as raised:
        get_github_headers(user_id=7)

    assert raised.value.provider == "GitHub"


def test_the_message_names_the_integration_and_says_to_reconnect():
    detail = IntegrationNotConnected("GitHub").detail

    assert "GitHub is not connected" in detail
    assert "reconnect GitHub" in detail


@pytest.mark.parametrize("provider", ["GitHub", "Gmail", "Google Calendar"])
def test_every_integration_reports_the_same_way(provider):
    assert provider in IntegrationNotConnected(provider).detail


def test_a_disconnected_integration_is_not_a_generic_processing_error(
    monkeypatch,
):
    """The reported failure: a 503 telling the user to try again.

    Driven through the real chat turn, so this pins the handler rather than
    the exception class.
    """
    from unittest.mock import MagicMock

    monkeypatch.setattr(chat_service, "add_message", lambda **kw: None)
    monkeypatch.setattr(
        chat_service, "get_recent_messages", lambda **kw: []
    )
    monkeypatch.setattr(
        chat_service,
        "get_conversation",
        lambda **kw: MagicMock(title="Existing title"),
    )
    monkeypatch.setattr(
        chat_service,
        "plan_route",
        lambda *args, **kw: {
            "route": Route.TOOL,
            "tool": "github",
            "intent": "github_activity_email",
            "parameters": {},
            "retrieval_optional": False,
        },
    )

    def disconnected(**kwargs):
        raise IntegrationNotConnected("GitHub")

    monkeypatch.setattr(chat_service, "execute", disconnected)

    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = object()

    with pytest.raises(HTTPException) as raised:
        chat_service._handle_chat(
            db=db,
            current_user=MagicMock(id=7),
            chat_request=MagicMock(conversation_id=1, question=REQUEST),
        )

    assert raised.value.status_code == 400
    assert "reconnect GitHub" in raised.value.detail

    # The sentence it used to get instead.
    assert "Unable to complete that request" not in raised.value.detail


def test_a_real_integration_fault_is_still_a_503(monkeypatch):
    """The generic handler must keep covering genuine faults."""
    from unittest.mock import MagicMock

    monkeypatch.setattr(chat_service, "add_message", lambda **kw: None)
    monkeypatch.setattr(
        chat_service, "get_recent_messages", lambda **kw: []
    )
    monkeypatch.setattr(
        chat_service,
        "get_conversation",
        lambda **kw: MagicMock(title="Existing title"),
    )
    monkeypatch.setattr(
        chat_service,
        "plan_route",
        lambda *args, **kw: {
            "route": Route.TOOL,
            "tool": "github",
            "intent": "recent_activity",
            "parameters": {},
            "retrieval_optional": False,
        },
    )

    def broken(**kwargs):
        raise RuntimeError("GitHub returned 500")

    monkeypatch.setattr(chat_service, "execute", broken)

    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = object()

    with pytest.raises(HTTPException) as raised:
        chat_service._handle_chat(
            db=db,
            current_user=MagicMock(id=7),
            chat_request=MagicMock(conversation_id=1, question="activity?"),
        )

    assert raised.value.status_code == 503
