"""Chat orchestration.

Drives a single chat turn: plan the route, run the orchestrator, persist the
exchange, and generate the reply. This was previously inline in main.py.

HTTPException is raised directly rather than through a separate domain-error
hierarchy, so that status codes and detail strings stay byte-identical to the
previous implementation.
"""

import logging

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
