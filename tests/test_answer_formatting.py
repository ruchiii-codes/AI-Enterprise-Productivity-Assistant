"""HTML line breaks must not reach the reader as characters.

Answers arrived with <br> in them, and the client renders Markdown with
react-markdown, which escapes raw HTML instead of rendering it. The reader saw
the literal text "<br>" sitting mid-sentence.

Converting it in the client would mean putting model output through the DOM.
Asking the prompt to stop would be the fourth instruction this model is known
to ignore. So it is converted here, deterministically -- except inside code,
because "how do I force a line break in HTML" is a question this assistant can
be asked, and rewriting the <br> in that answer destroys the answer.

Two cases the first version of this missed, both reported again in the second
round of production testing:

A table row is one line. Turning its <br> into a newline splits the row, and
the renderer reads each fragment as a row of its own -- so the fix traded a
table with a visible tag for a shredded table. Inside a row the break becomes
a separator instead.

And the conversion ran only inside _attribute_sources, which the summarization
and tool routes return before reaching. A summary is raw model output and had
never been normalised at all.
"""

from unittest.mock import MagicMock

import pytest

from server.services.agents import chat_service
from server.services.agents.chat_service import (
    _attribute_sources,
    _normalise_formatting,
)
from server.services.agents.planner_service import Route
from server.services.rag.prompt_service import NOT_FOUND_RESPONSE

RESUME = {"filename": "resume.pdf", "chunk": 0}
JD = {"filename": "jd.pdf", "chunk": 0}


def results_for(*metadatas):
    labels = [f"S{index + 1}" for index, _ in enumerate(metadatas)]

    return {
        "metadatas": list(metadatas),
        "source_map": dict(zip(labels, metadatas)),
    }


# ------------------------------------------------- the tag, in its variants


def test_a_plain_break_becomes_a_newline():
    assert _normalise_formatting("one<br>two") == "one\ntwo"


def test_a_self_closing_break_becomes_a_newline():
    assert _normalise_formatting("one<br/>two") == "one\ntwo"


def test_a_spaced_self_closing_break_becomes_a_newline():
    assert _normalise_formatting("one<br />two") == "one\ntwo"


def test_the_tag_is_matched_whatever_its_case():
    assert _normalise_formatting("one<BR>two<Br/>three") == "one\ntwo\nthree"


def test_several_breaks_are_all_converted():
    assert _normalise_formatting("a<br>b<br>c<br>d") == "a\nb\nc\nd"


# ------------------------------------- the forms the first fix did not cover

# Reported again against long RAG table answers. The pattern matched <br>,
# <br/> and <br />, and the model does not confine itself to those three.


def test_a_closing_break_tag_is_converted():
    """</br> is not valid HTML, means nothing, and models emit it anyway."""
    assert _normalise_formatting("one</br>two") == "one\ntwo"


def test_a_paired_break_leaves_nothing_behind():
    """The opening half was converted and the closing half was left in place."""
    normalised = _normalise_formatting("one<br></br>two")

    assert "</br>" not in normalised
    assert "<br>" not in normalised


def test_an_escaped_break_is_converted():
    """The reported symptom, exactly.

    react-markdown renders the entities back to the characters "<br>", so the
    reader sees a literal tag that no search for "<br>" in the answer would
    have found.
    """
    assert _normalise_formatting("one&lt;br&gt;two") == "one\ntwo"


def test_an_escaped_self_closing_break_is_converted():
    assert _normalise_formatting("one&lt;br/&gt;two") == "one\ntwo"


def test_an_escaped_closing_break_is_converted():
    assert _normalise_formatting("one&lt;/br&gt;two") == "one\ntwo"


def test_an_escaped_break_in_a_table_cell_keeps_the_row_intact():
    """Both fixes at once: the escaped form, inside a table."""
    normalised = _normalise_formatting("| A | FastAPI&lt;br&gt;pgvector |")

    assert normalised == "| A | FastAPI, pgvector |"
    assert "\n" not in normalised


def test_a_closing_break_in_a_table_cell_keeps_the_row_intact():
    assert _normalise_formatting("| A | x</br>y |") == "| A | x, y |"


