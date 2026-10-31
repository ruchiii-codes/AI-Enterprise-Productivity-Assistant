import logging
from enum import Enum

from server.services.providers.llm_service import classify_query

logger = logging.getLogger(__name__)


class Route(Enum):
    RETRIEVAL = "retrieval"
    SUMMARIZATION = "summarization"
    DIRECT_LLM = "direct_llm"
    TOOL = "tool"


_SUMMARY_PHRASES = ("this pdf", "the pdf", "entire pdf")


def _is_whole_document_summary(query: str) -> bool:
    """An explicit request to summarize the uploaded document itself.

    The classifier lists PDFs under the retrieval route and is told it MUST
    prefer retrieval whenever a document is present, so it never chooses
    summarization for these -- which left summarize_latest_pdf unreachable
    from chat entirely. Deciding this one case here is cheaper and far more
    testable than arguing with the prompt.

    Deliberately narrower than the gate in summarization_service, which
    matches on the phrase alone: a summarization verb has to be present too,
    so an ordinary question such as "what is in this pdf" still retrieves.
    """
    lowered = query.lower()

    return "summar" in lowered and any(
        phrase in lowered for phrase in _SUMMARY_PHRASES
    )


def plan_route(
    query: str,
    history=None,
    has_uploaded_documents: bool = False,
) -> dict:
    """
    Generate a structured execution plan using the LLM classifier.

    Returns:
        {
            "route": Route,
            "tool": str | None,
            "intent": str | None,
            "parameters": dict
        }

    The LLM remains responsible for understanding the user's
    natural-language intent. This function only normalizes the result.
    """

    try:
        result = classify_query(
            query=query,
            history=history,
            has_uploaded_documents=has_uploaded_documents,
        )

        route_value = result.get("route")

        if route_value == "retrieval":
            route = Route.RETRIEVAL

        elif route_value == "summarization":
            route = Route.SUMMARIZATION

        elif route_value == "tool":
            route = Route.TOOL

        elif route_value == "direct_llm":
            route = Route.DIRECT_LLM

        else:
            # Unreachable while classify_query validates the route against
            # the same four values mapped above -- it raises before returning
            # anything this branch could see. Kept document-aware anyway,
            # because it is the one remaining path to DIRECT_LLM that does
            # not pass through the fallback below, and a silent bypass of
            # retrieval is exactly the failure that cost this project a
            # production incident.
            route = (
                Route.RETRIEVAL
                if has_uploaded_documents
                else Route.DIRECT_LLM
            )

            logger.warning(
                "Unknown route returned by classifier: %s. Using %s "
                "(uploaded documents: %s)",
                route_value,
                route.value,
                has_uploaded_documents,
            )

        intent = result.get("intent")

        # At INFO, so the override is visible in production where debug lines
        # are not. A routing decision that disagrees with the classifier is
        # otherwise invisible, and that cost days of diagnosis once already.
        if route == Route.RETRIEVAL and _is_whole_document_summary(query):
            logger.info("Routing override: whole-document summary request")

            route = Route.SUMMARIZATION

            # Otherwise the classifier's "search_knowledge" would be logged
            # next to route=summarization, which reads as a bug.
            intent = "summarize_document"

        return {
            "route": route,
            "tool": result.get("tool"),
            "intent": intent,
            "parameters": result.get("parameters", {}),
        }

    except Exception as e:
        # What to fall back TO depends on whether the user has documents.
        #
        # DIRECT_LLM unconditionally was the wrong default and it failed
        # silently, which is what made it dangerous. Routing failed, retrieval
        # never ran, and the model answered from its own knowledge while two
        # uploaded documents sat unread -- HTTP 200, plausible prose, no
        # sources, nothing to tell the user their documents had been ignored.
        # The classifier returning empty content is intermittent, so this
        # presented as an assistant that occasionally forgot what it had been
        # given.
        #
        # With documents present, searching them is the safe failure: the
        # worst case is an unnecessary retrieval, and a question that really
        # was general still gets an answer grounded in whatever was uploaded,
        # or an honest "not found". Answering from general knowledge is the
        # unsafe failure, because it is indistinguishable from working.
        fallback = (
            Route.RETRIEVAL if has_uploaded_documents else Route.DIRECT_LLM
        )

        # At exception level: this is the only signal that a turn bypassed
        # the classifier, and the route it chose decides whether the answer
        # is grounded.
        logger.exception(
            "Intelligent routing failed. Falling back to %s "
            "(uploaded documents: %s): %s",
            fallback.value,
            has_uploaded_documents,
            e,
        )

        return {
            "route": fallback,
            "tool": None,
            "intent": "search_knowledge" if has_uploaded_documents else None,
            "parameters": {},
        }
