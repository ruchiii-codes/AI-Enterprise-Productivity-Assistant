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

from server.config import settings
from server.services.rag import bm25_store, pgvector_service, search_service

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

    # By distance: 0.1, 0.9, 1.5, 1.7. Encounter order would have led with
    # "far". All four fit inside CONTEXT_CHUNKS, so this pins the ordering;
    # the budget itself is exercised in test_context_budget.py.
    assert result["documents"] == ["near", "mid", "far", "last"]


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

    assert result["documents"] == ["a", "b", "c", "d"]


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


# ------------------------------------------------- candidate breadth


def test_both_search_call_sites_request_the_wider_breadth(
    monkeypatch, retrieval_stubs
):
    """The guard that matters.

    Breadth is otherwise inherited from a top_k default in another module, so
    a silent regression there would narrow retrieval with nothing to catch it.
    One call for the expanded query, one for HyDE.
    """
    requested = []

    def record(query_embedding, top_k=None, user_id=None, conversation_id=None):
        requested.append(top_k)

        return copy.deepcopy(candidates([("a", 0.2)]))

    monkeypatch.setattr(search_service, "search_embeddings", record)
    monkeypatch.setattr(search_service, "rerank_documents", lambda **kwargs: [])

    search_service.search_documents(
        "Whose resume is this?", user_id=7, conversation_id=3
    )

    assert requested == [search_service.CANDIDATES_PER_QUERY] * 2
    assert search_service.CANDIDATES_PER_QUERY == 10


def test_the_postgres_path_receives_the_same_breadth(monkeypatch):
    """Whichever store answers, it must be asked for the same number."""
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    monkeypatch.setattr(pgvector_service, "is_available", lambda: True)

    seen = {}

    def record(query_embedding, top_k=None, user_id=None, conversation_id=None):
        seen["top_k"] = top_k

        return {}

    monkeypatch.setattr(pgvector_service, "search_embeddings", record)

    search_service._search(object(), user_id=7, conversation_id=3)

    assert seen["top_k"] == search_service.CANDIDATES_PER_QUERY


def test_the_prompt_is_capped_at_the_context_limit(
    monkeypatch, retrieval_stubs
):
    """Breadth is cheap, context is not: more candidates than slots."""
    total = search_service.CONTEXT_CHUNKS + 3
    pairs = [(f"chunk{index}", 0.1 * (index + 1)) for index in range(total)]

    monkeypatch.setattr(
        search_service,
        "search_embeddings",
        lambda *args, **kwargs: copy.deepcopy(candidates(pairs)),
    )
    monkeypatch.setattr(search_service, "rerank_documents", lambda **kwargs: [])

    result = search_service.search_documents(
        "Whose resume is this?", user_id=7, conversation_id=3
    )

    assert len(result["documents"]) == search_service.CONTEXT_CHUNKS
    assert result["documents"] == [
        f"chunk{index}" for index in range(search_service.CONTEXT_CHUNKS)
    ]


def test_duplicate_candidates_do_not_occupy_context_slots(
    monkeypatch, retrieval_stubs
):
    """A document mirrored twice stores each chunk at an identical distance.

    Those copies must not spend the prompt's slots on one another -- which is
    what happened in production once the resume and JD had each been mirrored
    twice.
    """
    pairs = [
        ("dup", 0.1),
        ("dup", 0.1),
        ("second", 0.3),
        ("third", 0.5),
        ("fourth", 0.7),
    ]

    monkeypatch.setattr(
        search_service,
        "search_embeddings",
        lambda *args, **kwargs: copy.deepcopy(candidates(pairs)),
    )
    monkeypatch.setattr(search_service, "rerank_documents", lambda **kwargs: [])

    result = search_service.search_documents(
        "Whose resume is this?", user_id=7, conversation_id=3
    )

    assert result["documents"] == ["dup", "second", "third", "fourth"]

    # The point of the test: the mirrored copy appears once, so it has not
    # spent two of the prompt's slots on itself.
    assert len(set(result["documents"])) == len(result["documents"])


# ------------------------------------------- the question as asked

# The question that failed in production, verbatim.
JD_QUESTION = "can you tell me JD company, and the exact JD title"

# A rewrite that has drifted onto the resume. Treated here as the condition to
# survive, not as a confirmed account of what the production rewriter returned
# -- the rewritten query is never logged, so that remains a hypothesis.
DRIFTED_REWRITE = "Alex Morgan employer company and job title"

JD_HEADER = "Solumn AI - Delivery Operations Lead - RL Training"
RESUME_ROLE = "Infosys Springboard - AI Intern (remote)"
RESUME_SKILLS = "Skills: Python, FastAPI, PostgreSQL"
RESUME_EDUCATION = "Education: B.E. Computer Engineering"