def test_a_long_table_answer_carries_no_tag_in_any_spelling():
    """A mixture, as a long answer that drifts between styles produces."""
    answer = (
        "Here is the comparison:\n\n"
        "| Project | Stack | Notes |\n"
        "| --- | --- | --- |\n"
        "| WorkMind | FastAPI<br>pgvector | production<br/>live |\n"
        "| Chatbot | Streamlit&lt;br&gt;ChromaDB | prototype</br>archived |\n"
        "| Video | PyTorch<br></br>OpenCV | research |\n\n"
        "Both are mine.&lt;br&gt;Built this year."
    )

    normalised = _normalise_formatting(answer)

    for spelling in ("<br", "&lt;br", "</br", "&lt;/br"):
        assert spelling not in normalised, f"{spelling} survived"

    # The table is still a table: every row stayed one line, whichever
    # spelling it held.
    rows = [
        line for line in normalised.splitlines() if line.startswith("|")
    ]

    assert rows == [
        "| Project | Stack | Notes |",
        "| --- | --- | --- |",
        "| WorkMind | FastAPI, pgvector | production, live |",
        "| Chatbot | Streamlit, ChromaDB | prototype, archived |",
        "| Video | PyTorch, OpenCV | research |",
    ]

    # The prose below it did get real newlines, which is the other half of
    # the rule working.
    assert normalised.endswith("Both are mine.\nBuilt this year.")


def test_a_tag_with_an_attribute_is_left_alone():
    """Not understood, so not rewritten -- better than a wrong guess."""
    answer = 'one<br class="x">two'

    assert _normalise_formatting(answer) == answer


def test_an_escaped_break_inside_code_is_still_exempt():
    """The code exemption has to cover the new spellings too."""
    answer = "Write `&lt;br&gt;` to show the tag."

    assert _normalise_formatting(answer) == answer


def test_a_closing_break_inside_a_fence_is_still_exempt():
    answer = "```html\n<p>a<br></br>b</p>\n```"

    assert _normalise_formatting(answer) == answer


# ---------------------------------------------------- everything else kept


def test_an_answer_without_breaks_is_returned_unchanged():
    answer = "A perfectly ordinary answer.\n\n- one\n- two\n\n**bold**"

    assert _normalise_formatting(answer) == answer


def test_markdown_structure_survives():
    answer = "## Heading\n\n1. first\n2. second<br>still second\n\n> quote"

    normalised = _normalise_formatting(answer)

    assert "## Heading" in normalised
    assert "1. first" in normalised
    assert "> quote" in normalised
    assert "second\nstill second" in normalised


def test_an_empty_answer_survives():
    assert _normalise_formatting("") == ""


# ------------------------------------------------------- code is exempt


def test_a_break_inside_a_fence_is_left_alone():
    """The question this protects: how to force a line break in HTML."""
    answer = "Use the tag:\n\n```html\n<p>one<br>two</p>\n```"

    assert _normalise_formatting(answer) == answer


def test_a_break_inside_an_inline_span_is_left_alone():
    answer = "The `<br>` tag breaks a line."

    assert _normalise_formatting(answer) == answer


def test_a_tilde_fence_is_also_exempt():
    answer = "~~~html\n<br>\n~~~"

    assert _normalise_formatting(answer) == answer


def test_prose_around_a_fence_is_still_converted():
    """Exempting code must not exempt the answer that surrounds it."""
    answer = "First<br>second\n\n```html\n<br>\n```\n\nAfter<br>that"

    normalised = _normalise_formatting(answer)

    assert normalised.startswith("First\nsecond")
    assert normalised.endswith("After\nthat")
    assert "```html\n<br>\n```" in normalised


def test_prose_between_two_fences_is_converted():
    """Non-greedy matching: one fence must not swallow the next."""
    answer = "```\na\n```\nmiddle<br>text\n```\nb\n```"

    assert "middle\ntext" in _normalise_formatting(answer)


def test_an_unterminated_fence_is_not_treated_as_code():
    """There is no way to know where it ends, so the prose rule applies."""
    answer = "```html\n<br>"

    assert _normalise_formatting(answer) == "```html\n\n"


def test_an_html_example_in_a_fence_keeps_every_tag():
    """An answer teaching HTML must come out as the answer that was written."""
    answer = (
        "Use a break tag:\n\n"
        "```html\n"
        "<p>First line<br>Second line</p>\n"
        "<p>Third line<br />Fourth line</p>\n"
        "```\n\n"
        "That renders as two lines."
    )

    assert _normalise_formatting(answer) == answer


