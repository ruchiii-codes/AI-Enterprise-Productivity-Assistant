"""The same question must retrieve the same documents, and cite only them.

Three reported failures shared one cause. Nothing set a sampling temperature,
so every call through generate_response ran at the API default of 1.0 -- and
three of those calls build the search itself: the rewrite, the multi-query
expansion and the hypothetical document. Sampled afresh each time, they turned
one question into a different search on every attempt, which is why a question
could find nothing and then find the answer when it was asked again.

The fifth call is the answer, where the same variance showed up as details
drifting between projects, and as a SOURCES line that was sometimes malformed
-- and a malformed declaration falls back to citing every retrieved document,
which is how a question about one document came to cite another.

What a unit test can pin is the machinery, not the model: that the pipeline
adds no variance of its own once its inputs are fixed, that varying those
inputs is what made retrieval move, that every call routes through the one
place the temperature is now set, and that context and citations stay bound to
the document they came from. Whether the model still infers across projects is
a production measurement, not an assertion.
"""

import copy
import re

import pytest

from server.services.agents.chat_service import _attribute_sources
from server.services.providers import llm_service
from server.services.rag import (
    bm25_store,
    hyde_service,
    multi_query_service,
    query_rewrite_service,
    search_service,
)
from server.services.rag.prompt_service import NOT_FOUND_RESPONSE, build_prompt
from server.services.rag.search_service import _group_by_document

QUESTION = "what company and title is the job description for?"

JD_CHUNK = "Solumn AI - Delivery Operations Lead - RL Training"
RESUME_PROJECT_A = "WorkMind: RAG assistant built with FastAPI and pgvector."
RESUME_PROJECT_B = "RAG Chatbot: a Streamlit prototype using ChromaDB."

JD_META = {"filename": "jd.pdf", "chunk": 0, "user_id": 7, "conversation_id": 3}
RESUME_META = {
    "filename": "resume.pdf",
    "chunk": 0,
    "user_id": 7,
    "conversation_id": 3,
}


def store_result(pairs):
    """A store result in the shape both Chroma and pgvector return."""
    return {
        "documents": [[text for text, _, _ in pairs]],
        "metadatas": [[
            {**metadata, "parent_id": index, "parent": text}
            for index, (text, metadata, _) in enumerate(pairs)
        ]],
        "distances": [[distance for _, _, distance in pairs]],
    }


# The store answers differently per query, so a search built from different
# queries retrieves different things -- which is the behaviour under test.
BY_QUERY = {
    "jd": [(JD_CHUNK, JD_META, 0.3)],
    "resume": [
        (RESUME_PROJECT_A, RESUME_META, 0.3),
        (RESUME_PROJECT_B, RESUME_META, 0.4),
    ],
}


@pytest.fixture
def retrieval(monkeypatch):
    """Drive search_documents from canned values. No models, no network."""

    def configure(rewrite_returns):
        """`rewrite_returns` is a list: one value per call, cycling."""
        issued = iter(rewrite_returns)
        current = {"value": rewrite_returns[0]}

        def rewrite(query, history=None):
            current["value"] = next(issued, current["value"])
            return current["value"]

        monkeypatch.setattr(search_service, "rewrite_query", rewrite)
        monkeypatch.setattr(
            search_service,
            "generate_multi_queries",
            lambda query: [query],
        )
        monkeypatch.setattr(
            search_service,
            "generate_hypothetical_document",
            lambda query: query,
        )
        monkeypatch.setattr(
            search_service, "generate_query_embedding", lambda query: query
        )

        def search_embeddings(
            query_embedding, top_k=None, user_id=None, conversation_id=None
        ):
            return copy.deepcopy(
                store_result(BY_QUERY.get(query_embedding, BY_QUERY["jd"]))
            )

        monkeypatch.setattr(
            search_service, "search_embeddings", search_embeddings
        )
        monkeypatch.setattr(bm25_store, "bm25_index", object())
        monkeypatch.setattr(search_service, "bm25_search", lambda **kw: [])
        monkeypatch.setattr(
            search_service, "rerank_documents", lambda **kw: []
        )

    return configure


def search():
    return search_service.search_documents(
        QUESTION,
        history=[],
        user_id=7,
        conversation_id=3,
    )


# -------------------------------------- BUG-04: the same question, twice


def test_the_same_question_retrieves_the_same_documents(retrieval):
    """Asked twice with a settled search, it must not move."""
    retrieval(["jd", "jd"])

    assert search()["documents"] == search()["documents"]


def test_the_same_question_builds_the_same_prompt(retrieval):
    retrieval(["jd", "jd"])

    assert search()["prompt"] == search()["prompt"]


def test_the_same_question_pairs_the_same_metadata(retrieval):
    retrieval(["jd", "jd"])

    assert search()["metadatas"] == search()["metadatas"]


