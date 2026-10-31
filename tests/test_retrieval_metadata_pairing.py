"""A chunk and its metadata must never come apart.

Metadata used to be recovered at the end of retrieval by looking each chunk's
text up among the semantic candidates. BM25 contributes chunks from its own
index -- a different list entirely -- so those lookups missed, and the
unmatched entries were filtered out. That left the metadata list SHORTER than
the document list, and the two are zipped downstream to label the context, so
one missing entry shifted every chunk after it onto the wrong document's
citation and silently dropped the last one.

Demonstrated before the fix:

    documents: 3  metadatas: 2
      S1 -> 'resume.pdf'  text='resume chunk'
      S2 -> 'jd.pdf'      text='bm25-only chunk'   <- wrong document

The job description's own chunk vanished from the context while a BM25 chunk
was confidently attributed to it. Wrong citations are worse than imprecise
ones, which is what the attribution work set out to fix in the first place.
"""

import copy

import pytest

from server.services.rag import bm25_store, search_service
from server.services.rag.bm25_service import bm25_search

QUESTION = "what does the candidate do"

RESUME_CHUNK = "RUCHIKA VISPUTE - AI Engineer"
RESUME_SECOND = "Skills: Python, FastAPI, PostgreSQL"
JD_CHUNK = "Solumn AI - Delivery Operations Lead"

RESUME_META = {"filename": "resume.pdf", "user_id": 7, "conversation_id": 3}
JD_META = {"filename": "jd.pdf", "user_id": 7, "conversation_id": 3}


def semantic(pairs):
    """A store result in the shape both Chroma and pgvector return."""
    return {
        "documents": [[document for document, _, _ in pairs]],
        "metadatas": [[metadata for _, metadata, _ in pairs]],
        "distances": [[distance for _, _, distance in pairs]],
    }


