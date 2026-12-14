"""Retrieval must not depend on what happened earlier in the process.

Two failures reported in the third round of production testing, both tracked
to state that outlives a request.

BUG-04, the first attempt finding nothing. Reranking ran only on the hybrid
branch, which fires when `bm25_store.bm25_index is not None` -- a module
global, set by the last upload and lost on restart. When it fired, the
cross-encoder's fixed 0.1 floor decided how much context the model got, and
that floor is applied to unbounded logits: measured scores for a correctly
retrieved document ran from -11.5 to -11.0. The empty case already fell back
to distance order. The partial case did not, and it is the damaging one --
two or three chunks over the floor replaced the seven the distance filter had
accepted, so the model answered from a fragment. The same question asked
after a restart, with no index built yet, skipped the branch and answered
correctly from all seven. Whether retrieval worked depended on whether anyone
had uploaded a document since the process started.

BUG-05, citations for documents the answer never used. The BM25 index stored
only user and conversation ids against each chunk, no filename. A chunk only
BM25 found is absent from the semantic candidates, so that dict is the only
description of it there is -- and without a filename it reached the prompt as
"Untitled document" and the client as a bare "Source 2". The client keys its
source list on filename, so a missing one is not merely a blank label: it
cannot be deduplicated away either.

The fixes are that reranking orders the context without shrinking it, and
that the upload records the filename alongside the ids.
"""

import copy
from types import SimpleNamespace

import pytest

from server.services.rag import bm25_store, document_processor, search_service

QUESTION = "what is the candidate's name"

RESUME_NAME = "ALEX MORGAN - AI Engineer"
RESUME_SKILLS = "Skills: Python, FastAPI, PostgreSQL"
RESUME_EDUCATION = "Education: B.E. Computer Engineering"
RESUME_PROJECTS = "Projects: WorkMind, a RAG assistant"

RESUME_META = {"filename": "resume.pdf", "user_id": 7, "conversation_id": 3}

# Nearest first, so that distance order and the order below agree.
CANDIDATES = [
    (RESUME_NAME, 0.2),
    (RESUME_SKILLS, 0.3),
    (RESUME_EDUCATION, 0.4),
    (RESUME_PROJECTS, 0.5),
]


def semantic(pairs):
    """A store result in the shape both Chroma and pgvector return."""
    return {
        "documents": [[document for document, _ in pairs]],
        "metadatas": [[RESUME_META for _ in pairs]],
        "distances": [[distance for _, distance in pairs]],
    }


