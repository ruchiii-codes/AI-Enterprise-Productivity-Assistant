"""Chat orchestration.

Drives a single chat turn: plan the route, run the orchestrator, persist the
exchange, and generate the reply. This was previously inline in main.py.

HTTPException is raised directly rather than through a separate domain-error
hierarchy, so that status codes and detail strings stay byte-identical to the
previous implementation.
"""

import logging
import re

from fastapi import HTTPException
from langfuse import observe, propagate_attributes
from openai import APIConnectionError, APIError, APITimeoutError
from sqlalchemy.orm import Session

from server.db.models import Document, User
from server.schemas.chat import ChatRequest
from server.services.agents.orchestrator_service import execute
from server.services.agents.planner_service import Route, plan_route
from server.services.agents.prompt_builder import (
    UNGROUNDED_NOTICE,
    build_messages,
)
from server.services.conversations.conversation_service import (
    get_conversation,
    update_conversation_title,
)
from server.services.conversations.message_service import (
    add_message,
    get_recent_messages,
)
from server.services.integrations.errors import IntegrationNotConnected
from server.services.providers.llm_service import (
    format_tool_response,
    generate_response,
)
from server.services.rag.prompt_service import (
    NOT_FOUND_RESPONSE,
    parse_declared_sources,
)

logger = logging.getLogger(__name__)

# Sent when the retrieval route has already gathered document context.
RETRIEVAL_SYSTEM_PROMPT = (
    "You are answering a question about an uploaded document. "
    "Use ONLY the document context contained in the user message. "
    "If the answer is present in that context, answer it directly. "
    "Do not claim the answer is missing when relevant information "
    "is present. Do not use outside knowledge."
)


# Fenced blocks and inline spans, captured so re.split returns them intact.
# Non-greedy, so consecutive fences do not swallow the prose between them.
_CODE_SEGMENT = re.compile(
    r"(```.*?```|~~~.*?~~~|`[^`\n]*`)",
    re.DOTALL,
)

# A line break the model wrote, in any of the forms it writes one.
#
# `<br>`, `<br/>` and `<br />` were the only forms matched at first, and long
# table answers came back with visible tags again because the model does not
# restrict itself to those three. Two more turned up:
#
#   </br>        A closing tag for a void element. It is not valid HTML and it
#                means nothing, but models emit it -- often as `<br></br>`,
#                where the opening half was converted and the closing half was
#                left sitting in the text.
#
#   &lt;br&gt;   The tag, HTML-escaped. This is the one that reads exactly as
#                the reported symptom: react-markdown renders the entities
#                back to the characters "<br>", so the user sees a literal tag
#                that no search for "<br>" in the answer would ever find.
#
# Hence `<` or `&lt;`, an optional slash on either side of the name, and `>`
# or `&gt;`. The two spellings are deliberately not required to agree -- a
# half-escaped `<br&gt;` is nobody's intention and converting it costs
# nothing.
#
# An attribute still stops it: `<br class="x">` does not match, because after
# the name only whitespace and an optional slash may precede the close. That
# keeps the pattern from swallowing a tag it has not understood.
_BREAK_TAG = re.compile(
    r"(?:<|&lt;)\s*/?\s*br\s*/?\s*(?:>|&gt;)",
    re.IGNORECASE,
)

# A run of breaks, taken together, so that a cell holding "a<br><br>b" yields
# one separator rather than two. In prose a run is left to _BREAK_TAG, where
# two breaks correctly become the blank line that starts a new paragraph.
_BREAK_RUN = re.compile(
    r"(?:(?:<|&lt;)\s*/?\s*br\s*/?\s*(?:>|&gt;)\s*)+",
    re.IGNORECASE,
)

# A table row: a line whose first non-space character is a pipe. Matched by
# line rather than by parsing the table, because the only decision being made
# is which replacement to use -- a false positive costs a comma, not a row.
_TABLE_ROW = re.compile(r"^\s*\|")

# What a break becomes inside a cell. Cells carry lists far more often than
# sentences -- "FastAPI<br>React<br>pgvector" -- and a comma reads as the
# list it was.
_CELL_SEPARATOR = ", "


def _normalise_table_row(row: str) -> str:
    """Replace breaks in a table row without ending the row.

    A GFM row is one line. Turning its <br> into a newline splits the row
    into fragments, and the renderer reads each fragment as a row of its
    own: a table with a visible tag becomes a shredded table. Within a row
    the break therefore becomes a separator instead.

    Without rehype-raw in the client there is no way to render a real line
    break inside a cell, so a separator is not a compromise on the way to
    something better -- it is the whole of what Markdown can express here.
    """

    def separator(match: "re.Match[str]") -> str:
        before = row[: match.start()].rstrip()
        after = row[match.end():].lstrip()

        # At a cell boundary the separator would be punctuation with nothing
        # on one side of it: "| FastAPI, |". A space keeps the cell clean.
        if (
            not before
            or not after
            or before.endswith("|")
            or after.startswith("|")
        ):
            return " "

        return _CELL_SEPARATOR

    return _BREAK_RUN.sub(separator, row)