@pytest.fixture
def retrieval(monkeypatch):
    """Semantic search returns resume chunks and nothing else."""
    results = semantic(
        [
            (RESUME_CHUNK, RESUME_META, 0.2),
            (RESUME_SECOND, RESUME_META, 0.4),
        ]
    )

    monkeypatch.setattr(
        search_service,
        "_search",
        lambda *args, **kwargs: copy.deepcopy(results),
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


@pytest.fixture
def bm25_adds_the_jd(monkeypatch, retrieval):
    """BM25 contributes a chunk from a document semantic search missed.

    The review scenario exactly: the chunk is not among the semantic
    candidates, so its metadata exists only in the BM25 index.
    """
    monkeypatch.setattr(bm25_store, "bm25_index", object())
    monkeypatch.setattr(
        search_service,
        "bm25_search",
        lambda **kwargs: [(JD_CHUNK, JD_META)],
    )
    # Identity ranking: keep whatever the hybrid pool holds, in order.
    monkeypatch.setattr(
        search_service,
        "rerank_documents",
        lambda query, documents, top_k, min_score: documents[:top_k],
    )


# ------------------------------------------------- the reported scenario


def test_documents_and_metadata_are_the_same_length(bm25_adds_the_jd):
    """The invariant. Everything downstream zips these two lists."""
    result = search_service.search_documents(
        QUESTION, user_id=7, conversation_id=3
    )

    assert len(result["metadatas"]) == len(result["documents"])


def test_the_bm25_chunk_keeps_its_own_metadata(bm25_adds_the_jd):
    """It must not inherit the filename of a neighbouring resume chunk."""
    result = search_service.search_documents(
        QUESTION, user_id=7, conversation_id=3
    )

    pairing = dict(zip(result["documents"], result["metadatas"]))

    assert pairing[JD_CHUNK]["filename"] == "jd.pdf"
    assert pairing[RESUME_CHUNK]["filename"] == "resume.pdf"


def test_the_bm25_chunk_is_not_dropped(bm25_adds_the_jd):
    result = search_service.search_documents(
        QUESTION, user_id=7, conversation_id=3
    )

    assert JD_CHUNK in result["documents"]
    assert JD_CHUNK in result["prompt"]


def test_both_documents_are_attributable(bm25_adds_the_jd):
    """Source attribution must offer the model one label per document."""
    result = search_service.search_documents(
        QUESTION, user_id=7, conversation_id=3
    )

    filenames = {
        metadata.get("filename")
        for metadata in result["source_map"].values()
    }

    assert filenames == {"resume.pdf", "jd.pdf"}


def test_each_label_maps_to_the_document_it_names(bm25_adds_the_jd):
    """S1/S2 must not be crossed over."""
    result = search_service.search_documents(
        QUESTION, user_id=7, conversation_id=3
    )

    for identifier, metadata in result["source_map"].items():
        filename = metadata.get("filename")
        block = result["prompt"].split(f"[{identifier}]")[1]

        if filename == "jd.pdf":
            assert JD_CHUNK in block
        else:
            assert RESUME_CHUNK in block or RESUME_SECOND in block


# ------------------------------------------------------------ other shapes


def test_semantic_only_path_keeps_the_lists_paired(retrieval, monkeypatch):
    """The branch with no BM25 at all."""
    monkeypatch.setattr(bm25_store, "bm25_index", None)

    result = search_service.search_documents(
        QUESTION, user_id=7, conversation_id=3
    )

    assert len(result["metadatas"]) == len(result["documents"])
    assert all(
        metadata["filename"] == "resume.pdf"
        for metadata in result["metadatas"]
    )


def test_duplicate_chunks_do_not_break_the_pairing(monkeypatch, retrieval):
    """The same text from both paths resolves to one entry, not two."""
    monkeypatch.setattr(bm25_store, "bm25_index", object())
    monkeypatch.setattr(
        search_service,
        "bm25_search",
        # BM25 returns a chunk semantic search already found, with the
        # thinner metadata the index stores.
        lambda **kwargs: [(RESUME_CHUNK, {"user_id": 7})],
    )
    monkeypatch.setattr(
        search_service,
        "rerank_documents",
        lambda query, documents, top_k, min_score: documents[:top_k],
    )

    result = search_service.search_documents(
        QUESTION, user_id=7, conversation_id=3
    )

    assert result["documents"].count(RESUME_CHUNK) == 1
    assert len(result["metadatas"]) == len(result["documents"])

    pairing = dict(zip(result["documents"], result["metadatas"]))

    # The semantic entry wins: it is the one carrying the filename.
    assert pairing[RESUME_CHUNK]["filename"] == "resume.pdf"


def test_bm25_chunk_without_a_filename_is_still_paired(
    monkeypatch, retrieval
):
    """The real BM25 index stores no filename at all."""
    monkeypatch.setattr(bm25_store, "bm25_index", object())
    monkeypatch.setattr(
        search_service,
        "bm25_search",
        lambda **kwargs: [("orphan chunk", {"user_id": 7})],
    )
    monkeypatch.setattr(
        search_service,
        "rerank_documents",
        lambda query, documents, top_k, min_score: documents[:top_k],
    )

    result = search_service.search_documents(
        QUESTION, user_id=7, conversation_id=3
    )

    assert len(result["metadatas"]) == len(result["documents"])
    assert "orphan chunk" in result["documents"]

    pairing = dict(zip(result["documents"], result["metadatas"]))

    # Grouped as untitled rather than attributed to the resume.
    assert pairing["orphan chunk"].get("filename") is None


def test_reservation_preserves_the_pairing(monkeypatch, bm25_adds_the_jd):
    """Promotion reorders documents; metadata must follow."""
    result = search_service.search_documents(
        QUESTION, user_id=7, conversation_id=3
    )

    assert len(result["metadatas"]) == len(result["documents"])

    pairing = dict(zip(result["documents"], result["metadatas"]))

    for document, metadata in pairing.items():
        if document == JD_CHUNK:
            assert metadata["filename"] == "jd.pdf"
        else:
            assert metadata["filename"] == "resume.pdf"


def test_reranker_rejecting_everything_keeps_the_pairing(
    monkeypatch, bm25_adds_the_jd
):
    """The fallback path builds its own selection."""
    monkeypatch.setattr(
        search_service,
        "rerank_documents",
        lambda query, documents, top_k, min_score: [],
    )

    result = search_service.search_documents(
        QUESTION, user_id=7, conversation_id=3
    )

    assert len(result["metadatas"]) == len(result["documents"])


# ---------------------------------------------------- bm25_service itself


def test_bm25_search_returns_chunks_paired_with_their_metadata():
    """The source of the bug: it used to return bare text."""

    class FakeBM25:
        def get_scores(self, tokens):
            return [0.1, 0.9]

    chunks = ["first chunk", "second chunk"]
    metadata = [
        {"filename": "a.pdf", "user_id": 7, "conversation_id": 3},
        {"filename": "b.pdf", "user_id": 7, "conversation_id": 3},
    ]

    found = bm25_search(
        query="a query",
        bm25=FakeBM25(),
        chunks=chunks,
        metadata=metadata,
        top_k=2,
        user_id=7,
        conversation_id=3,
    )

    # Highest score first, each chunk with its OWN metadata.
    assert found == [
        ("second chunk", metadata[1]),
        ("first chunk", metadata[0]),
    ]


def test_bm25_search_scoping_still_filters_other_users():
    class FakeBM25:
        def get_scores(self, tokens):
            return [0.9, 0.1]

    found = bm25_search(
        query="a query",
        bm25=FakeBM25(),
        chunks=["mine", "theirs"],
        metadata=[
            {"filename": "a.pdf", "user_id": 7, "conversation_id": 3},
            {"filename": "b.pdf", "user_id": 8, "conversation_id": 3},
        ],
        top_k=5,
        user_id=7,
        conversation_id=3,
    )

    assert [chunk for chunk, _ in found] == ["mine"]
