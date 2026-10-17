import logging

from sqlalchemy.exc import SQLAlchemyError

from server.config import settings
from server.services.rag import bm25_store, pgvector_service
from server.services.rag.bm25_service import bm25_search
from server.services.rag.chroma_service import (
    get_parent_documents,
    search_embeddings,
)
from server.services.rag.embedding_service import generate_query_embedding
from server.services.rag.hyde_service import generate_hypothetical_document
from server.services.rag.multi_query_service import generate_multi_queries
from server.services.rag.prompt_service import build_prompt
from server.services.rag.query_rewrite_service import rewrite_query
from server.services.rag.reranker_service import rerank_documents

logger = logging.getLogger(__name__)

# How many chunks each expanded query fetches from the store.
#
# Three was too narrow once a conversation held more than one document: with
# three multi-queries plus HyDE the whole request saw at most twelve rows out
# of a conversation holding twenty-six distinct chunks, so a resume and a job
# description competed for the same handful of slots and answers came back
# from the wrong document.
#
# Duplicate rows made it worse. A document mirrored twice stores each chunk
# with an identical embedding, so `ORDER BY embedding <-> ... LIMIT 3` spent
# its slots on copies of one another -- two of the nearest chunk and one of
# the second. Deduplication happens downstream, by which point the breadth
# has already been lost. Ten leaves room for that.
CANDIDATES_PER_QUERY = 10

# How many reach the prompt. Deliberately unchanged at three: this is what
# drives the answer call's size and latency, and a successful chat turn has
# been measured at 61 s against a ~60 s origin timeout. Widening retrieval
# above costs one larger SQL result per search; widening this would cost
# generation time on every request.
CONTEXT_CHUNKS = 3


def _search(
    query_embedding,
    user_id=None,
    conversation_id=None,
    top_k=CANDIDATES_PER_QUERY,
):
    """Query whichever store is configured to answer reads.

    Both stores are written on every upload, so this choice is a read-side
    preference only -- switching it needs an environment property and a
    restart, not a deployment or a backfill, and switching back is the
    rollback.

    Falls through to Chroma when Postgres cannot hold vectors at all, which is
    the case on SQLite: development would otherwise break on a flag meant for
    production.
    """
    if settings.pgvector_reads and pgvector_service.is_available():
        try:
            return pgvector_service.search_embeddings(
                query_embedding,
                top_k=top_k,
                user_id=user_id,
                conversation_id=conversation_id,
            )

        # Database faults only -- a missing table because the flag was set
        # before the migration ran, or a connection lost mid-request. This
        # path has no error handling above it: execute() is called outside the
        # try in chat_service, so an escaping error is a 500 on every chat
        # turn until someone unsets the property. Chroma is written on every
        # upload, so it can still answer; degraded beats unavailable.
        #
        # Deliberately not `except Exception`: a TypeError or AttributeError
        # from pgvector_service is a bug in this code, and hiding it behind
        # results that look correct is how it would survive to production.
        except SQLAlchemyError:
            logger.exception(
                "Postgres retrieval failed; falling back to Chroma"
            )

    return search_embeddings(
        query_embedding,
        top_k=top_k,
        user_id=user_id,
        conversation_id=conversation_id,
    )