def test_an_html_table_example_in_a_fence_is_untouched():
    """Both exemptions at once: a table, written as HTML, inside code."""
    answer = (
        "```html\n"
        "<table>\n"
        "  <tr><td>FastAPI<br>React</td></tr>\n"
        "</table>\n"
        "```"
    )

    assert _normalise_formatting(answer) == answer


def test_a_markdown_table_inside_a_fence_is_untouched():
    """Quoting the Markdown itself, rather than rendering it."""
    answer = "```markdown\n| h |\n| --- |\n| a<br>b |\n```"

    assert _normalise_formatting(answer) == answer


# ------------------------------------------------- tables keep their shape


def test_a_break_in_a_cell_does_not_end_the_row():
    """The regression this exists to prevent.

    A newline here splits one row into three, and GFM reads each fragment as
    a row of its own.
    """
    normalised = _normalise_formatting("| WorkMind | FastAPI<br>pgvector |")

    assert "\n" not in normalised
    assert normalised == "| WorkMind | FastAPI, pgvector |"


def test_every_row_of_a_table_survives():
    answer = (
        "| Project | Stack |\n"
        "| --- | --- |\n"
        "| WorkMind | FastAPI<br>React<br>pgvector |\n"
        "| Chatbot | Streamlit<br>ChromaDB |"
    )

    normalised = _normalise_formatting(answer)

    assert normalised.count("\n") == answer.count("\n")

    assert normalised.splitlines() == [
        "| Project | Stack |",
        "| --- | --- |",
        "| WorkMind | FastAPI, React, pgvector |",
        "| Chatbot | Streamlit, ChromaDB |",
    ]


def test_the_delimiter_row_is_left_exactly_as_it_was():
    """Disturb this line and the table stops being a table."""
    answer = "| a | b |\n| :--- | ---: |\n| one<br>two | three |"

    assert "| :--- | ---: |" in _normalise_formatting(answer)


def test_a_run_of_breaks_in_a_cell_becomes_one_separator():
    """Two breaks are a paragraph in prose; in a cell they are one comma."""
    assert _normalise_formatting("| a | b<br><br>c |") == "| a | b, c |"


def test_a_break_at_the_end_of_a_cell_leaves_no_stray_comma():
    assert _normalise_formatting("| a | b<br> |") == "| a | b |"


def test_a_break_at_the_start_of_a_cell_leaves_no_stray_comma():
    assert "," not in _normalise_formatting("| a | <br>b |")


def test_a_table_without_breaks_is_returned_unchanged():
    answer = "| Project | Stack |\n| --- | --- |\n| WorkMind | FastAPI |"

    assert _normalise_formatting(answer) == answer


def test_an_indented_row_is_still_recognised_as_a_row():
    assert "\n" not in _normalise_formatting("  | a | b<br>c |")


def test_prose_around_a_table_still_gets_real_newlines():
    """The two rules have to coexist in one answer."""
    answer = (
        "Here are the projects:<br>Two of them.\n\n"
        "| Project | Stack |\n"
        "| --- | --- |\n"
        "| WorkMind | FastAPI<br>pgvector |\n\n"
        "Both are mine.<br>Built this year."
    )

    normalised = _normalise_formatting(answer)

    assert normalised.startswith("Here are the projects:\nTwo of them.")
    assert normalised.endswith("Both are mine.\nBuilt this year.")
    assert "| WorkMind | FastAPI, pgvector |" in normalised


# ----------------------------------------- interaction with attribution


def test_the_declaration_is_still_read_after_a_trailing_break():
    """The bug this ordering prevents.

    The SOURCES pattern is anchored to the end of the answer, so a trailing
    <br> hides the line from it -- sending a good declaration down the
    fallback path and citing every document for an answer that had just
    named the one it used.
    """
    answer, sources = _attribute_sources(
        "The role is Delivery Operations Lead.\nSOURCES: S2<br>",
        results_for(RESUME, JD),
    )

    assert [source["filename"] for source in sources] == ["jd.pdf"]
    assert "SOURCES" not in answer


def test_the_answer_reaches_the_user_without_tags_or_declaration():
    answer, _ = _attribute_sources(
        "Line one<br>line two.\nSOURCES: S1",
        results_for(RESUME),
    )

    assert answer == "Line one\nline two."


