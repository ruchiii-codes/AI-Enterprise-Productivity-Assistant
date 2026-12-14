import hashlib
import logging

from server.services.providers.llm_service import generate_response
from server.utils.cache import TTLCache

logger = logging.getLogger(__name__)

query_rewrite_cache = TTLCache(ttl_seconds=300)

# Stands in for "this question was asked with no history", so that standalone
# questions still share one cache entry instead of one per empty string.
_NO_HISTORY = "none"


def _history_fingerprint(history_text: str) -> str:
    """A short, deterministic digest of the history a rewrite was built from.

    The cache is keyed on the question alone no longer, because the question
    alone does not identify the rewrite. "What evidence supports your previous
    answer?" is the same string in every conversation, so two conversations --
    two different users, even, since this cache is process-global -- asking it
    inside the TTL would share one resolution built from whichever asked
    first. That already misdirected retrieval quietly; now that the rewrite
    reaches the grounded prompt, it would put one conversation's content into
    another's.

    A digest rather than the text: cache keys are not a place to keep
    conversation content, they reach logs and debugging output, and keying on
    the text itself leaves them unbounded.

    hashlib rather than the built-in hash(): that one is salted per process,
    so identical history would key differently across workers and after every
    restart, which is a cache that silently never hits.
    """

    if not history_text:
        return _NO_HISTORY

    return hashlib.sha256(history_text.encode("utf-8")).hexdigest()[:16]


def rewrite_query(question: str, history=None) -> str:
    """
    Rewrite a user's question into a clearer search query
    optimized for document retrieval.
    """

    history_text = ""

    if history:
        history_text = "\n".join(
            f"{message.role}: {message.content}"
            for message in history[-6:]
        )

    # Built before the lookup, because the history is part of the key.
    cache_key = (
        f"rewrite:{question.strip().lower()}"
        f":{_history_fingerprint(history_text)}"
    )

    cached_result = query_rewrite_cache.get(cache_key)

    if cached_result is not None:
        return cached_result

    prompt = f"""
    Rewrite the following user question into a concise, standalone search query
    for retrieving relevant information from a knowledge base.
    
    Use the conversation history to resolve references such as:
    - it
    - this
    - that
    - they
    - these
    - the above
    - previous answer
    
    Rules:
    - Preserve the original meaning.
    - Resolve ambiguous references using the conversation history.
    - If the current question is already standalone, keep its meaning unchanged.
    - Keep important project/document keywords.
    - Return only the rewritten search query.
    - Do not answer the question.
    
    Conversation history:
    {history_text}
    
    Current user question:
    {question}
    
    Rewritten search query:
    """

    rewritten_query = generate_response(prompt).strip()

    # An empty reply is a failed rewrite, not a rewrite to an empty string.
    #
    # gpt-oss-20b returns its reasoning in a separate field, so a reply that
    # spends its budget there arrives with content empty -- generate_response
    # coerces that to "" and logs it. The planner has EmptyPlannerResponse for
    # exactly this; the rewriter had nothing, and "" was passed on as though
    # the model had answered.
    #
    # Everything downstream then degraded at once: multi-query and HyDE were
    # built from "", BM25 scored "".split() == [] and ranked arbitrarily, and
    # the resolved-question block was dropped for being empty. The question
    # most likely to produce it is the one that invites the model to reason at
    # length about what a pronoun refers to -- which is the question that needs
    # the resolution most.
    #
    # Not cached when it fails, so the next attempt can succeed. Caching ""
    # made a single empty reply stick for the full 300-second TTL, which is
    # why the failure reproduced instead of clearing on a retry.
    if not rewritten_query:
        logger.warning("Query rewrite came back empty; using the question")

        return question

    query_rewrite_cache.set(cache_key, rewritten_query)

    return rewritten_query