def _normalise_prose(text: str) -> str:
    """Convert breaks line by line, so that table rows keep their shape."""

    return "\n".join(
        _normalise_table_row(line)
        if _TABLE_ROW.match(line)
        else _BREAK_TAG.sub("\n", line)
        for line in text.split("\n")
    )


def _normalise_formatting(answer: str) -> str:
    """Turn HTML line breaks into real ones, leaving code alone.

    Answers arrive with <br> in them often enough to matter, and
    react-markdown escapes raw HTML rather than rendering it, so the reader
    saw the characters "<br>" sitting in the middle of a sentence.

    Done here rather than asked for in the prompt. Rule 12 already asks for
    Markdown and the model does not reliably comply -- the same pattern as
    the routing and attribution instructions it has ignored. Rendering the
    HTML in the client instead would mean putting model output through the
    DOM, which buys a line break at the price of an injection surface.

    Code is exempt: "how do I force a line break in HTML" is a question this
    assistant can legitimately be asked, and rewriting the <br> inside the
    answer's code block would destroy the answer. An unterminated fence is
    not treated as code, since there is no way to tell where it would end.

    Table rows are exempt from the newline, though not from the conversion:
    see _normalise_table_row.
    """

    # One capturing group, so split alternates: prose, code, prose, code...
    segments = _CODE_SEGMENT.split(answer)

    for index in range(0, len(segments), 2):
        segments[index] = _normalise_prose(segments[index])

    return "".join(segments)


def _attribute_sources(answer: str, results):
    """Strip the model's source declaration and resolve it to citations.

    Returns (answer, sources). The answer always comes back without the
    trailing SOURCES line, whether or not the declaration was usable -- the
    user should never see the bookkeeping.

    The fallback is the whole point of this function. Attribution is a request
    made of a model, and a model can ignore it, mangle it, or name a document
    that was never in the context. In every one of those cases this returns
    the full retrieved list, exactly as before attribution existed. The
    feature can make citations more precise; it is not allowed to make them
    worse, so there is no path here that returns fewer sources than the old
    behaviour on a failure.
    """

    retrieved = results.get("metadatas") or [] if results else []
    source_map = results.get("source_map") or {} if results else {}

    # Before the declaration is read, not after. The SOURCES pattern is
    # anchored to the end of the answer, so a trailing <br> would hide the
    # line from it and send a perfectly good declaration down the fallback
    # path -- citing every retrieved document for an answer that had just
    # named the one it used. It also lets a refusal that arrives with a
    # trailing break still match NOT_FOUND_RESPONSE exactly.
    answer = _normalise_formatting(answer)

    answer, declared = parse_declared_sources(answer, source_map.keys())

    # A refusal cites nothing. Retrieval may well have succeeded -- chunks
    # were found, filtered and placed in the prompt -- but the model then
    # reported that the context could not answer the question, and listing a
    # document under that sentence reads as "the answer came from this",
    # which is the opposite of what happened.
    #
    # Compared exactly rather than by substring: an answer that quotes the
    # phrase while going on to answer the question is a real answer and keeps
    # its citations.
    if answer.strip() == NOT_FOUND_RESPONSE:
        return answer, []

    if declared is None:
        logger.debug(
            "No usable source declaration; citing all %d retrieved chunk(s)",
            len(retrieved),
        )
        return answer, retrieved

    attributed = [
        source_map[identifier]
        for identifier in declared
        if source_map.get(identifier) is not None
    ]

    # Validated identifiers that resolve to nothing usable. Falling back
    # rather than returning an empty list, for the same reason as above.
    if not attributed:
        return answer, retrieved

    logger.debug(
        "Model cited %d of %d document(s) in context",
        len(attributed),
        len(source_map),
    )

    return answer, attributed


@observe(name="chat-turn")
def handle_chat(
    db: Session,
    current_user: User,
    chat_request: ChatRequest,
) -> dict:
    """Trace boundary for one chat turn.

    A single turn can make up to six LLM calls -- the planner, query rewrite,
    multi-query, HyDE, optional context compression, and the final answer.
    Opening one observation here groups them into a single trace instead of
    six unrelated ones, and propagate_attributes stamps the user and
    conversation onto every child so a trace is findable by either.

    The work itself stays in _handle_chat, unchanged, so that adding tracing
    did not require re-indenting a 230-line function with three exit points.
    """
    with propagate_attributes(
        user_id=str(current_user.id),
        session_id=str(chat_request.conversation_id),
    ):
        return _handle_chat(
            db=db,
            current_user=current_user,
            chat_request=chat_request,
        )