def test_a_refusal_with_a_trailing_break_still_cites_nothing():
    """The exact-match refusal check runs on the normalised answer."""
    answer, sources = _attribute_sources(
        f"{NOT_FOUND_RESPONSE}<br>",
        results_for(RESUME, JD),
    )

    assert sources == []


def test_an_answer_whose_code_holds_a_break_still_attributes():
    answer, sources = _attribute_sources(
        "Use `<br>` for that.\nSOURCES: S1",
        results_for(RESUME),
    )

    assert "`<br>`" in answer
    assert [source["filename"] for source in sources] == ["resume.pdf"]


# ------------------------------------------- every route, not just the one


@pytest.fixture
def turn(monkeypatch):
    """Drive one chat turn over a chosen route, with no database or network.

    The summarization and tool routes return before _attribute_sources, which
    is where the grounded, degraded and direct-LLM routes have their
    formatting normalised. That early return is what this fixture reaches.
    """

    def run(route, answer, tool=None, intent=None, sources=None):
        monkeypatch.setattr(chat_service, "add_message", lambda **kw: None)
        monkeypatch.setattr(
            chat_service, "update_conversation_title", lambda **kw: None
        )
        monkeypatch.setattr(
            chat_service,
            "get_conversation",
            lambda **kw: MagicMock(title="Existing title"),
        )
        monkeypatch.setattr(
            chat_service,
            "plan_route",
            lambda *args, **kw: {
                "route": route,
                "tool": tool,
                "intent": intent,
                "parameters": {},
                "retrieval_optional": False,
            },
        )
        monkeypatch.setattr(
            chat_service,
            "execute",
            lambda **kw: {"answer": answer, "sources": sources or []},
        )

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = object()

        return chat_service._handle_chat(
            db=db,
            current_user=MagicMock(id=7),
            chat_request=MagicMock(
                conversation_id=237, question="summarize the resume"
            ),
        )

    return run


def test_a_summary_reaches_the_user_without_tags(turn):
    """A summary is raw model output and was never normalised at all."""
    response = turn(
        Route.SUMMARIZATION,
        "The resume covers two projects.<br>Both are RAG systems.",
    )

    assert "<br>" not in response["answer"]
    assert response["answer"] == (
        "The resume covers two projects.\nBoth are RAG systems."
    )


def test_a_summary_table_survives_the_summarization_route(turn):
    response = turn(
        Route.SUMMARIZATION,
        "| Project | Stack |\n| --- | --- |\n| WorkMind | FastAPI<br>pgvector |",
    )

    assert response["answer"].splitlines() == [
        "| Project | Stack |",
        "| --- | --- |",
        "| WorkMind | FastAPI, pgvector |",
    ]


def test_code_in_a_summary_is_still_exempt(turn):
    """The exemption must travel to the route, not just to the function."""
    answer = "Found an example:\n\n```html\n<p>a<br>b</p>\n```"

    assert turn(Route.SUMMARIZATION, answer)["answer"] == answer


def test_a_tool_answer_reaches_the_user_without_tags(turn):
    """Through the real format_tool_response, which passes Gmail text on."""
    response = turn(
        Route.TOOL,
        "**From:** Alex Morgan<br>**Subject:** Interview",
        tool="gmail",
        intent="summarize_inbox",
    )

    assert "<br>" not in response["answer"]
    assert response["answer"] == (
        "**From:** Alex Morgan\n**Subject:** Interview"
    )


def test_a_tool_answer_keeps_its_sources(turn):
    """Requirement: normalising must not disturb what the route returns."""
    response = turn(
        Route.TOOL,
        "plain text",
        tool="gmail",
        intent="summarize_inbox",
        sources=[RESUME],
    )

    assert response["sources"] == [RESUME]


def test_a_tool_answer_without_tags_is_returned_unchanged(turn):
    """The overwhelming majority of turns: the change must be inert."""
    response = turn(
        Route.TOOL,
        "## 📧 Gmail account\n\n**Email:** someone@example.com",
        tool="gmail",
        intent="summarize_inbox",
    )

    assert response["answer"] == (
        "## 📧 Gmail account\n\n**Email:** someone@example.com"
    )
