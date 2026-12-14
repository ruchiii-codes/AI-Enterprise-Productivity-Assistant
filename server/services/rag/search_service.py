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

# How many reach the prompt.
#
# Was three, justified by a 61 s chat turn against a ~60 s origin timeout.
# That constraint is gone: nginx's proxy_read_timeout and CloudFront's origin
# Response timeout are both 120 s now, and a seven-chunk turn was measured in
# production at 22.4 s.
#
# Three was also actively wrong for a conversation holding more than one
# document. A resume and a job description between them produce candidates
# that all pass the distance filter, and three slots cannot hold enough of
# either -- "What is the candidate's name?" failed because the resume header
# did not survive the cut, while the same question answered correctly when a
# restart left BM25 unbuilt and all seven candidates reached the prompt.
#
# That is the bug this value fixes, and it is worth being explicit about why
# it was hidden: the two branches below did not enforce the same budget. The
# BM25 branch reranked to CONTEXT_CHUNKS; the semantic-only branch truncated
# nothing and sent everything that passed the filter. The correct answers in
# production came from the branch that ignored this constant.
CONTEXT_CHUNKS = 7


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


def _group_by_document(documents, metadatas):
    """Turn per-chunk context into per-document blocks the model can cite.

    Returns the blocks the prompt renders and a map from each label back to
    one metadata entry for that document, which is what the chat service
    reports as a source once the model says which labels it used.

    Grouped by filename because that is what a citation means to the reader
    and what the UI deduplicates on anyway. Chunks of the same document are
    joined in the order they were selected, so the nearest match leads.

    A chunk whose metadata carries no filename is kept in the context -- it
    is still evidence -- under a stable placeholder, so it can be cited
    rather than silently becoming uncitable.
    """

    blocks = {}

    for document, metadata in zip(documents, metadatas):
        filename = (metadata or {}).get("filename") or "Untitled document"

        if filename not in blocks:
            blocks[filename] = {
                "id": f"S{len(blocks) + 1}",
                "filename": filename,
                "chunks": [],
                "metadata": metadata,
            }

        blocks[filename]["chunks"].append(document)

    sources = [
        {
            "id": block["id"],
            "filename": block["filename"],
            "text": "\n\n---\n\n".join(block["chunks"]),
        }
        for block in blocks.values()
    ]

    source_map = {
        block["id"]: block["metadata"]
        for block in blocks.values()
    }

    return sources, source_map