def result_for(pairs, filename):
    return {
        "documents": [[text for text, _ in pairs]],
        "metadatas": [[
            {
                "filename": filename,
                "chunk": index,
                "parent_id": index,
                "user_id": 7,
                "conversation_id": 3,
            }
            for index, (text, _) in enumerate(pairs)
        ]],
        "distances": [[distance for _, distance in pairs]],
    }


@pytest.fixture
def drifted(monkeypatch, retrieval_stubs):
    """Reproduces the production shape: JD question, resume-biased rewrite.

    The question as asked finds the JD header, but at a WORSE distance (0.9)
    than the three resume chunks the rewrites find (0.2, 0.3, 0.4) -- because
    distances to different query vectors are not comparable. A plain
    nearest-three sort would therefore drop the JD header entirely.

    Returns the list of (query, top_k) pairs the store was asked for.
    """
    searched = []

    monkeypatch.setattr(
        search_service,
        "rewrite_query",
        lambda query, history=None: DRIFTED_REWRITE,
    )
    monkeypatch.setattr(
        search_service,
        "generate_multi_queries",
        lambda query: [query, query + " details", query + " role"],
    )
    monkeypatch.setattr(
        search_service,
        "generate_hypothetical_document",
        lambda query: DRIFTED_REWRITE,
    )

    # The "embedding" is the query itself, so the store can tell them apart.
    monkeypatch.setattr(
        search_service, "generate_query_embedding", lambda query: query
    )

    def store(query_embedding, top_k=None, user_id=None, conversation_id=None):
        searched.append((query_embedding, top_k))

        if query_embedding == JD_QUESTION:
            return copy.deepcopy(result_for([(JD_HEADER, 0.9)], "jd.pdf"))

        return copy.deepcopy(
            result_for(
                [
                    (RESUME_ROLE, 0.2),
                    (RESUME_SKILLS, 0.3),
                    (RESUME_EDUCATION, 0.4),
                ],
                "resume.pdf",
            )
        )

    monkeypatch.setattr(search_service, "search_embeddings", store)
    monkeypatch.setattr(search_service, "rerank_documents", lambda **kwargs: [])

    return searched


def test_the_original_question_is_searched_despite_a_drifting_rewrite(drifted):
    """Every other signal derives from the rewrite; this is the anchor."""
    search_service.search_documents(
        JD_QUESTION, user_id=7, conversation_id=3
    )

    assert JD_QUESTION in [query for query, _ in drifted]


def test_the_rewrites_are_still_searched_alongside_it(drifted):
    """Follow-ups depend on the rewrite; it is added to, not replaced."""
    search_service.search_documents(
        JD_QUESTION, user_id=7, conversation_id=3
    )

    queries = [query for query, _ in drifted]

    assert DRIFTED_REWRITE in queries
    assert len(queries) > 2


def test_breadth_is_unchanged_on_every_search_including_the_new_one(drifted):
    search_service.search_documents(
        JD_QUESTION, user_id=7, conversation_id=3
    )

    assert {top_k for _, top_k in drifted} == {
        search_service.CANDIDATES_PER_QUERY
    }
    assert search_service.CANDIDATES_PER_QUERY == 10


def test_the_jd_header_reaches_the_context_despite_being_further_away(drifted):
    """The production failure, end to end.

    Merging, deduplication, ranking and the context budget must all leave the
    JD header in place even though three resume chunks are nearer.
    """
    result = search_service.search_documents(
        JD_QUESTION, user_id=7, conversation_id=3
    )

    # The reserved chunk leads, ahead of every nearer resume chunk.
    assert result["documents"][0] == JD_HEADER
    assert RESUME_ROLE in result["documents"]
    assert RESUME_SKILLS in result["documents"]

    # These four fit inside the budget, so nothing is evicted here; eviction
    # under pressure is covered by test_context_budget.py.
    assert len(result["documents"]) <= search_service.CONTEXT_CHUNKS

    # And it actually reaches the model.
    assert JD_HEADER in result["prompt"]


def test_sources_describe_the_chunks_that_were_sent(drifted):
    result = search_service.search_documents(
        JD_QUESTION, user_id=7, conversation_id=3
    )

    filenames = [metadata["filename"] for metadata in result["metadatas"]]

    assert "jd.pdf" in filenames
    assert "resume.pdf" in filenames


def test_the_reranker_scores_the_question_as_asked(monkeypatch, drifted):
    """BM25 only adds candidates; the reranker returns a subset, so ranking
    by the rewrite was a path to discarding a chunk found for the real
    question."""
    seen = {}

    def rerank(query=None, documents=None, top_k=None, min_score=None):
        seen["query"] = query

        return []

    monkeypatch.setattr(search_service, "rerank_documents", rerank)

    search_service.search_documents(
        JD_QUESTION, user_id=7, conversation_id=3
    )

    assert seen["query"] == JD_QUESTION


