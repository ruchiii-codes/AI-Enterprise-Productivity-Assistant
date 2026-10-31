"""Both retrieval branches must send the same amount of context.

The BM25 branch reranked down to CONTEXT_CHUNKS. The semantic-only branch
truncated nothing and sent every chunk that passed the distance filter. Since
the BM25 index lives in module globals and is lost on every restart, which
branch ran -- and therefore how much context the model saw -- depended on
whether anyone had uploaded a document since the last deployment.

That is not a theoretical difference. "What is the candidate's name?" failed
when three chunks reached the prompt and succeeded when seven did, with no
code change in between: a restart had emptied the BM25 index.
"""

import pytest

from server.services.rag import bm25_store, search_service

QUESTION = "a question"


@pytest.fixture
def many_chunks(monkeypatch):
    """More near-identical candidates than the budget allows."""
    total = search_service.CANDIDATES_PER_QUERY

    documents = [f"chunk {index}" for index in range(total)]
    metadatas = [
        {"filename": "resume.pdf", "chunk": index} for index in range(total)
    ]
    # Ascending, so the expected selection is the first CONTEXT_CHUNKS.
    distances = [0.1 * index for index in range(total)]

    def fake_search(*args, **kwargs):
        return {
            "documents": [list(documents)],
            "metadatas": [list(metadatas)],
            "distances": [list(distances)],
        }

    monkeypatch.setattr(search_service, "_search", fake_search)
    monkeypatch.setattr(
        search_service, "get_parent_documents", lambda results: results
    )
    monkeypatch.setattr(
        search_service, "generate_query_embedding", lambda text: [0.0]
    )
    monkeypatch.setattr(
        search_service, "rewrite_query", lambda query, history=None: query
    )
    monkeypatch.setattr(
        search_service, "generate_multi_queries", lambda query: []
    )
    monkeypatch.setattr(
        search_service, "generate_hypothetical_document", lambda query: query
    )

    return documents


def test_semantic_only_branch_respects_the_budget(many_chunks, monkeypatch):
    """The branch that previously sent everything."""
    monkeypatch.setattr(bm25_store, "bm25_index", None)

    result = search_service.search_documents(QUESTION)

    assert len(result["documents"]) == search_service.CONTEXT_CHUNKS


def test_semantic_only_branch_takes_the_nearest(many_chunks, monkeypatch):
    """By distance, not by the order chunks were encountered."""
    monkeypatch.setattr(bm25_store, "bm25_index", None)

    result = search_service.search_documents(QUESTION)

    assert result["documents"] == many_chunks[: search_service.CONTEXT_CHUNKS]


def test_metadata_stays_aligned_with_the_truncated_documents(
    many_chunks, monkeypatch
):
    monkeypatch.setattr(bm25_store, "bm25_index", None)

    result = search_service.search_documents(QUESTION)

    assert len(result["metadatas"]) == len(result["documents"])
    assert [m["chunk"] for m in result["metadatas"]] == list(
        range(search_service.CONTEXT_CHUNKS)
    )


def test_both_branches_agree_on_the_budget(many_chunks, monkeypatch):
    """The regression that let context size depend on a restart."""
    monkeypatch.setattr(bm25_store, "bm25_index", None)
    semantic_only = search_service.search_documents(QUESTION)

    monkeypatch.setattr(bm25_store, "bm25_index", object())
    monkeypatch.setattr(bm25_store, "document_chunks", [])
    monkeypatch.setattr(bm25_store, "document_metadata", [])
    monkeypatch.setattr(search_service, "bm25_search", lambda **kwargs: [])
    monkeypatch.setattr(
        search_service,
        "rerank_documents",
        lambda query, documents, top_k, min_score: documents[:top_k],
    )

    hybrid = search_service.search_documents(QUESTION)

    assert len(semantic_only["documents"]) == len(hybrid["documents"])


def test_budget_is_seven():
    """Pinned: three could not hold a two-document conversation."""
    assert search_service.CONTEXT_CHUNKS == 7


# ------------------------------------------- the reservation, under pressure

# A chunk the question as asked finds, deliberately the furthest away so that
# nothing but the reservation can keep it in the context.
FURTHEST = "jd header, found by the question as asked"


@pytest.fixture
def primary_is_furthest(monkeypatch):
    """The production shape: a drifted rewrite outranks the real question.

    The question as asked finds one chunk, far away. The rewrite -- which has
    drifted onto the other document -- finds a full budget of nearer ones.
    The distances are not comparable (each was measured against a different
    query vector), so by distance alone the chunk the user's own wording
    found is cut. Only the reservation keeps it.
    """
    total = search_service.CONTEXT_CHUNKS + 3

    near = [f"chunk {index}" for index in range(total)]

    def fake_search(embedding, *args, **kwargs):
        if embedding == QUESTION:
            return {
                "documents": [[FURTHEST]],
                "metadatas": [[{"filename": "jd.pdf"}]],
                "distances": [[1.7]],
            }

        return {
            "documents": [list(near)],
            "metadatas": [
                [
                    {"filename": "resume.pdf", "chunk": index}
                    for index in range(total)
                ]
            ],
            "distances": [[0.1 * index for index in range(total)]],
        }

    monkeypatch.setattr(search_service, "_search", fake_search)
    monkeypatch.setattr(
        search_service, "get_parent_documents", lambda results: results
    )
    # The text stands in for its own embedding, so fake_search can tell which
    # query it is answering.
    monkeypatch.setattr(
        search_service, "generate_query_embedding", lambda text: text
    )
    monkeypatch.setattr(
        search_service, "rewrite_query", lambda query, history=None: "drifted"
    )
    monkeypatch.setattr(
        search_service, "generate_multi_queries", lambda query: ["drifted"]
    )
    monkeypatch.setattr(
        search_service, "generate_hypothetical_document", lambda query: "hyde"
    )
    monkeypatch.setattr(bm25_store, "bm25_index", None)

    return near


def test_reservation_keeps_the_header_despite_the_budget(primary_is_furthest):
    """The furthest chunk would be cut by distance; reservation saves it."""
    result = search_service.search_documents(QUESTION)

    assert FURTHEST in result["documents"]
    assert FURTHEST in result["prompt"]


def test_reservation_puts_the_header_first(primary_is_furthest):
    result = search_service.search_documents(QUESTION)

    assert result["documents"][0] == FURTHEST


def test_reservation_never_exceeds_the_budget(primary_is_furthest):
    """Promotion reorders and truncates; it must not grow the context."""
    result = search_service.search_documents(QUESTION)

    assert len(result["documents"]) == search_service.CONTEXT_CHUNKS


def test_reservation_introduces_no_duplicate(primary_is_furthest):
    result = search_service.search_documents(QUESTION)

    assert result["documents"].count(FURTHEST) == 1
    assert len(set(result["documents"])) == len(result["documents"])


def test_reservation_keeps_metadata_aligned(primary_is_furthest):
    """Sources must describe the chunks actually sent, after reordering."""
    result = search_service.search_documents(QUESTION)

    assert len(result["metadatas"]) == len(result["documents"])
    assert result["metadatas"][0]["filename"] == "jd.pdf"


def test_the_least_relevant_chunk_loses_its_place(primary_is_furthest):
    """Something must give: the promoted chunk costs the last slot."""
    result = search_service.search_documents(QUESTION)

    budget = search_service.CONTEXT_CHUNKS

    # The nearest budget-1 chunks follow the reserved one.
    assert result["documents"][1:] == [
        f"chunk {index}" for index in range(budget - 1)
    ]
    assert f"chunk {budget - 1}" not in result["documents"]