def test_a_search_that_moves_between_attempts_retrieves_differently(
    retrieval,
):
    """The reported failure, reproduced at its cause.

    This is what a sampled rewrite did: the question is unchanged, only the
    query built from it differs, and the context that comes back differs with
    it.

    The anchor holds -- the question as asked is searched alongside its
    rewrites, so the JD chunk survives a rewrite that wandered onto the
    resume. What drift costs is not the right document but the company it
    keeps: two unrelated chunks join the context, competing for the budget
    and giving attribution a second document it can over-cite.
    """
    retrieval(["jd", "resume"])

    first = search()["documents"]
    second = search()["documents"]

    assert first != second

    assert JD_CHUNK in first and JD_CHUNK in second

    assert RESUME_PROJECT_A not in first
    assert RESUME_PROJECT_A in second


def test_every_search_building_call_routes_through_the_pinned_one(retrieval):
    """One temperature setting has to cover all three, or this recurs."""
    assert (
        query_rewrite_service.generate_response
        is llm_service.generate_response
    )
    assert (
        multi_query_service.generate_response is llm_service.generate_response
    )
    assert hyde_service.generate_response is llm_service.generate_response


# ------------------------- BUG-02: one project's facts stay its own


def test_two_projects_both_reach_the_prompt_intact(retrieval):
    """Neither may be dropped, truncated, or folded into the other."""
    retrieval(["resume"])

    prompt = search()["prompt"]

    assert RESUME_PROJECT_A in prompt
    assert RESUME_PROJECT_B in prompt


def test_two_projects_are_separated_rather_than_run_together():
    sources, _ = _group_by_document(
        [RESUME_PROJECT_A, RESUME_PROJECT_B], [RESUME_META, RESUME_META]
    )

    assert len(sources) == 1
    assert "---" in sources[0]["text"]
    assert RESUME_PROJECT_A + RESUME_PROJECT_B not in sources[0]["text"]


def test_a_projects_technologies_are_not_merged_into_the_others():
    """pgvector belongs to one project and ChromaDB to the other."""
    sources, _ = _group_by_document(
        [RESUME_PROJECT_A, RESUME_PROJECT_B], [RESUME_META, RESUME_META]
    )

    first, second = sources[0]["text"].split("---")

    assert "pgvector" in first and "pgvector" not in second
    assert "ChromaDB" in second and "ChromaDB" not in first


def test_separate_documents_never_share_a_block():
    sources, source_map = _group_by_document(
        [JD_CHUNK, RESUME_PROJECT_A], [JD_META, RESUME_META]
    )

    assert [source["filename"] for source in sources] == [
        "jd.pdf",
        "resume.pdf",
    ]
    assert source_map["S1"]["filename"] == "jd.pdf"
    assert source_map["S2"]["filename"] == "resume.pdf"


def test_each_document_is_labelled_for_the_model_to_cite():
    sources, _ = _group_by_document(
        [JD_CHUNK, RESUME_PROJECT_A], [JD_META, RESUME_META]
    )

    prompt = build_prompt(QUESTION, sources)

    assert "[S1] jd.pdf" in prompt
    assert "[S2] resume.pdf" in prompt


# ------------------- BUG-02: the prompt stops licensing the merge

# Rule 5 read "You may combine information from multiple parts of the
# context." With two projects in one resume that sentence is a standing
# invitation to give one project the other's vector database. Pinning
# temperature removed the variance in the merge, not the merge: the wrong
# stack simply came back the same way every time. What follows pins the
# narrowing, which is the half of this that a test can reach. Whether the
# model obeys is a production measurement.


def prompt_rules():
    """The grounded prompt for one document: lowercased, one long line.

    Whitespace is collapsed because the rules are wrapped for the reader of
    the source file, and a phrase that happens to straddle a line break is
    still the phrase the model reads. Asserting against the wrapping would
    make these tests fail on a reflow that changed nothing.
    """
    sources, _ = _group_by_document([RESUME_PROJECT_A], [RESUME_META])

    return re.sub(r"\s+", " ", build_prompt(QUESTION, sources)).lower()


def test_combination_is_still_permitted():
    """A flat ban would break rule 4 and every multi-chunk answer with it."""
    assert "you may combine information" in prompt_rules()


def test_combination_is_restricted_to_one_subject():
    rules = prompt_rules()

    assert "same subject" in rules


def test_the_named_detail_types_are_the_ones_that_were_wrong():
    """Models, databases, chunk sizes and frameworks, by name.

    Naming them is deliberate. "Do not mix up projects" is the kind of
    abstract instruction this model has ignored four times; the categories
    that were actually reported wrong are spelled out instead.
    """
    rules = prompt_rules()

    for detail in ("technology", "model", "database", "chunk size"):
        assert detail in rules, f"rule 5 no longer names {detail}"


def test_a_missing_detail_must_be_reported_rather_than_substituted():
    """The hallucination's exact shape: a gap filled from next door."""
    rules = prompt_rules()

    assert "never attribute it" in rules
    assert "nearest equivalent" in rules


