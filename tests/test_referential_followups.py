"""A follow-up that points back at the conversation must still have a referent.

Retrieval was history-aware and generation was not. `rewrite_query` resolves
"your previous answer" into something searchable, the right chunks come back,
and the model was then handed the unresolved wording with no conversation
attached. Asked in production for the evidence behind an earlier answer, it
replied that it could not find the answer in the uploaded documents -- a
refusal produced from a resume that contained the evidence, because the thing
the question referred to was not in its input at all.

The resolved form is now passed alongside the original. Alongside, not
instead: rewrites drift, and answering a drifted question trades a loud honest
failure for a quiet plausible wrong one.

Two properties are pinned here. A standalone question produces byte for byte
the prompt it produced before any of this existed, and the rewrite cache
distinguishes conversations -- without which one user's resolved question
could be served into another's prompt.
"""

import pytest

from server.services.agents.chat_service import _attribute_sources
from server.services.rag import bm25_store, query_rewrite_service, search_service
from server.services.rag.prompt_service import (
    MAX_RESOLVED_QUESTION_LENGTH,
    NOT_FOUND_RESPONSE,
    build_prompt,
)

SOURCES = [
    {
        "id": "S1",
        "filename": "resume.pdf",
        "text": "Projects: WorkMind -- RAG assistant. Experience: AI Intern.",
    }
]

# The production failure, verbatim.
REFERENTIAL = "What evidence supports your previous answer?"

RESOLVED = (
    "What evidence in the resume supports the three most important points "
    "about the WorkMind and RAG Chatbot projects?"
)

STANDALONE = "What projects has the candidate worked on?"


# ------------------------------------------- the referential follow-up


def test_a_referential_question_gets_its_referent():
    """The bug: the model had nothing to find evidence for."""
    prompt = build_prompt(REFERENTIAL, SOURCES, resolved_question=RESOLVED)

    assert "WHAT THIS QUESTION REFERS TO" in prompt


def test_the_original_question_is_present_verbatim():
    prompt = build_prompt(REFERENTIAL, SOURCES, resolved_question=RESOLVED)

    assert f"USER QUESTION:\n{REFERENTIAL}" in prompt


def test_the_resolved_form_is_present():
    prompt = build_prompt(REFERENTIAL, SOURCES, resolved_question=RESOLVED)

    assert RESOLVED in prompt


def test_the_original_is_declared_authoritative():
    """Requirement: the resolved form interprets, it does not override."""
    prompt = build_prompt(REFERENTIAL, SOURCES, resolved_question=RESOLVED)

    assert "its wording governs" in prompt
    assert "follow the USER QUESTION" in prompt


def test_the_resolved_form_is_denied_evidential_status():
    prompt = build_prompt(REFERENTIAL, SOURCES, resolved_question=RESOLVED)

    assert "is not document content and is not evidence" in prompt


# ------------------------------------- standalone questions are untouched


def test_without_a_resolved_question_the_prompt_is_unchanged():
    """The change must be inert outside the case it addresses."""
    assert build_prompt(STANDALONE, SOURCES) == build_prompt(
        STANDALONE, SOURCES, resolved_question=None
    )


def test_an_identical_resolved_question_adds_nothing():
    assert build_prompt(
        STANDALONE, SOURCES, resolved_question=STANDALONE
    ) == build_prompt(STANDALONE, SOURCES)


def test_a_case_only_difference_adds_nothing():
    assert build_prompt(
        STANDALONE, SOURCES, resolved_question=STANDALONE.upper()
    ) == build_prompt(STANDALONE, SOURCES)


def test_a_whitespace_only_difference_adds_nothing():
    spaced = f"  {STANDALONE.replace(' ', '   ')}  "

    assert build_prompt(
        STANDALONE, SOURCES, resolved_question=spaced
    ) == build_prompt(STANDALONE, SOURCES)


@pytest.mark.parametrize("empty", ["", "   ", "\n\t "])
def test_an_empty_resolved_question_adds_nothing(empty):
    assert build_prompt(
        STANDALONE, SOURCES, resolved_question=empty
    ) == build_prompt(STANDALONE, SOURCES)


# ---------------------------------------------------- query-rewrite drift

