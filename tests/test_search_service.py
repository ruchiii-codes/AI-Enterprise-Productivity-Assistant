"""Retrieval must not lose a good semantic match to the reranker's floor.

rerank_documents drops anything scoring below min_score, and the cross-encoder
returns unbounded logits rather than probabilities: a correctly retrieved
document was measured at -11.0, far below the 0.1 floor. When that empties the
list, search_documents used to build an empty context and return prompt=None,
which the chat service reports as "I couldn't find any relevant information"
even though the answer is in the store.

Everything external is stubbed, so these tests make no network call and load no
model.
"""

import copy

import pytest

from server.services.rag import bm25_store, search_service

ANSWER = "Zephyr Industries reported quarterly revenue of 4.7 million rupees."

CHROMA_RESULT = {
    "documents": [[ANSWER]],
    "metadatas": [[
        {
            "parent_id": 0,
            "parent": ANSWER,
            "filename": "report.pdf",
            "user_id": 7,
            "conversation_id": 3,
        }
    ]],
    "distances": [[0.81]],
}


@pytest.fixture
def retrieval_stubs(monkeypatch):
    """Drive search_documents from canned values, with no models or network."""

    # Query expansion would otherwise call the LLM.
    monkeypatch.setattr(search_service, "rewrite_query", lambda query, history=None: query)
    monkeypatch.setattr(search_service, "generate_multi_queries", lambda query: [query])
    monkeypatch.setattr(
        search_service, "generate_hypothetical_document", lambda query: query
    )
    monkeypatch.setattr(search_service, "generate_query_embedding", lambda query: object())

    # A fresh copy per call: get_parent_documents mutates the result in place,
    # and search_documents queries once per expanded query plus once for HyDE.
    monkeypatch.setattr(
        search_service,
        "search_embeddings",
        lambda *args, **kwargs: copy.deepcopy(CHROMA_RESULT),
    )

    # Hybrid search is only reached when a BM25 index exists, which is the
    # state after any upload.
    monkeypatch.setattr(bm25_store, "bm25_index", object())
    monkeypatch.setattr(search_service, "bm25_search", lambda **kwargs: [])


def test_prompt_survives_when_reranking_rejects_everything(
    monkeypatch, retrieval_stubs
):
    """The failure this fixes: a relevant document, scored below the floor."""

    monkeypatch.setattr(search_service, "rerank_documents", lambda **kwargs: [])

    result = search_service.search_documents(
        "What quarterly revenue was reported?",
        user_id=7,
        conversation_id=3,
    )

    assert result["prompt"] is not None
    assert ANSWER in result["prompt"]
    assert result["documents"] == [ANSWER]


def test_reranked_order_is_kept_when_reranking_returns_documents(
    monkeypatch, retrieval_stubs
):
    """The fallback must not interfere when reranking works normally."""

    monkeypatch.setattr(search_service, "rerank_documents", lambda **kwargs: [ANSWER])

    result = search_service.search_documents(
        "What quarterly revenue was reported?",
        user_id=7,
        conversation_id=3,
    )

    assert result["prompt"] is not None
    assert result["documents"] == [ANSWER]


# ------------------------------------------------- fallback ordering


def candidates(pairs):
    """A store result holding several chunks, in the given order.

    `pairs` is (text, distance). The order is the order the chunks come back,
    which is deliberately not the order of their distances.
    """
    return {
        "documents": [[text for text, _ in pairs]],
        "metadatas": [[
            {
                "filename": f"doc-{text}.pdf",
                "chunk": index,
                "parent_id": index,
                "user_id": 7,
                "conversation_id": 3,
            }
            for index, (text, _) in enumerate(pairs)
        ]],
        "distances": [[distance for _, distance in pairs]],
    }


def test_the_fallback_keeps_the_nearest_three_not_the_first_three(
    monkeypatch, retrieval_stubs
):
    """The failure this fixes.

    The candidate lists are built in dict-insertion order across the
    multi-query searches and then HyDE, so slicing them took whichever chunks
    came back first. With two documents in one conversation competing for
    three slots, the chunk holding the answer was dropped often enough to look
    intermittent -- query expansion runs at the model's default temperature, so
    the encounter order differs on every request.
    """
    monkeypatch.setattr(
        search_service,
        "search_embeddings",
        lambda *args, **kwargs: copy.deepcopy(
            candidates([("far", 1.5), ("near", 0.1), ("mid", 0.9), ("last", 1.7)])
        ),
    )
    monkeypatch.setattr(search_service, "rerank_documents", lambda **kwargs: [])

    result = search_service.search_documents(
        "Whose resume is this?", user_id=7, conversation_id=3
    )

    # By distance: 0.1, 0.9, 1.5. Encounter order would have given far/near/mid
    # and dropped "mid"'s place to "far".
    assert result["documents"] == ["near", "mid", "far"]

    # "last" passes the 1.8 filter but is the furthest, so it loses its slot.
    assert "last" not in result["documents"]


def test_the_fallback_keeps_metadata_aligned_with_the_reordered_documents(
    monkeypatch, retrieval_stubs
):
    """Sources must describe the chunks that were actually sent."""
    monkeypatch.setattr(
        search_service,
        "search_embeddings",
        lambda *args, **kwargs: copy.deepcopy(
            candidates([("far", 1.5), ("near", 0.1), ("mid", 0.9)])
        ),
    )
    monkeypatch.setattr(search_service, "rerank_documents", lambda **kwargs: [])

    result = search_service.search_documents(
        "Whose resume is this?", user_id=7, conversation_id=3
    )

    assert [metadata["filename"] for metadata in result["metadatas"]] == [
        "doc-near.pdf",
        "doc-mid.pdf",
        "doc-far.pdf",
    ]


def test_equal_distances_keep_their_original_order(
    monkeypatch, retrieval_stubs
):
    """Ties must not raise and must not depend on comparing document text.

    Sorting indices with a distance-only key leans on Python's stable sort, so
    equally distant chunks stay in the order the store returned them.
    """
    monkeypatch.setattr(
        search_service,
        "search_embeddings",
        lambda *args, **kwargs: copy.deepcopy(
            candidates([("a", 0.5), ("b", 0.5), ("c", 0.5), ("d", 0.9)])
        ),
    )
    monkeypatch.setattr(search_service, "rerank_documents", lambda **kwargs: [])

    result = search_service.search_documents(
        "Whose resume is this?", user_id=7, conversation_id=3
    )

    assert result["documents"] == ["a", "b", "c"]


def test_fewer_candidates_than_three_are_all_kept(
    monkeypatch, retrieval_stubs
):
    monkeypatch.setattr(
        search_service,
        "search_embeddings",
        lambda *args, **kwargs: copy.deepcopy(
            candidates([("only", 1.4), ("nearer", 0.2)])
        ),
    )
    monkeypatch.setattr(search_service, "rerank_documents", lambda **kwargs: [])

    result = search_service.search_documents(
        "Whose resume is this?", user_id=7, conversation_id=3
    )

    assert result["documents"] == ["nearer", "only"]