@pytest.fixture
def retrieval(monkeypatch):
    """Four resume chunks, all inside the distance filter. No models."""
    monkeypatch.setattr(
        search_service,
        "_search",
        lambda *args, **kwargs: copy.deepcopy(semantic(CANDIDATES)),
    )
    monkeypatch.setattr(
        search_service, "get_parent_documents", lambda found: found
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
    monkeypatch.setattr(search_service, "bm25_search", lambda **kwargs: [])


def ranks(monkeypatch, picks):
    """Make the cross-encoder return exactly `picks`, and build an index."""
    monkeypatch.setattr(bm25_store, "bm25_index", object())
    monkeypatch.setattr(
        search_service,
        "rerank_documents",
        lambda query, documents, top_k, min_score: list(picks),
    )


def search():
    return search_service.search_documents(
        QUESTION, user_id=7, conversation_id=3
    )


# ---------------------------------- BUG-04: ranking orders, never shrinks


def test_a_partial_rerank_keeps_every_chunk_the_filter_accepted(
    monkeypatch, retrieval
):
    """The reported failure, at its cause.

    One chunk over an arbitrary floor used to mean a context of one, with the
    other three discarded despite having passed the distance filter.
    """
    ranks(monkeypatch, [RESUME_EDUCATION])

    documents = search()["documents"]

    assert len(documents) == 4
    assert set(documents) == {
        RESUME_NAME,
        RESUME_SKILLS,
        RESUME_EDUCATION,
        RESUME_PROJECTS,
    }


def test_the_rankers_pick_leads_everything_but_the_reserved_slot(
    monkeypatch, retrieval
):
    """Ordering is the signal reranking is kept for.

    The front of the context is not the ranker's to give: the chunk the
    question as asked found nearest is promoted there, which is existing
    behaviour and unchanged. Here that is the resume header, so the ranker's
    pick leads the rest.
    """
    ranks(monkeypatch, [RESUME_EDUCATION])

    documents = search()["documents"]

    assert documents[0] == RESUME_NAME
    assert documents[1] == RESUME_EDUCATION


def test_the_topped_up_chunks_follow_in_distance_order(monkeypatch, retrieval):
    ranks(monkeypatch, [RESUME_PROJECTS])

    assert search()["documents"] == [
        # Reserved: nearest chunk the question as asked found.
        RESUME_NAME,
        # The ranker's pick.
        RESUME_PROJECTS,
        # Topped up, nearest first.
        RESUME_SKILLS,
        RESUME_EDUCATION,
    ]


def test_an_empty_rerank_still_gives_distance_order(monkeypatch, retrieval):
    """Previously the only case handled, and it must keep working."""
    ranks(monkeypatch, [])

    assert search()["documents"] == [
        RESUME_NAME,
        RESUME_SKILLS,
        RESUME_EDUCATION,
        RESUME_PROJECTS,
    ]


def test_a_full_rerank_is_left_exactly_as_the_ranker_ordered_it(
    monkeypatch, retrieval
):
    """Topping up must not reorder a ranking that needed no help.

    Only the reserved slot moves, as it did before this change.
    """
    ranks(
        monkeypatch,
        [RESUME_PROJECTS, RESUME_EDUCATION, RESUME_SKILLS, RESUME_NAME],
    )

    assert search()["documents"] == [
        RESUME_NAME,
        RESUME_PROJECTS,
        RESUME_EDUCATION,
        RESUME_SKILLS,
    ]


def test_the_budget_is_still_the_ceiling(monkeypatch, retrieval):
    ranks(monkeypatch, [RESUME_EDUCATION])

    assert len(search()["documents"]) <= search_service.CONTEXT_CHUNKS


def test_topping_up_introduces_no_duplicate(monkeypatch, retrieval):
    """The ranker's picks are already in the pool it was given."""
    ranks(monkeypatch, [RESUME_SKILLS, RESUME_NAME])

    documents = search()["documents"]

    assert len(documents) == len(set(documents))


def test_metadata_still_matches_the_context_after_topping_up(
    monkeypatch, retrieval
):
    """Everything downstream zips these two lists together."""
    ranks(monkeypatch, [RESUME_EDUCATION])

    result = search()

    assert len(result["metadatas"]) == len(result["documents"])
    assert all(
        metadata["filename"] == "resume.pdf"
        for metadata in result["metadatas"]
    )


# ------------------- BUG-04: the same question, index or no index

# The invariant the intermittency broke. A module global set by the last
# upload must not decide what the model is shown.


def test_a_partial_rerank_matches_the_no_index_context(monkeypatch, retrieval):
    """With an index and a selective ranker, against no index at all."""
    ranks(monkeypatch, [RESUME_EDUCATION])
    with_index = search()["documents"]

    monkeypatch.setattr(bm25_store, "bm25_index", None)
    without_index = search()["documents"]

    assert set(with_index) == set(without_index)
    assert len(with_index) == len(without_index)


def test_a_restart_does_not_change_which_documents_are_retrievable(
    monkeypatch, retrieval
):
    """What a user experiences as "it worked the second time"."""
    ranks(monkeypatch, [RESUME_SKILLS])
    before = set(search()["documents"])

    # A restart clears the module globals; nothing has been uploaded since.
    monkeypatch.setattr(bm25_store, "bm25_index", None)
    after = set(search()["documents"])

    assert before == after
    assert RESUME_NAME in before, "the chunk holding the answer was dropped"


# ------------------------- BUG-05: a BM25 chunk knows its own document


def test_the_upload_records_a_filename_against_every_bm25_chunk(monkeypatch):
    """Without this the chunk is citable only as "Untitled document"."""
    prepared = _upload(monkeypatch, chunks=["one", "two", "three"])

    assert prepared == [
        {"filename": "resume.pdf", "user_id": 7, "conversation_id": 3},
        {"filename": "resume.pdf", "user_id": 7, "conversation_id": 3},
        {"filename": "resume.pdf", "user_id": 7, "conversation_id": 3},
    ]


def test_the_recorded_filename_is_what_the_user_uploaded(monkeypatch):
    """The display name, not the generated name the file has on disk."""
    prepared = _upload(monkeypatch, chunks=["one"])

    assert prepared[0]["filename"] == "resume.pdf"


def test_the_scoping_ids_are_still_recorded(monkeypatch):
    """bm25_search filters on these; losing them would leak across users."""
    prepared = _upload(monkeypatch, chunks=["one"])

    assert prepared[0]["user_id"] == 7
    assert prepared[0]["conversation_id"] == 3


def test_a_bm25_chunk_is_cited_as_its_own_document(monkeypatch, retrieval):
    """End to end from the index to the label the model is offered."""
    monkeypatch.setattr(bm25_store, "bm25_index", object())
    monkeypatch.setattr(
        search_service,
        "bm25_search",
        lambda **kwargs: [
            (
                "Solumn AI - Delivery Operations Lead",
                {"filename": "jd.pdf", "user_id": 7, "conversation_id": 3},
            )
        ],
    )
    monkeypatch.setattr(
        search_service,
        "rerank_documents",
        lambda query, documents, top_k, min_score: documents[:top_k],
    )

    result = search()

    filenames = {
        metadata.get("filename")
        for metadata in result["source_map"].values()
    }

    assert filenames == {"resume.pdf", "jd.pdf"}
    assert "Untitled document" not in result["prompt"]


def _upload(monkeypatch, chunks):
    """Run process_document with every I/O boundary stubbed out.

    Returns what it wrote to bm25_store.document_metadata, which is the only
    thing under test here -- the index itself, the embeddings and both stores
    are somebody else's contract.
    """
    monkeypatch.setattr(
        document_processor,
        "save_uploaded_file",
        lambda file, user_id: ("/tmp/generated-name.pdf", "resume.pdf", "key"),
    )
    monkeypatch.setattr(
        document_processor, "extract_text_from_pdf", lambda path: "text"
    )
    monkeypatch.setattr(document_processor, "clean_text", lambda text: text)
    monkeypatch.setattr(
        document_processor,
        "create_parent_child_chunks",
        lambda text: [
            {"child": chunk, "parent": f"parent of {chunk}"}
            for chunk in chunks
        ],
    )
    monkeypatch.setattr(
        document_processor, "create_bm25_index", lambda chunks: object()
    )
    monkeypatch.setattr(
        document_processor,
        "generate_embeddings",
        lambda chunks: [[0.0] for _ in chunks],
    )
    monkeypatch.setattr(
        document_processor, "store_embeddings", lambda **kwargs: None
    )
    monkeypatch.setattr(
        document_processor, "_mirror_to_postgres", lambda **kwargs: None
    )
    monkeypatch.setattr(
        document_processor, "get_collection_count", lambda: len(chunks)
    )

    # Reading the page count is the one call that opens the file itself.
    monkeypatch.setattr(
        document_processor,
        "PdfReader",
        lambda path: SimpleNamespace(pages=[object()]),
    )

    monkeypatch.setattr(bm25_store, "document_metadata", [])

    document_processor.process_document(
        file=object(),
        user_id=7,
        conversation_id=3,
    )

    return bm25_store.document_metadata