# A job-description question whose rewrite wandered onto the resume. The same
# condition tests/test_search_service.py pins for retrieval.
JD_QUESTION = "can you tell me JD company, and the exact JD title"
DRIFTED = "Alex Morgan employer company and job title"


def test_a_drifted_rewrite_does_not_become_the_question():
    prompt = build_prompt(JD_QUESTION, SOURCES, resolved_question=DRIFTED)

    assert f"USER QUESTION:\n{JD_QUESTION}" in prompt


def test_the_drifted_text_is_not_presented_as_the_users_question():
    prompt = build_prompt(JD_QUESTION, SOURCES, resolved_question=DRIFTED)

    question_section = prompt.split("USER QUESTION:")[1]
    asked = question_section.split("\n\n")[0]

    assert JD_QUESTION in asked
    assert DRIFTED not in asked


def test_drift_still_carries_the_governing_instruction():
    """Drift is survivable only because the original is authoritative."""
    prompt = build_prompt(JD_QUESTION, SOURCES, resolved_question=DRIFTED)

    assert "If the resolved form asks something different" in prompt


# ------------------------------------------------------ the length guard


def test_an_overlong_resolved_question_is_omitted():
    """A rewrite that came back as an answer must not become context."""
    runaway = "x" * (MAX_RESOLVED_QUESTION_LENGTH + 1)

    prompt = build_prompt(REFERENTIAL, SOURCES, resolved_question=runaway)

    assert "WHAT THIS QUESTION REFERS TO" not in prompt
    assert runaway not in prompt


def test_a_resolved_question_at_the_limit_is_kept():
    """The guard is a ceiling, not a margin."""
    at_limit = "y" * MAX_RESOLVED_QUESTION_LENGTH

    prompt = build_prompt(REFERENTIAL, SOURCES, resolved_question=at_limit)

    assert at_limit in prompt


# ------------------------------------------------- grounding is preserved


def test_the_refusal_sentence_survives_the_new_block():
    """Rule 8 is what makes an unanswerable question answerable honestly."""
    prompt = build_prompt(REFERENTIAL, SOURCES, resolved_question=RESOLVED)

    assert NOT_FOUND_RESPONSE in prompt


def test_the_strict_rules_survive_the_new_block():
    prompt = build_prompt(REFERENTIAL, SOURCES, resolved_question=RESOLVED)

    assert "STRICT RULES:" in prompt
    assert "only source of truth" in prompt
    assert "Do not add facts from your own knowledge." in prompt


def test_the_document_context_still_reaches_the_prompt():
    prompt = build_prompt(REFERENTIAL, SOURCES, resolved_question=RESOLVED)

    assert "[S1] resume.pdf" in prompt
    assert SOURCES[0]["text"] in prompt


def test_an_exact_refusal_still_clears_the_sources():
    """The blood-group path: a genuine refusal cites nothing."""
    results = {
        "metadatas": [{"filename": "resume.pdf", "chunk": 0}],
        "source_map": {"S1": {"filename": "resume.pdf", "chunk": 0}},
    }

    answer, sources = _attribute_sources(NOT_FOUND_RESPONSE, results)

    assert answer == NOT_FOUND_RESPONSE
    assert sources == []


# ------------------------------------------------------------ integration


@pytest.fixture
def captured_prompt(monkeypatch):
    """Run search_documents on canned values and capture build_prompt's args."""
    captured = {}

    def fake_build_prompt(
        question,
        sources,
        resolved_question=None,
        earlier_topic=None,
    ):
        captured["question"] = question
        captured["resolved_question"] = resolved_question
        captured["earlier_topic"] = earlier_topic
        return "prompt"

    monkeypatch.setattr(search_service, "build_prompt", fake_build_prompt)

    monkeypatch.setattr(
        search_service,
        "rewrite_query",
        lambda query, history=None: RESOLVED,
    )
    monkeypatch.setattr(
        search_service, "generate_multi_queries", lambda query: [query]
    )
    monkeypatch.setattr(
        search_service, "generate_hypothetical_document", lambda query: query
    )
    monkeypatch.setattr(
        search_service, "generate_query_embedding", lambda query: object()
    )
    monkeypatch.setattr(
        search_service,
        "search_embeddings",
        lambda *args, **kwargs: {
            "documents": [["Projects: WorkMind"]],
            "metadatas": [[
                {
                    "parent_id": 0,
                    "parent": "Projects: WorkMind",
                    "filename": "resume.pdf",
                    "user_id": 7,
                    "conversation_id": 3,
                }
            ]],
            "distances": [[0.4]],
        },
    )
    monkeypatch.setattr(bm25_store, "bm25_index", object())
    monkeypatch.setattr(search_service, "bm25_search", lambda **kwargs: [])
    monkeypatch.setattr(search_service, "rerank_documents", lambda **kwargs: [])

    return captured


