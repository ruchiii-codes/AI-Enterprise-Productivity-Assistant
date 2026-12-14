"""A referential question must get a referent even when the rewrite fails.

The fourth round of production testing asked four follow-ups. Three passed:
"Tell me more about it", "What about the second project?", and a
self-contained question. One failed: "What evidence supports that?" -- which
is the question whose entire semantic content is the reference.

Resolution reached the prompt only through the rewrite, and
`_resolved_question_block` drops the rewrite silently in three cases: it is
empty, it is longer than the guard, or it says the same thing as the
question. Two of those three are likely for this question in particular, and
both were being swallowed without a trace.

Empty: the rewriter is told to resolve references and not to answer. Asked
for the evidence behind a claim, gpt-oss-20b reasons about what the pronoun
refers to, spends its budget in the reasoning field, and returns content
empty -- which generate_response coerces to "". That "" was then passed on as
though it were a rewrite: multi-query and HyDE were built from it, BM25
scored "".split() == [] and ranked arbitrarily, and the block was dropped for
being falsy. It was also cached, so one empty reply disabled resolution for
the full 300-second TTL and the failure reproduced instead of clearing.

Unchanged: the same instruction, obeyed the other way. The model returns the
question as it stands, the block drops on the equivalence check, and the
model receives "What evidence supports that?" with no conversation attached.

Both paths now fall back to the subject of the user's own earlier question.
The user's question, never the assistant's earlier answer: an answer is model
output, and placing it beside the documents would let one answer become the
evidence for the next.
"""

import copy

import pytest

from server.services.rag import (
    bm25_store,
    query_rewrite_service,
    search_service,
)
from server.services.rag.prompt_service import (
    MAX_RESOLVED_QUESTION_LENGTH,
    build_prompt,
)

# The four scenarios, as they were asked.
EVIDENCE = "What evidence supports that?"
MORE = "Tell me more about it"
SECOND = "What about the second project?"
SELF_CONTAINED = "What projects has the candidate worked on?"

EARLIER_QUESTION = "tell me about my WorkMind project"
EARLIER_ANSWER = "WorkMind is a RAG assistant built with FastAPI and pgvector."

RESUME_CHUNK = (
    "Projects: WorkMind -- a RAG assistant using FastAPI, pgvector and "
    "BAAI/bge-small-en-v1.5 embeddings."
)
RESUME_META = {"filename": "resume.pdf", "user_id": 7, "conversation_id": 3}

SOURCES = [{"id": "S1", "filename": "resume.pdf", "text": RESUME_CHUNK}]


class Message:
    """A history entry, in the shape get_recent_messages returns."""

    def __init__(self, role, content):
        self.role = role
        self.content = content


HISTORY = [
    Message("user", EARLIER_QUESTION),
    Message("assistant", EARLIER_ANSWER),
]


# ------------------------------------------- the block, in isolation


def test_a_failed_rewrite_still_names_the_subject():
    """The fix. An empty rewrite must not mean an unanchored question."""
    prompt = build_prompt(
        EVIDENCE,
        SOURCES,
        resolved_question="",
        earlier_topic=EARLIER_QUESTION,
    )

    assert "WHAT THIS QUESTION REFERS TO:" in prompt
    assert EARLIER_QUESTION in prompt


def test_an_unchanged_rewrite_still_names_the_subject():
    """The other way the rewriter fails this question."""
    prompt = build_prompt(
        EVIDENCE,
        SOURCES,
        resolved_question=EVIDENCE,
        earlier_topic=EARLIER_QUESTION,
    )

    assert EARLIER_QUESTION in prompt


def test_an_over_long_rewrite_still_names_the_subject():
    """The third silent drop: a rewrite that came back as an answer."""
    prompt = build_prompt(
        EVIDENCE,
        SOURCES,
        resolved_question="x" * (MAX_RESOLVED_QUESTION_LENGTH + 1),
        earlier_topic=EARLIER_QUESTION,
    )

    assert EARLIER_QUESTION in prompt


def test_a_usable_rewrite_is_preferred_over_the_earlier_question():
    """It resolves the question itself, not merely its subject."""
    resolved = "evidence that WorkMind uses FastAPI and pgvector"

    prompt = build_prompt(
        EVIDENCE,
        SOURCES,
        resolved_question=resolved,
        earlier_topic=EARLIER_QUESTION,
    )

    assert resolved in prompt
    assert EARLIER_QUESTION not in prompt


