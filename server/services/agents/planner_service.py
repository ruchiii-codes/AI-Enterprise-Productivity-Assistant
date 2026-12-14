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


# The two halves of a GitHub-activity-by-email request. Kept here, beside the
# override that acts on them, and imported by the orchestrator so that the
# routing decision and the workflow it routes to cannot drift apart -- the
# orchestrator held its own copy of these lists, which meant a request could
# satisfy one gate and not the other and fall silently between them.
_EMAIL_SEND_PHRASES = (
    "email me",
    "email it",
    "email a summary",
    "send me an email",
    "send an email",
    "mail me",
)

_GITHUB_ACTIVITY_PHRASES = (
    "recent activity",
    "latest activity",
    "most recent activity",
    "github activity",
)


def is_github_email_request(question: str) -> bool:
    """A request to fetch GitHub activity AND email it onward.

    Two integrations in one sentence, which the classifier does not handle:
    its schema has room for a single tool and a single intent, so asked to
    "find my recent GitHub activity and email me a summary of it" it returned
    neither tool. The turn then answered from general knowledge and explained
    to the user how they might do it themselves, while both integrations sat
    connected and ready.

    Decided here rather than in the prompt, for the third time in this
    function and for the same reason as the two overrides below it: the
    classifier cannot express the answer, so no wording will fix it.
    """

    lowered = question.lower()

    return (
        "github" in lowered
        and any(phrase in lowered for phrase in _EMAIL_SEND_PHRASES)
        and any(phrase in lowered for phrase in _GITHUB_ACTIVITY_PHRASES)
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

        # Documents present and the classifier chose to answer without them.
        #
        # Its own prompt says it MUST prefer retrieval when documents are
        # available, and it was correctly told they were -- DOCUMENT_STATUS
        # is substituted with "True". It returned direct_llm regardless, at
        # temperature 0, for "What is the candidate's name?" in a
        # conversation holding that candidate's resume. Retrieval never ran.
        #
        # The answer still came back correct, which is the part worth
        # dwelling on: the name was in the conversation history from an
        # earlier turn, so the model repeated it and the result looked
        # grounded. In a fresh conversation the same decision produces a
        # wrong answer or a refusal.
        #
        # Strengthening the prompt is not the fix. The instruction already
        # exists and was ignored, and this is the third place in this system
        # where the model does not reliably follow a conditional one. So the
        # decision is taken here instead, where it is deterministic and
        # testable -- the same reasoning as the summary override above.
        #
        # `retrieval_optional` is what keeps general questions working. The
        # classifier may well have been right that this needs no documents,
        # and we cannot tell the difference, so we search first and let the
        # chat service answer generally if the search finds nothing.
        retrieval_optional = False

        # Two integrations in one request, which the classifier's schema
        # cannot represent -- so whatever it chose for this question, it was
        # not the chained workflow the orchestrator already implements.
        #
        # Placed before the documents override deliberately. That one turns
        # direct_llm into retrieval whenever documents exist, so with a resume
        # uploaded this request was being sent to document search: it found
        # nothing about GitHub, retrieval_optional let it answer generally,
        # and the user was told how to use the GitHub API by an assistant
        # holding a live GitHub connection.
        #
        # The tool is set here too. The orchestrator's TOOL branch rejects a
        # plan with no tool or intent, and the classifier that failed to route
        # this also named neither.
        if is_github_email_request(query):
            logger.info(
                "Routing override: GitHub activity requested by email"
            )

            route = Route.TOOL
            intent = "github_activity_email"

            return {
                "route": route,
                "tool": "github",
                "intent": intent,
                "parameters": result.get("parameters", {}),
                "retrieval_optional": False,
            }

        if route == Route.DIRECT_LLM and has_uploaded_documents:
            logger.info(
                "Routing override: documents present, searching before "
                "answering generally"
            )

            route = Route.RETRIEVAL
            intent = "search_knowledge"
            retrieval_optional = True

        return {
            "route": route,
            "tool": result.get("tool"),
            "intent": intent,
            "parameters": result.get("parameters", {}),
            "retrieval_optional": retrieval_optional,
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
            # Deliberately strict, unlike the override above. There, the
            # classifier made a judgement we chose to second-guess. Here it
            # made none at all, so there is nothing to defer back to -- and a
            # question that genuinely needs the documents should be told they
            # held no answer rather than answered from general knowledge.
            "retrieval_optional": False,
        }