def test_search_documents_passes_the_rewritten_query(captured_prompt):
    search_service.search_documents(
        REFERENTIAL,
        history=[FakeMessage("assistant", "An earlier answer.")],
        user_id=7,
        conversation_id=3,
    )

    assert captured_prompt["question"] == REFERENTIAL
    assert captured_prompt["resolved_question"] == RESOLVED


def test_a_first_turn_is_told_nothing_about_earlier_turns(captured_prompt):
    """There are none, and the block would assert otherwise.

    The rewriter rephrases every question, so the resolved form differs from
    the original on ordinary questions too -- not only referential ones. The
    identity stubs used elsewhere in the suite hide this, because they make
    the two equal and the block drops out on the equivalence check instead.
    """
    search_service.search_documents(
        REFERENTIAL, history=[], user_id=7, conversation_id=3
    )

    assert captured_prompt["resolved_question"] is None


def test_a_later_turn_still_gets_its_referent(captured_prompt):
    """The gate must not disable the fix it is guarding."""
    search_service.search_documents(
        REFERENTIAL,
        history=[FakeMessage("assistant", "An earlier answer.")],
        user_id=7,
        conversation_id=3,
    )

    assert captured_prompt["resolved_question"] == RESOLVED


# -------------------------------------------- the rewrite cache is scoped


class FakeMessage:
    def __init__(self, role, content):
        self.role = role
        self.content = content


@pytest.fixture
def rewriter(monkeypatch):
    """Count LLM calls, and start from an empty cache every time."""
    query_rewrite_service.query_rewrite_cache.clear()

    calls = []

    def fake_generate(prompt):
        calls.append(prompt)
        return f"resolved-{len(calls)}"

    monkeypatch.setattr(query_rewrite_service, "generate_response", fake_generate)

    yield calls

    query_rewrite_service.query_rewrite_cache.clear()


def test_the_same_question_in_two_conversations_does_not_share_a_rewrite(
    rewriter,
):
    """The leak: one conversation's resolution served into another's prompt."""
    first = [FakeMessage("assistant", "WorkMind uses pgvector.")]
    second = [FakeMessage("assistant", "The job description asks for Go.")]

    a = query_rewrite_service.rewrite_query(REFERENTIAL, history=first)
    b = query_rewrite_service.rewrite_query(REFERENTIAL, history=second)

    assert a != b
    assert len(rewriter) == 2


def test_the_same_question_and_history_still_hits_the_cache(rewriter):
    """Scoping the key must not disable the cache."""
    history = [FakeMessage("assistant", "WorkMind uses pgvector.")]

    first = query_rewrite_service.rewrite_query(REFERENTIAL, history=history)
    second = query_rewrite_service.rewrite_query(REFERENTIAL, history=history)

    assert first == second
    assert len(rewriter) == 1


def test_a_standalone_question_still_hits_the_cache(rewriter):
    query_rewrite_service.rewrite_query(STANDALONE)
    query_rewrite_service.rewrite_query(STANDALONE)

    assert len(rewriter) == 1


def test_the_fingerprint_is_deterministic():
    """A per-process salt would mean a cache that never hits across workers."""
    text = "assistant: WorkMind uses pgvector."

    assert query_rewrite_service._history_fingerprint(
        text
    ) == query_rewrite_service._history_fingerprint(text)


def test_no_conversation_text_reaches_the_cache_key(rewriter):
    """Keys reach logs and debugging output; history must not ride along."""
    secret = "my national insurance number is QQ123456C"
    history = [FakeMessage("user", secret)]

    query_rewrite_service.rewrite_query(REFERENTIAL, history=history)

    keys = list(query_rewrite_service.query_rewrite_cache._cache)

    assert keys
    for key in keys:
        assert secret not in key
        assert "QQ123456C" not in key