def _earlier_question(history) -> str | None:
    """The most recent question the user asked before this one.

    The fallback referent for a question that is nothing but a reference, used
    when the rewrite resolved nothing. See _earlier_topic_block.

    User turns only. An assistant turn is model output, and feeding it back
    into the grounded prompt would let one answer become the evidence for the
    next. Messages carry `role` and `content`, and a history entry missing
    either is skipped rather than guessed at.
    """

    if not history:
        return None

    for message in reversed(history):
        if getattr(message, "role", None) != "user":
            continue

        content = getattr(message, "content", None)

        if content and content.strip():
            return content

    return None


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
            "source_map": {},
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

    # Metadata for chunks the BM25 index contributed. Those chunks are not
    # among the semantic candidates, so this is the only place their metadata
    # can come from -- see the mapping built after the branch.
    bm25_metadata = {}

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

        # (chunk, metadata) pairs. Unzipped here so that the text can join the
        # candidate pool while the metadata is kept, rather than being
        # recovered later by looking the text up among the semantic results --
        # which is exactly how a BM25 chunk ended up labelled with another
        # document's filename.
        bm25_documents = [chunk for chunk, _ in bm25_results]

        bm25_metadata = {
            chunk: metadata
            for chunk, metadata in bm25_results
        }

        hybrid_documents = list(
            dict.fromkeys(filtered_documents + bm25_documents)
        )

        # Scored against the question as asked, not the rewrite. BM25 above
        # only adds candidates, so it cannot discard anything -- but the
        # reranker returns a subset, so ranking by the rewrite is a path by
        # which a chunk found for the user's own wording is dropped. It is
        # inert on this content today (unbounded logits, measured at -11.5 to
        # -11.0 against a 0.1 floor), so this changes nothing yet; it stops
        # being a latent discard if the floor is ever retuned.
        reranked = rerank_documents(
            query=query,
            documents=hybrid_documents,
            top_k=CONTEXT_CHUNKS,
            min_score=0.1,
        )

        # Reranking orders the context. It is not allowed to shrink it.
        #
        # The cross-encoder's scores are unbounded logits, not probabilities,
        # so a fixed floor of 0.1 is not comparable across content -- measured
        # scores for a correctly retrieved document ran from -11.5 to -11.0.
        # Whatever that floor admits is therefore close to arbitrary, and
        # until now it decided how much context the model got.
        #
        # The empty case was already handled. The partial one was not, and it
        # is the worse of the two: two or three chunks squeaking over the
        # floor replaced the seven the distance filter had accepted, so the
        # model was asked to answer from a fragment of what retrieval found.
        # A question would fail, and the same question asked again after a
        # restart -- no upload yet, so no BM25 index, so this branch skipped
        # entirely -- would answer correctly from the full seven. That is the
        # intermittency: whether retrieval worked depended on whether anyone
        # had uploaded a document since the process started.
        #
        # So the reranked chunks lead, and the rest of the budget is filled
        # from distance order. Nothing the distance filter accepted is
        # discarded while a slot remains, and the ranking signal still decides
        # what the model reads first. Reranking everything -> unchanged.
        # Reranking nothing -> pure distance order, which is what the old
        # fallback did.
        #
        # By distance, not by the order they were encountered: the lists above
        # are built in dict-insertion order across several searches. Sorting
        # indices keeps document, metadata and distance aligned, and Python's
        # sort is stable, so equal distances keep their original relative
        # order instead of comparing document text.
        final_documents = list(
            dict.fromkeys(
                reranked
                + [filtered_documents[index] for index in by_distance]
            )
        )[:CONTEXT_CHUNKS]

        logger.debug(
            "Hybrid search: %d semantic + %d BM25 -> %d reranked -> %d in "
            "context",
            len(filtered_documents),
            len(bm25_results),
            len(reranked),
            len(final_documents),
        )

    else:
        # The same budget the BM25 branch enforces. This branch used to send
        # every chunk that passed the distance filter, so the context size
        # depended on whether a BM25 index happened to exist -- which depends
        # on whether anyone has uploaded a document since the last restart,
        # because the index lives in module globals. Identical questions got
        # different amounts of context for reasons no one could see.
        #
        # Taken by distance rather than in encounter order, matching the
        # reranking fallback above: these lists are built in dict-insertion
        # order across several searches, so slicing them directly would keep
        # whichever chunks happened to come back first.
        final_documents = [
            filtered_documents[index]
            for index in by_distance[:CONTEXT_CHUNKS]
        ]

        # Nothing was reranked on this branch -- the message here previously
        # said "AFTER RERANKING", which was the opposite of what happened.
        logger.debug(
            "Semantic-only search: %d of %d chunks, BM25 index not built",
            len(final_documents),
            len(filtered_documents),
        )

    # One slot for the question as asked, whichever branch chose the rest.
    #
    # Applied to both branches, not just the reranked one. The semantic-only
    # branch orders purely by distance, and those distances are NOT comparable
    # with one another: each was measured against a different query vector, so
    # a chunk at 0.9 from the real question and one at 0.4 from a rewrite sit
    # on different scales. That is how a job-description header lost its place
    # to resume chunks, and it happens on this branch too.
    #
    # Promoted whether or not it already survived, rather than only when no
    # primary chunk is present. Presence alone was the old guarantee, and it
    # held once the budget grew to seven -- but then the header sat behind
    # three nearer resume chunks, which is not what "reserved" should mean.
    # Leading the context is the point: it is the chunk the user's own wording
    # found, and the one the model should read first.
    #
    # Within the budget, never beyond it. Promotion reorders and then
    # truncates, so the least relevant of the previous selection loses its
    # place and the rest keep the order the ranker or the distance sort gave
    # them. The context never grows past CONTEXT_CHUNKS.
    if nearest_primary is not None:
        final_documents = [nearest_primary] + [
            document
            for document in final_documents
            if document != nearest_primary
        ]

        final_documents = final_documents[:CONTEXT_CHUNKS]

    # Metadata follows the documents, for both branches. Candidates were
    # deduplicated on text upstream, so this mapping is unambiguous.
    #
    # BM25 contributions are registered first and the semantic ones overwrite
    # them: a chunk both paths found is described more fully by the semantic
    # entry, which carries the filename. The BM25 index stores only user and
    # conversation ids.
    metadata_by_document = dict(bm25_metadata)

    metadata_by_document.update(
        {
            document: metadata
            for document, metadata in zip(
                filtered_documents,
                filtered_metadatas,
            )
        }
    )

    # `.get` with a default, never a filter. Dropping unmatched entries made
    # this list shorter than `final_documents`, and the two are zipped
    # together downstream to label the context -- so a single missing entry
    # shifted every chunk after it onto the wrong document's citation and
    # silently discarded the last one. An empty dict keeps the lists the same
    # length, which is the invariant everything downstream relies on; the
    # chunk is then grouped as untitled rather than mislabelled.
    final_metadatas = [
        metadata_by_document.get(document, {})
        for document in final_documents
    ]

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
            "source_map": {},
        }

    logger.debug(
        "Final context: %d chunks, %d characters",
        len(final_documents),
        len(retrieved_context),
    )

    sources, source_map = _group_by_document(final_documents, final_metadatas)

    logger.debug(
        "Context spans %d distinct document(s)",
        len(sources),
    )

    # The question as asked, plus the form retrieval actually searched on.
    #
    # Only the original was sent before, which left a referential follow-up
    # with no referent: the rewrite resolved "your previous answer" well
    # enough to retrieve the right chunks, and the model then received the
    # unresolved wording and no conversation. build_prompt keeps the original
    # authoritative and drops the resolved form when it adds nothing.
    #
    # Gated on there being earlier turns at all. The rewriter rephrases every
    # question, not only referential ones, so without this the prompt would
    # tell the model that a first-turn question "refers back to earlier turns
    # in this conversation" when there are none -- a falsehood stated to a
    # model that has ignored a conditional instruction four times here.
    prompt = build_prompt(
        query,
        sources,
        resolved_question=rewritten_query if history else None,
        earlier_topic=_earlier_question(history),
    )

    return {
        "source_map": source_map,
        "prompt": prompt,
        "documents": final_documents,
        "metadatas": final_metadatas,
        "distances": [],
    }