def test_only_one_account_of_the_referent_reaches_the_prompt():
    """Two could disagree, and the model would have to pick."""
    prompt = build_prompt(
        EVIDENCE,
        SOURCES,
        resolved_question="evidence that WorkMind uses pgvector",
        earlier_topic=EARLIER_QUESTION,
    )

    assert prompt.count("WHAT THIS QUESTION REFERS TO:") == 1


def test_the_earlier_question_is_marked_as_not_being_evidence():
    """It sits beside the documents; it must not be read as one."""
    prompt = build_prompt(
        EVIDENCE, SOURCES, earlier_topic=EARLIER_QUESTION
    )

    assert "not evidence" in prompt
    assert "Rules\n1-12 still apply in full" in prompt


def test_a_first_turn_is_told_nothing_about_earlier_turns():
    """There are none. The prompt must not claim otherwise."""
    prompt = build_prompt(SELF_CONTAINED, SOURCES)

    assert "WHAT THIS QUESTION REFERS TO:" not in prompt
    assert "refers back" not in prompt


def test_a_repeated_question_is_not_described_as_referring_to_itself():
    prompt = build_prompt(EVIDENCE, SOURCES, earlier_topic=EVIDENCE)

    assert "WHAT THIS QUESTION REFERS TO:" not in prompt


def test_an_over_long_earlier_question_is_dropped_rather_than_inlined():
    """The same guard the rewrite has, for the same reason."""
    prompt = build_prompt(
        EVIDENCE,
        SOURCES,
        earlier_topic="y" * (MAX_RESOLVED_QUESTION_LENGTH + 1),
    )

    assert "WHAT THIS QUESTION REFERS TO:" not in prompt


# ------------------------------- which history entry becomes the referent


def test_the_referent_is_the_users_question_not_the_assistants_answer():
    """The safety property. An answer must never become the next evidence."""
    assert search_service._earlier_question(HISTORY) == EARLIER_QUESTION


def test_the_most_recent_user_question_wins():
    history = [
        Message("user", "tell me about the job description"),
        Message("assistant", "It is a Delivery Operations Lead role."),
        Message("user", EARLIER_QUESTION),
        Message("assistant", EARLIER_ANSWER),
    ]

    assert search_service._earlier_question(history) == EARLIER_QUESTION


def test_a_history_of_only_assistant_turns_yields_nothing():
    history = [Message("assistant", EARLIER_ANSWER)]

    assert search_service._earlier_question(history) is None


def test_an_empty_history_yields_nothing():
    assert search_service._earlier_question([]) is None
    assert search_service._earlier_question(None) is None


def test_a_blank_user_turn_is_skipped():
    history = [
        Message("user", EARLIER_QUESTION),
        Message("assistant", EARLIER_ANSWER),
        Message("user", "   "),
    ]

    assert search_service._earlier_question(history) == EARLIER_QUESTION


def test_a_malformed_history_entry_does_not_raise():
    """Nothing guarantees every entry carries both fields."""

    class Bare:
        pass

    assert search_service._earlier_question([Bare()]) is None


# ------------------------------------- the rewrite no longer fails silently


@pytest.fixture
def empty_rewrite(monkeypatch):
    """The model returns content empty, as gpt-oss-20b does under reasoning."""
    monkeypatch.setattr(
        query_rewrite_service, "generate_response", lambda prompt: ""
    )
    monkeypatch.setattr(
        query_rewrite_service, "query_rewrite_cache", _Cache()
    )


class _Cache:
    """A real TTLCache without the clock."""

    def __init__(self):
        self.stored = {}

    def get(self, key):
        return self.stored.get(key)

    def set(self, key, value):
        self.stored[key] = value


def test_an_empty_reply_falls_back_to_the_question(empty_rewrite):
    """"" is a failed rewrite, not a rewrite to the empty string."""
    assert (
        query_rewrite_service.rewrite_query(EVIDENCE, history=HISTORY)
        == EVIDENCE
    )


def test_an_empty_reply_is_not_cached(empty_rewrite, monkeypatch):
    """Caching it made one empty reply stick for the full 300-second TTL."""
    query_rewrite_service.rewrite_query(EVIDENCE, history=HISTORY)

    assert query_rewrite_service.query_rewrite_cache.stored == {}


