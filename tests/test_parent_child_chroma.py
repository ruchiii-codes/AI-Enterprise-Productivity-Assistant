"""Parent resolution, deduplication and distance alignment.

get_parent_documents is store-agnostic -- it works on the result shape, which
chroma_service and pgvector_service both produce -- so these cover retrieval
from either store.
"""

from server.services.rag.chroma_service import get_parent_documents


def test_get_parent_documents():
    results = {
        "documents": [[
            "child 1",
            "child 2",
            "child 3",
        ]],
        "metadatas": [[
            {
                "parent_id": 1,
                "parent": "parent 1",
            },
            {
                "parent_id": 1,
                "parent": "parent 1",
            },
            {
                "parent_id": 2,
                "parent": "parent 2",
            },
        ]],
    }

    result = get_parent_documents(results)

    assert result["documents"][0] == [
        "parent 1",
        "parent 2",
    ]


def test_two_documents_sharing_a_chunk_index_both_survive():
    """The bug this fixes.

    parent_id is the child's index inside its own document, so every document
    has a chunk 0. Keying deduplication on it dropped the second document's
    match entirely -- the answer could be in the store and never reach the
    prompt.
    """
    results = {
        "documents": [["from resume", "from report"]],
        "metadatas": [[
            {
                "parent_id": 0,
                "parent": "Ruchika Vispute, software engineer",
                "filename": "resume.pdf",
            },
            {
                "parent_id": 0,
                "parent": "Quarterly revenue was 4.7 million rupees",
                "filename": "report.pdf",
            },
        ]],
        "distances": [[0.41, 0.52]],
    }

    result = get_parent_documents(results)

    assert result["documents"][0] == [
        "Ruchika Vispute, software engineer",
        "Quarterly revenue was 4.7 million rupees",
    ]
    assert result["distances"][0] == [0.41, 0.52]


def test_several_children_of_one_parent_collapse_to_it_once():
    """Deduplication still has to do its job."""
    results = {
        "documents": [["child a", "child b", "child c"]],
        "metadatas": [[
            {"parent_id": 0, "parent": "the whole section"},
            {"parent_id": 1, "parent": "the whole section"},
            {"parent_id": 2, "parent": "a different section"},
        ]],
        "distances": [[0.10, 0.20, 0.30]],
    }

    result = get_parent_documents(results)

    assert result["documents"][0] == [
        "the whole section",
        "a different section",
    ]


def test_distances_stay_aligned_with_the_documents_they_scored():
    """The second half of the bug.

    distances used to be left untouched while documents and metadatas shrank.
    search_documents extends three parallel lists and zips them, so a chunk
    was then scored with a different chunk's distance and passed or failed the
    `< 1.8` filter on the wrong value.
    """
    results = {
        "documents": [["child a", "child b", "child c"]],
        "metadatas": [[
            {"parent_id": 0, "parent": "kept first"},
            {"parent_id": 1, "parent": "kept first"},
            {"parent_id": 2, "parent": "kept second"},
        ]],
        "distances": [[0.11, 0.22, 1.99]],
    }

    result = get_parent_documents(results)

    documents = result["documents"][0]
    metadatas = result["metadatas"][0]
    distances = result["distances"][0]

    assert len(documents) == len(metadatas) == len(distances) == 2

    # The surviving entry keeps the distance of the child that produced it,
    # and the 1.99 that would fail the filter stays attached to its own text.
    assert distances == [0.11, 1.99]
    assert documents == ["kept first", "kept second"]


def test_identical_text_in_two_documents_is_returned_once():
    """Deliberate: the same passage twice adds nothing to the prompt."""
    results = {
        "documents": [["child a", "child b"]],
        "metadatas": [[
            {"parent_id": 0, "parent": "shared boilerplate", "filename": "a.pdf"},
            {"parent_id": 0, "parent": "shared boilerplate", "filename": "b.pdf"},
        ]],
        "distances": [[0.31, 0.33]],
    }

    result = get_parent_documents(results)

    assert result["documents"][0] == ["shared boilerplate"]
    assert result["distances"][0] == [0.31]


def test_a_result_without_distances_is_handled():
    """Nothing in production builds one, but the original test did."""
    results = {
        "documents": [["child a"]],
        "metadatas": [[{"parent_id": 0, "parent": "the parent"}]],
    }

    result = get_parent_documents(results)

    assert result["documents"][0] == ["the parent"]
    assert "distances" not in result


def test_a_child_without_a_parent_falls_back_to_itself():
    results = {
        "documents": [["orphan child"]],
        "metadatas": [[{"parent_id": 0}]],
        "distances": [[0.5]],
    }

    result = get_parent_documents(results)

    assert result["documents"][0] == ["orphan child"]


def test_an_empty_result_is_returned_unchanged():
    """What both stores return when nothing matched."""
    results = {
        "documents": [[]],
        "metadatas": [[]],
        "distances": [[]],
    }

    result = get_parent_documents(results)

    assert result["documents"][0] == []
    assert result["distances"][0] == []


def test_a_missing_documents_key_is_returned_unchanged():
    assert get_parent_documents({}) == {}
    assert get_parent_documents(None) is None