def test_the_refusal_sentence_is_still_the_way_out():
    """Rule 5 sends the model to rule 8, which must still be there."""
    sources, _ = _group_by_document([RESUME_PROJECT_A], [RESUME_META])

    assert NOT_FOUND_RESPONSE in build_prompt(QUESTION, sources)


# --------------------- a comparison is a legitimate question, not a merge


COMPARISON = "how do my two RAG projects differ?"


def test_a_comparison_is_answered_per_subject_rather_than_refused():
    """The rule must not make comparing two projects look forbidden."""
    assert "compares two subjects" in prompt_rules()
    assert "answer for each separately" in prompt_rules()


def test_both_projects_reach_a_comparison_prompt_with_their_own_stack():
    sources, _ = _group_by_document(
        [RESUME_PROJECT_A, RESUME_PROJECT_B], [RESUME_META, RESUME_META]
    )

    prompt = build_prompt(COMPARISON, sources)

    assert COMPARISON in prompt
    assert "pgvector" in prompt
    assert "ChromaDB" in prompt


def test_a_comparison_across_two_documents_keeps_them_separately_labelled():
    """Each subject stays addressable, so the answer can cite them apart."""
    sources, source_map = _group_by_document(
        [JD_CHUNK, RESUME_PROJECT_A], [JD_META, RESUME_META]
    )

    prompt = build_prompt(COMPARISON, sources)

    first, second = prompt.split("[S2]")

    assert JD_CHUNK in first
    assert RESUME_PROJECT_A in second
    assert source_map["S1"]["filename"] == "jd.pdf"
    assert source_map["S2"]["filename"] == "resume.pdf"


def test_a_comparison_answer_may_cite_both_documents():
    """Rule 5's narrowing must not cost a legitimate two-source citation."""
    _, source_map = _group_by_document(
        [JD_CHUNK, RESUME_PROJECT_A], [JD_META, RESUME_META]
    )

    _, cited = _attribute_sources(
        "The role wants RL training; the resume shows RAG work.\n"
        "SOURCES: S1, S2",
        {"metadatas": [JD_META, RESUME_META], "source_map": source_map},
    )

    assert {source["filename"] for source in cited} == {
        "jd.pdf",
        "resume.pdf",
    }


# --------------------------- BUG-05: cite the document that was used


def test_a_jd_answer_cites_only_the_jd():
    """The reported failure: a JD question citing the resume as well."""
    sources, source_map = _group_by_document(
        [JD_CHUNK, RESUME_PROJECT_A], [JD_META, RESUME_META]
    )

    answer, cited = _attribute_sources(
        "Solumn AI, Delivery Operations Lead.\nSOURCES: S1",
        {"metadatas": [JD_META, RESUME_META], "source_map": source_map},
    )

    assert [source["filename"] for source in cited] == ["jd.pdf"]
    assert answer == "Solumn AI, Delivery Operations Lead."


def test_a_resume_answer_cites_only_the_resume():
    _, source_map = _group_by_document(
        [JD_CHUNK, RESUME_PROJECT_A], [JD_META, RESUME_META]
    )

    _, cited = _attribute_sources(
        "WorkMind uses FastAPI and pgvector.\nSOURCES: S2",
        {"metadatas": [JD_META, RESUME_META], "source_map": source_map},
    )

    assert [source["filename"] for source in cited] == ["resume.pdf"]


def test_an_answer_drawing_on_both_cites_both():
    _, source_map = _group_by_document(
        [JD_CHUNK, RESUME_PROJECT_A], [JD_META, RESUME_META]
    )

    _, cited = _attribute_sources(
        "The candidate matches the role.\nSOURCES: S1, S2",
        {"metadatas": [JD_META, RESUME_META], "source_map": source_map},
    )

    assert {source["filename"] for source in cited} == {
        "jd.pdf",
        "resume.pdf",
    }


def test_retrieving_one_document_makes_the_other_uncitable(retrieval):
    """Attribution cannot over-cite what retrieval never returned."""
    retrieval(["jd"])

    result = search()

    assert list(result["source_map"]) == ["S1"]
    assert result["source_map"]["S1"]["filename"] == "jd.pdf"


def test_the_fallback_still_cites_everything_on_a_bad_declaration():
    """Unchanged on purpose, and pinned so the decision stays visible.

    Citing one document too many is a worse answer; dropping the document the
    answer actually rested on is a wrong one. Until the declaration is
    measured as reliable in production, the fallback stays.
    """
    _, source_map = _group_by_document(
        [JD_CHUNK, RESUME_PROJECT_A], [JD_META, RESUME_META]
    )

    _, cited = _attribute_sources(
        "An answer with no declaration at all.",
        {"metadatas": [JD_META, RESUME_META], "source_map": source_map},
    )

    assert len(cited) == 2
