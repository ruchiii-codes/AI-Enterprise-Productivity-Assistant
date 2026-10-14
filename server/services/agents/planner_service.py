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
            logger.warning(
                "Unknown route returned by classifier: %s",
                route_value,
            )
            route = Route.DIRECT_LLM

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
        logger.exception(
            "Intelligent routing failed. Falling back to DIRECT_LLM: %s",
            e,
        )

        return {
            "route": Route.DIRECT_LLM,
            "tool": None,
            "intent": None,
            "parameters": {},
        }