def search_documents(
    query: str,
    history=None,
    user_id: int | None = None,
    conversation_id: int | None = None,
):
    """
    Search relevant documents and build a prompt for the LLM.
    """

    # Rewrite query for better retrieval
    rewritten_query = rewrite_query(
        query,
        history=history,
    )
    multi_queries = generate_multi_queries(rewritten_query)
    hypothetical_document = generate_hypothetical_document(rewritten_query)

    # The question as asked, searched alongside the rewrites rather than
    # instead of them.
    #
    # Every other search signal is derived from the rewrite: multi-query and
    # HyDE both take it as input, and it is what BM25 and the reranker score
    # against. So nothing was anchored to the user's own wording, and one
    # drifting rewrite moved all of retrieval at once. The rewrite resolves
    # references from conversation history, which is what makes follow-ups
    # work -- and also what lets a conversation about one document pull a
    # question about another onto it.
    #
    # Deduplicated because a rewrite that changes nothing would otherwise
    # cost a second identical search.
    search_queries = list(dict.fromkeys([query] + multi_queries))

    all_documents = []
    all_metadatas = []
    all_distances = []

    # Chunks the question as asked found. Kept so that the context cannot end
    # up composed entirely of what the rewrites found -- see the fallback.
    primary_documents = set()

    for search_query in search_queries:
        query_embedding = generate_query_embedding(search_query)

        results = _search(
            query_embedding,
            top_k=CANDIDATES_PER_QUERY,
            user_id=user_id,
            conversation_id=conversation_id,
        )

        results = get_parent_documents(results)

        if search_query == query:
            primary_documents.update(results["documents"][0])

        all_documents.extend(results["documents"][0])
        all_metadatas.extend(results["metadatas"][0])
        all_distances.extend(results["distances"][0])


    # HyDE retrieval
    hyde_embedding = generate_query_embedding(hypothetical_document)

    hyde_results = _search(
        hyde_embedding,
        top_k=CANDIDATES_PER_QUERY,
        user_id=user_id,
        conversation_id=conversation_id,
    )

    hyde_results = get_parent_documents(hyde_results)

    all_documents.extend(hyde_results["documents"][0])
    all_metadatas.extend(hyde_results["metadatas"][0])
    all_distances.extend(hyde_results["distances"][0])

    # Remove duplicate documents
    unique_results = {}

    for document, metadata, distance in zip(
        all_documents,
        all_metadatas,
        all_distances,
    ):
        if document not in unique_results:
            unique_results[document] = (metadata, distance)

    documents = list(unique_results.keys())
    metadatas = [item[0] for item in unique_results.values()]
    distances = [item[1] for item in unique_results.values()]

    # Counts and distances only. These lines reach the Elastic Beanstalk logs
    # and on to CloudWatch, where a user's document text would outlive the
    # request and be readable by anyone with console access.
    if distances:
        logger.debug(
            "Retrieved %d candidate chunks (distance %.3f to %.3f)",
            len(documents),
            min(distances),
            max(distances),
        )
    else:
        logger.debug("Retrieved no candidate chunks")

    filtered_documents = []
    filtered_metadatas = []
    filtered_distances = []

    for document, metadata, distance in zip(
        documents,
        metadatas,
        distances,
    ):
        if distance < 1.8:
            filtered_documents.append(document)
            filtered_metadatas.append(metadata)
            filtered_distances.append(distance)

    logger.debug(
        "%d of %d chunks passed the distance filter",
        len(filtered_documents),
        len(documents),
    )

    if not filtered_documents:
        return {
            "prompt": None,
            "documents": [],
            "metadatas": [],
            "distances": [],
        }

    # Candidates ordered by distance, and the nearest one the question as
    # asked found. Both are needed by the selection below, whichever path
    # chooses the context.
    by_distance = sorted(
        range(len(filtered_documents)),
        key=lambda index: filtered_distances[index],
    )

    nearest_primary = next(
        (
            filtered_documents[index]
            for index in by_distance
            if filtered_documents[index] in primary_documents
        ),
        None,
    )

    # Default (semantic only)
    final_documents = filtered_documents

    # Hybrid Search
    if bm25_store.bm25_index is not None:

        bm25_results = bm25_search(
            query=rewritten_query,
            bm25=bm25_store.bm25_index,
            chunks=bm25_store.document_chunks,
            metadata=bm25_store.document_metadata,
            top_k=3,
            user_id=user_id,
            conversation_id=conversation_id,
        )

        hybrid_documents = list(
            dict.fromkeys(filtered_documents + bm25_results)
        )

        # Scored against the question as asked, not the rewrite. BM25 above
        # only adds candidates, so it cannot discard anything -- but the
        # reranker returns a subset, so ranking by the rewrite is a path by
        # which a chunk found for the user's own wording is dropped. It is
        # inert on this content today (unbounded logits, measured at -11.5 to
        # -11.0 against a 0.1 floor), so this changes nothing yet; it stops
        # being a latent discard if the floor is ever retuned.
        final_documents = rerank_documents(
            query=query,
            documents=hybrid_documents,
            top_k=CONTEXT_CHUNKS,
            min_score=0.1,
        )

        # The cross-encoder's floor can reject every candidate, including ones
        # the distance filter accepted. Its scores are unbounded logits, not
        # probabilities, so a fixed floor is not comparable across content --
        # measured scores for a correctly retrieved document ran from -11.5 to
        # -11.0, far below 0.1. Dropping a good semantic match because a
        # secondary ranking signal scored it low leaves the user with "nothing
        # found" while the answer sits in the store.
        if not final_documents:
            logger.debug(
                "Reranking returned nothing; falling back to the nearest of "
                "%d semantic matches",
                len(filtered_documents),
            )

            # By distance, not by the order they were encountered. The lists
            # above are built in dict-insertion order across the searches, so
            # slicing them took whichever chunks happened to come back first.
            #
            # Sorting indices keeps document, metadata and distance aligned,
            # and Python's sort is stable, so equal distances keep their
            # original relative order instead of comparing document text.
            final_documents = [
                filtered_documents[index]
                for index in by_distance[:CONTEXT_CHUNKS]
            ]

        # One slot for the question as asked, whichever path chose the rest.
        #
        # Outside the fallback deliberately. Reranking returns a SUBSET, so
        # when it does produce results it can exclude the chunk the user's own
        # wording found -- and a reservation that only ran when reranking came
        # back empty would not save it. The cross-encoder is inert on this
        # content today, which is why that path needs a test rather than
        # trust.
        #
        # The distances behind these candidates are not comparable with one
        # another: each was measured to a different query vector, so a chunk
        # at 0.9 from the real question and one at 0.4 from a rewrite are not
        # on the same scale. That is how a job-description header lost its
        # place to resume chunks.
        #
        # The check is for ANY primary chunk, not this specific one: if
        # reranking already kept one, nothing is owed.
        if nearest_primary is not None and not any(
            document in primary_documents
            for document in final_documents
        ):
            final_documents = [nearest_primary] + [
                document
                for document in final_documents
                if document != nearest_primary
            ]

            # The least relevant of the previous selection loses its place,
            # and the rest keep the order the ranker gave them.
            final_documents = final_documents[:CONTEXT_CHUNKS]

        logger.debug(
            "Hybrid search: %d semantic + %d BM25 -> %d after reranking",
            len(filtered_documents),
            len(bm25_results),
            len(final_documents),
        )

        # Keep metadata aligned with the final reranked documents
        metadata_by_document = {
            document: metadata
            for document, metadata in zip(
                filtered_documents,
                filtered_metadatas,
            )
        }

        final_metadatas = [
            metadata_by_document[document]
            for document in final_documents
            if document in metadata_by_document
        ]

    else:
        final_metadatas = filtered_metadatas

        # Nothing was reranked on this branch -- the message here previously
        # said "AFTER RERANKING", which was the opposite of what happened.
        logger.debug(
            "Semantic-only search: %d chunks, BM25 index not built",
            len(final_documents),
        )

    # Use the actual retrieved documents as context.
    # Do not rewrite/compress them with an LLM here,
    # because that can introduce information not present
    # in the uploaded documents.

    retrieved_context = "\n\n---\n\n".join(final_documents)

    if not retrieved_context.strip():
        return {
            "prompt": None,
            "documents": [],
            "metadatas": [],
            "distances": [],
        }

    logger.debug(
        "Final context: %d chunks, %d characters",
        len(final_documents),
        len(retrieved_context),
    )

    prompt = build_prompt(
        query,
        [retrieved_context],
    )

    return {
        "prompt": prompt,
        "documents": final_documents,
        "metadatas": final_metadatas,
        "distances": [],
    }