def _handle_chat(
    db: Session,
    current_user: User,
    chat_request: ChatRequest,
) -> dict:
    """Process one chat turn and return {"answer": str, "sources": list}."""

    logger.info("Authenticated request from user: %s", current_user.email)

    conversation = get_conversation(
        db=db,
        conversation_id=chat_request.conversation_id,
        user_id=current_user.id,
    )

    if conversation is None:
        raise HTTPException(
            status_code=404,
            detail="Conversation not found.",
        )

    # Validate user input
    if not chat_request.question.strip():
        raise HTTPException(
            status_code=400,
            detail="Question cannot be empty."
        )

    history = get_recent_messages(
        db=db,
        conversation_id=chat_request.conversation_id,
    )

    has_uploaded_documents = (
        db.query(Document)
        .filter(
            Document.user_id == current_user.id,
            Document.conversation_id == chat_request.conversation_id,
        )
        .first()
        is not None
    )

    logger.info(
        "Conversation %s has uploaded documents: %s",
        chat_request.conversation_id,
        has_uploaded_documents,
    )

    plan = plan_route(
        chat_request.question,
        history=history,
        has_uploaded_documents=has_uploaded_documents,
    )

    results = {
        "metadatas": []
    }

    route = plan["route"]

    logger.info(
        "Planner decision: route=%s tool=%s intent=%s parameters=%s",
        route.value,
        plan.get("tool"),
        plan.get("intent"),
        # Names only: the values carry an email recipient, subject and body, or
        # calendar and mail search terms -- the user's content, and in the case
        # of a recipient, someone else's address.
        sorted(plan.get("parameters") or {}),
    )

    # Set when retrieval was a precaution rather than a request and found
    # nothing, so this turn answers generally instead. It changes which
    # system prompt is used below, and withdraws conversation history as a
    # source of claims about the documents.
    degraded = False

    # -----------------------------
    # Orchestrator
    # -----------------------------
    if route != Route.DIRECT_LLM:

        try:
            result = execute(
                plan=plan,
                question=chat_request.question,
                history=history,
                user_id=current_user.id,
                conversation_id=chat_request.conversation_id,
            )

        # A failure here must not become a general-knowledge answer.
        #
        # There is no such fallback in this function today, and this guard is
        # here to keep it that way: the route is already decided, so an
        # escaping error would otherwise surface as a bare 500 and the
        # obvious-looking repair would be to answer without the documents.
        # That is precisely the failure mode the planner fallback above was
        # just fixed to prevent, and it would be a shame to reintroduce it one
        # layer down. Better a clear error the user can act on than an answer
        # that looks fine and ignored their documents.
        except HTTPException:
            raise

        # Before the generic handler below, because this one the user can
        # actually fix. A disconnected integration is not a fault: the request
        # was well formed and the service is healthy, the OAuth connection is
        # simply gone -- revoked, expired, or disconnected on purpose a moment
        # earlier. It used to arrive as a ValueError, fall into `except
        # Exception`, and be reported as "Unable to complete that request
        # right now. Please try again.", which is both wrong and useless:
        # trying again cannot reconnect anything.
        #
        # 400 rather than 503. There is nothing temporarily unavailable here,
        # and a 503 invites the client to retry.
        except IntegrationNotConnected as not_connected:
            logger.info(
                "Integration not connected: %s", not_connected.provider
            )

            raise HTTPException(
                status_code=400,
                detail=not_connected.detail,
            )

        except Exception:
            logger.exception("Orchestrator failed for route=%s", route.value)

            # Worded for the route that actually failed. This guard covers
            # every non-direct route, so a Gmail or Calendar fault would
            # otherwise tell the user that document search was unavailable --
            # describing a feature they had not asked about.
            raise HTTPException(
                status_code=503,
                detail=(
                    "Unable to search your documents right now. "
                    "Please try again."
                    if route == Route.RETRIEVAL
                    else "Unable to complete that request right now. "
                    "Please try again."
                ),
            )

        logger.info(
            "RETRIEVAL RESULT: prompt_is_none=%s, prompt_type=%s, keys=%s",
            result.get("prompt") is None if isinstance(result, dict) else "NOT_DICT",
            type(result.get("prompt")).__name__ if isinstance(result, dict) else "N/A",
            list(result.keys()) if isinstance(result, dict) else "N/A",
        )

        # Retrieval continues into chat flow
        if route == Route.RETRIEVAL:

            if result["prompt"] is None:
                # Nothing relevant. What that means depends on who chose
                # retrieval.
                #
                # If the classifier asked for it, the user wanted their
                # documents consulted and the honest answer is that they
                # held nothing -- unchanged behaviour, and the reason this
                # is a branch rather than a blanket fallback.
                #
                # If WE overrode a direct_llm decision, retrieval was a
                # precaution rather than a request. Reporting "not found in
                # your documents" to someone who asked a general question
                # would be a worse answer than the one the classifier
                # originally wanted to give.
                if not plan.get("retrieval_optional"):
                    return {
                        "answer": "I couldn't find any relevant information in the uploaded documents.",
                        "sources": [],
                    }

                logger.info(
                    "Optional retrieval found nothing; answering generally"
                )

                degraded = True
                prompt = chat_request.question
                results = {
                    "metadatas": [],
                    "source_map": {},
                }

            else:
                prompt = result["prompt"]
                results = {
                    "metadatas": result["metadatas"],
                    "source_map": result.get("source_map") or {},
                }

        # Tool & Summarization
        else:
            add_message(
                db=db,
                conversation_id=chat_request.conversation_id,
                role="user",
                content=chat_request.question,
            )

            answer = result["answer"]

            if route == Route.TOOL:
                answer = format_tool_response(
                    tool=plan.get("tool"),
                    intent=plan.get("intent"),
                    result=answer,
                    question=chat_request.question,
                )

            # This branch returns without passing through _attribute_sources,
            # which is where the grounded, degraded and direct-LLM routes get
            # their formatting normalised. A summary is raw generate_response
            # output, and the tool route carries model-written text too -- the
            # Gmail summaries reach the user through format_tool_response. Both
            # were showing the reader the same literal tags.
            #
            # After format_tool_response rather than before, so that the
            # templates and the model text it wraps are both covered.
            answer = _normalise_formatting(answer)

            add_message(
                db=db,
                conversation_id=chat_request.conversation_id,
                role="assistant",
                content=answer,
            )

            if conversation.title == "New Conversation":
                update_conversation_title(
                    db=db,
                    conversation_id=chat_request.conversation_id,
                    user_id=current_user.id,
                    title=chat_request.question[:60],
                )

            return {
                "answer": answer,
                "sources": result.get("sources", []),
            }

    # -----------------------------
    # Direct LLM
    # -----------------------------
    else:

        prompt = chat_request.question

        results = {
            "metadatas": [],
            "source_map": {},
        }

    # Build messages for the LLM
    if route == Route.RETRIEVAL and not degraded:
        # RAG already retrieved the document context.
        # Send the grounded prompt explicitly to the LLM.
        messages = [
            {
                "role": "system",
                "content": RETRIEVAL_SYSTEM_PROMPT,
            },
            {
                "role": "user",
                "content": prompt,
            },
        ]
    else:
        # Direct LLM requests can use conversation history
        history = get_recent_messages(
            db=db,
            conversation_id=chat_request.conversation_id,
        )

        messages = build_messages(
            history=history,
            current_prompt=prompt,
            # Only on the degraded path. The documents were searched and held
            # nothing, so the standing rule that lets the model answer about
            # uploaded documents from conversation context has to be
            # withdrawn for this turn -- otherwise an earlier ungrounded
            # answer becomes the evidence for this one, which is exactly how
            # a name the documents were never consulted for came back looking
            # correct.
            extra_system=UNGROUNDED_NOTICE if degraded else None,
        )

    add_message(
        db=db,
        conversation_id=chat_request.conversation_id,
        role="user",
        content=chat_request.question,
    )

    # Generate AI response
    try:
        answer = generate_response(messages, name="answer")

        answer, sources = _attribute_sources(answer, results)

        add_message(
            db=db,
            conversation_id=chat_request.conversation_id,
            role="assistant",
            content=answer,
            sources=sources,
        )

        # Set conversation title from the first user message
        if conversation.title == "New Conversation":
            update_conversation_title(
                db=db,
                conversation_id=chat_request.conversation_id,
                user_id=current_user.id,
                title=chat_request.question[:60],
            )
    except APIConnectionError:
        raise HTTPException(
            status_code=503,
            detail="Unable to connect to the AI service."
        )

    except APITimeoutError:
        raise HTTPException(
            status_code=503,
            detail="The AI service took too long to respond."
        )

    except APIError:
        raise HTTPException(
            status_code=503,
            detail="The AI service is currently unavailable."
        )

    except Exception:
        raise HTTPException(
            status_code=500,
            detail="An unexpected server error occurred."
        )

    return {
        "answer": answer,
        "sources": sources,
    }