def test_a_later_attempt_can_still_succeed(empty_rewrite, monkeypatch):
    """Which is what "it failed again when I retried" was."""
    query_rewrite_service.rewrite_query(EVIDENCE, history=HISTORY)

    monkeypatch.setattr(
        query_rewrite_service,
        "generate_response",
        lambda prompt: "evidence that WorkMind uses pgvector",
    )

    assert (
        query_rewrite_service.rewrite_query(EVIDENCE, history=HISTORY)
        == "evidence that WorkMind uses pgvector"
    )


def test_a_usable_rewrite_is_still_cached(monkeypatch):
    monkeypatch.setattr(
        query_rewrite_service, "query_rewrite_cache", _Cache()
    )
    monkeypatch.setattr(
        query_rewrite_service, "generate_response", lambda prompt: "a rewrite"
    )

    query_rewrite_service.rewrite_query(EVIDENCE, history=HISTORY)

    assert list(
        query_rewrite_service.query_rewrite_cache.stored.values()
    ) == ["a rewrite"]


# --------------------------------------- the four scenarios, end to end


@pytest.fixture
def retrieval(monkeypatch):
    """search_documents on canned values, capturing the prompt it built."""
    captured = {}

    def run(question, history, rewrite):
        monkeypatch.setattr(
            search_service,
            "rewrite_query",
            lambda query, history=None: rewrite,
        )
        monkeypatch.setattr(
            search_service, "generate_multi_queries", lambda query: []
        )
        monkeypatch.setattr(
            search_service,
            "generate_hypothetical_document",
            lambda query: query,
        )
        monkeypatch.setattr(
            search_service, "generate_query_embedding", lambda query: [0.0]
        )
        monkeypatch.setattr(
            search_service,
            "_search",
            lambda *args, **kwargs: copy.deepcopy(
                {
                    "documents": [[RESUME_CHUNK]],
                    "metadatas": [[RESUME_META]],
                    "distances": [[0.3]],
                }
            ),
        )
        monkeypatch.setattr(
            search_service, "get_parent_documents", lambda found: found
        )
        monkeypatch.setattr(bm25_store, "bm25_index", None)

        captured["result"] = search_service.search_documents(
            question, history=history, user_id=7, conversation_id=3
        )

        return captured["result"]["prompt"]

    return run


def test_scenario_4_1_the_evidence_follow_up_has_a_referent(retrieval):
    """The failing scenario, with the rewrite failing as it did."""
    prompt = retrieval(EVIDENCE, HISTORY, rewrite=EVIDENCE)

    assert "WHAT THIS QUESTION REFERS TO:" in prompt
    assert EARLIER_QUESTION in prompt
    assert EVIDENCE in prompt
    assert RESUME_CHUNK in prompt


def test_scenario_4_1_still_works_when_the_rewrite_succeeds(retrieval):
    """The same scenario on the path that was already working."""
    prompt = retrieval(
        EVIDENCE, HISTORY, rewrite="evidence that WorkMind uses pgvector"
    )

    assert "evidence that WorkMind uses pgvector" in prompt
    assert RESUME_CHUNK in prompt


def test_scenario_4_2_tell_me_more_is_unaffected(retrieval):
    """Passing before. Its rewrite resolves, so it takes the existing path."""
    prompt = retrieval(MORE, HISTORY, rewrite="WorkMind RAG assistant details")

    assert "WorkMind RAG assistant details" in prompt
    assert EARLIER_QUESTION not in prompt


def test_scenario_4_3_the_second_project_is_unaffected(retrieval):
    """Passing before, and on the same path as 4.2."""
    prompt = retrieval(
        SECOND, HISTORY, rewrite="the candidate's second project"
    )

    assert "the candidate's second project" in prompt
    assert EARLIER_QUESTION not in prompt


def test_scenario_4_4_a_self_contained_question_gains_no_block(retrieval):
    """No history, so there is nothing to refer back to."""
    prompt = retrieval(
        SELF_CONTAINED, [], rewrite="projects the candidate worked on"
    )

    assert "WHAT THIS QUESTION REFERS TO:" not in prompt
    assert RESUME_CHUNK in prompt


def test_a_self_contained_question_mid_conversation_gains_no_false_claim(
    retrieval,
):
    """History exists, but a usable rewrite means the existing path runs."""
    prompt = retrieval(
        SELF_CONTAINED, HISTORY, rewrite="projects the candidate worked on"
    )

    assert "projects the candidate worked on" in prompt
    assert EARLIER_QUESTION not in prompt