def test_an_unchanged_rewrite_does_not_cause_a_duplicate_search(
    monkeypatch, retrieval_stubs
):
    """dict.fromkeys collapses the original into the rewrites when identical."""
    searched = []

    def store(query_embedding, top_k=None, user_id=None, conversation_id=None):
        searched.append(query_embedding)

        return copy.deepcopy(candidates([("a", 0.2)]))

    monkeypatch.setattr(
        search_service, "generate_query_embedding", lambda query: query
    )
    monkeypatch.setattr(search_service, "search_embeddings", store)
    monkeypatch.setattr(search_service, "rerank_documents", lambda **kwargs: [])

    search_service.search_documents(
        "a question", user_id=7, conversation_id=3
    )

    # One dense search for the question, one for HyDE -- not three.
    assert len(searched) == 2


def test_the_jd_header_survives_a_reranker_that_excludes_it(
    monkeypatch, drifted
):
    """The gap this closes.

    The reservation used to live inside the `if not final_documents:` fallback,
    so it only ran when reranking rejected everything. Reranking returns a
    SUBSET -- when it does produce results, it can exclude the chunk the
    question as asked found, and the reservation never ran to save it. The
    cross-encoder is inert on this content in production, so this path is
    unexercised there; that is the reason to pin it.
    """
    monkeypatch.setattr(
        search_service,
        "rerank_documents",
        lambda **kwargs: [RESUME_ROLE, RESUME_SKILLS, RESUME_EDUCATION],
    )

    result = search_service.search_documents(
        JD_QUESTION, user_id=7, conversation_id=3
    )

    assert JD_HEADER in result["documents"]
    assert JD_HEADER in result["prompt"]
    assert len(result["documents"]) <= search_service.CONTEXT_CHUNKS


def test_the_reranked_order_is_kept_behind_the_reserved_slot(
    monkeypatch, drifted
):
    """Only the least relevant of the ranker's picks loses its place."""
    monkeypatch.setattr(
        search_service,
        "rerank_documents",
        lambda **kwargs: [RESUME_ROLE, RESUME_SKILLS, RESUME_EDUCATION],
    )

    result = search_service.search_documents(
        JD_QUESTION, user_id=7, conversation_id=3
    )

    # The reserved chunk leads; the ranker's own order follows it unchanged.
    assert result["documents"] == [
        JD_HEADER,
        RESUME_ROLE,
        RESUME_SKILLS,
        RESUME_EDUCATION,
    ]


def test_a_primary_chunk_already_present_is_still_promoted_to_the_front(
    monkeypatch, drifted
):
    """Reserved means leading, not merely surviving.

    The older contract was presence only: if the ranker's picks already held
    a primary chunk, nothing was owed and its position was left alone. That
    was adequate at three chunks, where surviving and leading were nearly the
    same thing. At seven it is not -- the chunk the user's own wording found
    could sit behind three nearer chunks from another document, which is not
    what a reserved slot should mean.
    """
    monkeypatch.setattr(
        search_service,
        "rerank_documents",
        lambda **kwargs: [RESUME_ROLE, JD_HEADER, RESUME_SKILLS],
    )

    result = search_service.search_documents(
        JD_QUESTION, user_id=7, conversation_id=3
    )

    assert result["documents"][0] == JD_HEADER

    # Everything else keeps the ranker's order behind it, and the chunk the
    # ranker left out fills the slot still going spare. This assertion used
    # to end at RESUME_SKILLS, when reranking was allowed to shrink the
    # context: three picks meant three chunks, and RESUME_EDUCATION was
    # discarded despite having passed the distance filter. Reranking now
    # orders the context rather than trimming it, so it is topped up to the
    # budget from distance order -- see the hybrid branch in search_service.
    assert result["documents"] == [
        JD_HEADER,
        RESUME_ROLE,
        RESUME_SKILLS,
        RESUME_EDUCATION,
    ]


def test_the_reserved_slot_introduces_no_duplicate(monkeypatch, drifted):
    """A primary chunk already present must not be prepended a second time."""
    monkeypatch.setattr(
        search_service,
        "rerank_documents",
        lambda **kwargs: [JD_HEADER, RESUME_ROLE, RESUME_SKILLS],
    )

    result = search_service.search_documents(
        JD_QUESTION, user_id=7, conversation_id=3
    )

    assert result["documents"].count(JD_HEADER) == 1
    assert len(result["documents"]) == len(set(result["documents"]))


def test_metadata_stays_aligned_after_the_reservation(monkeypatch, drifted):
    """Sources must still describe the chunks that were actually sent."""
    monkeypatch.setattr(
        search_service,
        "rerank_documents",
        lambda **kwargs: [RESUME_ROLE, RESUME_SKILLS, RESUME_EDUCATION],
    )

    result = search_service.search_documents(
        JD_QUESTION, user_id=7, conversation_id=3
    )

    assert len(result["metadatas"]) == len(result["documents"])
    assert [
        metadata["filename"] for metadata in result["metadatas"]
    ] == ["jd.pdf", "resume.pdf", "resume.pdf", "resume.pdf"]
