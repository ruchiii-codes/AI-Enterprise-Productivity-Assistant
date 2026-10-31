"""Source attribution: what the answer used, not what retrieval found.

Sources were reported as every document that reached the context, so a
question answered entirely from a resume still listed an unrelated job
description underneath it. The model now declares which labels it used and
the chat service resolves them.

The rule these tests exist to defend is the fallback: attribution may make
citations more precise, but it is never allowed to make them worse. Every
failure mode -- no declaration, a malformed one, invented identifiers --
must return the full retrieved list, exactly as before the feature existed.
"""

from server.services.agents.chat_service import _attribute_sources
from server.services.rag.prompt_service import (
    NOT_FOUND_RESPONSE,
    build_prompt,
    parse_declared_sources,
)
from server.services.rag.search_service import _group_by_document

RESUME = {"filename": "Ruchika_Vispute_AI_Engineer.pdf", "chunk": 0}
JD = {"filename": "JD_Delivery_Operations_Lead.pdf", "chunk": 0}


def results_for(*metadatas):
    """A retrieval result holding one chunk per document, labelled S1..Sn."""
    documents = [f"content of {m['filename']}" for m in metadatas]
    _, source_map = _group_by_document(documents, list(metadatas))

    return {"metadatas": list(metadatas), "source_map": source_map}


# --------------------------------------------------------------- grouping


def test_chunks_of_one_document_collapse_to_a_single_label():
    documents = ["header chunk", "skills chunk", "projects chunk"]
    metadatas = [RESUME, RESUME, RESUME]

    sources, source_map = _group_by_document(documents, metadatas)

    assert len(sources) == 1
    assert list(source_map) == ["S1"]
    for chunk in documents:
        assert chunk in sources[0]["text"]


def test_two_documents_get_distinct_labels():
    sources, source_map = _group_by_document(
        ["resume text", "jd text"], [RESUME, JD]
    )

    assert [source["id"] for source in sources] == ["S1", "S2"]
    assert source_map["S1"]["filename"] == RESUME["filename"]
    assert source_map["S2"]["filename"] == JD["filename"]


def test_chunk_without_a_filename_is_still_citable():
    """It is evidence; it must not become uncitable."""
    sources, source_map = _group_by_document(["orphan"], [{}])

    assert len(sources) == 1
    assert source_map["S1"] == {}


# ------------------------------------------------------- resume-only answer


def test_resume_only_answer_cites_only_the_resume():
    """The reported bug: both PDFs shown for a resume-only answer."""
    answer, sources = _attribute_sources(
        "Ruchika Vispute is an AI Engineer.\nSOURCES: S1",
        results_for(RESUME, JD),
    )

    assert answer == "Ruchika Vispute is an AI Engineer."
    assert [source["filename"] for source in sources] == [RESUME["filename"]]


def test_the_declaration_never_reaches_the_user():
    answer, _ = _attribute_sources(
        "An answer.\n\nSOURCES: S1", results_for(RESUME)
    )

    assert "SOURCES" not in answer


# -------------------------------------------------- answer using both PDFs


def test_answer_drawing_on_both_documents_cites_both():
    answer, sources = _attribute_sources(
        "The candidate matches the role.\nSOURCES: S1, S2",
        results_for(RESUME, JD),
    )

    assert answer == "The candidate matches the role."
    assert {source["filename"] for source in sources} == {
        RESUME["filename"],
        JD["filename"],
    }


def test_citation_order_follows_the_declaration():
    _, sources = _attribute_sources(
        "An answer.\nSOURCES: S2, S1", results_for(RESUME, JD)
    )

    assert [source["filename"] for source in sources] == [
        JD["filename"],
        RESUME["filename"],
    ]


# ----------------------------------------------------------- invalid input


def test_invented_identifier_is_discarded_but_valid_ones_survive():
    """S9 was never in the context; S1 was."""
    _, sources = _attribute_sources(
        "An answer.\nSOURCES: S1, S9", results_for(RESUME, JD)
    )

    assert [source["filename"] for source in sources] == [RESUME["filename"]]


def test_only_invented_identifiers_falls_back_to_everything():
    results = results_for(RESUME, JD)

    _, sources = _attribute_sources("An answer.\nSOURCES: S9", results)

    assert sources == results["metadatas"]


def test_malformed_declaration_falls_back():
    results = results_for(RESUME, JD)

    _, sources = _attribute_sources(
        "An answer.\nSOURCES: the resume, obviously", results
    )

    assert sources == results["metadatas"]


# ---------------------------------------------------------------- fallback


def test_missing_declaration_keeps_every_citation():
    """A model that ignores the instruction must cost us nothing."""
    results = results_for(RESUME, JD)

    answer, sources = _attribute_sources("A bare answer.", results)

    assert answer == "A bare answer."
    assert sources == results["metadatas"]


def test_answer_that_is_only_a_declaration_is_left_alone():
    results = results_for(RESUME)

    answer, sources = _attribute_sources("SOURCES: S1", results)

    assert answer == "SOURCES: S1"
    assert sources == results["metadatas"]


def test_refusal_cites_nothing_even_when_chunks_were_retrieved():
    _, sources = _attribute_sources(
        NOT_FOUND_RESPONSE, results_for(RESUME, JD)
    )

    assert sources == []


def test_refusal_with_a_declaration_still_cites_nothing():
    _, sources = _attribute_sources(
        f"{NOT_FOUND_RESPONSE}\nSOURCES: S1", results_for(RESUME)
    )

    assert sources == []


def test_answer_quoting_the_refusal_keeps_its_citations():
    """Exact match, not substring."""
    results = results_for(RESUME)

    _, sources = _attribute_sources(
        f'The system replies "{NOT_FOUND_RESPONSE}" when context is thin.',
        results,
    )

    assert sources == results["metadatas"]


def test_direct_llm_turn_has_no_sources_and_does_not_crash():
    answer, sources = _attribute_sources(
        "A general answer.", {"metadatas": [], "source_map": {}}
    )

    assert answer == "A general answer."
    assert sources == []


# ------------------------------------------------------------ parsing edges


def test_lowercase_and_padded_declaration_is_accepted():
    _, declared = parse_declared_sources(
        "An answer.\n  sources :  s1 , s2 ", ["S1", "S2"]
    )

    assert declared == ["S1", "S2"]


def test_repeated_identifier_is_not_duplicated():
    _, declared = parse_declared_sources(
        "An answer.\nSOURCES: S1, S1", ["S1"]
    )

    assert declared == ["S1"]


def test_only_the_final_line_counts_as_the_declaration():
    answer, declared = parse_declared_sources(
        "I checked my sources: carefully.\nSOURCES: S1", ["S1"]
    )

    assert answer == "I checked my sources: carefully."
    assert declared == ["S1"]


def test_empty_answer_is_handled():
    answer, declared = parse_declared_sources("", ["S1"])

    assert answer == ""
    assert declared is None


# -------------------------------------------------------------- the prompt


def test_prompt_labels_each_document_and_lists_the_identifiers():
    sources, _ = _group_by_document(["resume text", "jd text"], [RESUME, JD])

    prompt = build_prompt("Who is the candidate?", sources)

    assert "[S1]" in prompt
    assert "[S2]" in prompt
    assert "SOURCES: S1, S2" in prompt
    assert "resume text" in prompt
    assert "jd text" in prompt
    assert NOT_FOUND_RESPONSE in prompt
