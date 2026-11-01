import logging
import uuid

import chromadb
from chromadb.config import Settings as ChromaSettings

from server.config import settings

logger = logging.getLogger(__name__)

# Create a persistent ChromaDB client
chroma_client = chromadb.PersistentClient(
    path=str(settings.CHROMA_DIR),
    settings=ChromaSettings(anonymized_telemetry=False)
)

# Create or get the collection
collection = chroma_client.get_or_create_collection(
    name="documents"
)

def store_embeddings(
    chunks,
    embeddings,
    filename,
    parent_chunks=None,
    user_id=None,
    conversation_id=None,
):
    """
    Store child chunks and their parent chunks in ChromaDB.
    """
    # The filename is the user's own wording, so it stays out of the logs.
    logger.debug(
        "Storing %d chunks for user %s, conversation %s",
        len(chunks),
        user_id,
        conversation_id,
    )

    ids = []
    documents = []
    metadatas = []

    document_id = str(uuid.uuid4())

    for i, chunk in enumerate(chunks):
        ids.append(f"{document_id}_child_{i}")
        documents.append(chunk)

        parent = (
            parent_chunks[i]
            if parent_chunks is not None
            else chunk
        )

        metadatas.append({
            "filename": filename,
            "chunk": i,
            "parent_id": i,
            "parent": parent,
            "user_id": user_id,
            "conversation_id": conversation_id,
        })

    collection.add(
        ids=ids,
        documents=documents,
        embeddings=embeddings.tolist(),
        metadatas=metadatas,
    )

def get_collection_count():
    """
    Returns the number of stored documents.
    """
    return collection.count()

def search_embeddings(
    query_embedding,
    top_k=3,
    user_id=None,
    conversation_id=None,
):
    """
    Search the most relevant document chunks.
    """

    query_kwargs = {
        "query_embeddings": [query_embedding.tolist()],
        "n_results": top_k,
    }

    # Filter on whatever scope the caller supplied. Requiring both ids meant a
    # caller that knew only the user searched every user's chunks instead.
    conditions = []

    if user_id is not None:
        conditions.append({"user_id": user_id})

    if conversation_id is not None:
        conditions.append({"conversation_id": conversation_id})

    if len(conditions) == 1:
        query_kwargs["where"] = conditions[0]
    elif conditions:
        query_kwargs["where"] = {"$and": conditions}

    results = collection.query(**query_kwargs)

    return results

def get_parent_documents(results):
    """
    Replace retrieved child chunks with their parent documents.

    Deduplicated on the parent text, not on parent_id. parent_id is the
    child's index within its own document, so every document in a
    conversation has a chunk 0 -- keying on it silently discarded the second
    document's match, and with it the answer, whenever a conversation held
    more than one document. Parent text identifies a parent across documents,
    and where two documents genuinely contain the same passage, returning it
    once is what we want anyway.

    distances is filtered in step with documents and metadatas. It used to be
    left untouched while the other two shrank, which desynchronised all three:
    search_documents extends three parallel lists and then zips them, so a
    chunk was scored with another chunk's distance and passed or failed the
    `< 1.8` filter on the wrong value.
    """

    if not results or not results.get("documents"):
        return results

    documents = results["documents"][0]
    metadatas = results["metadatas"][0]

    # Query results always carry distances; a caller that built the dict by
    # hand may not, and the placeholders keep zip() from truncating.
    has_distances = bool(results.get("distances"))

    distances = (
        results["distances"][0]
        if has_distances
        else [None] * len(documents)
    )

    parent_documents = []
    parent_metadatas = []
    parent_distances = []

    seen_parents = set()

    for document, metadata, distance in zip(
        documents,
        metadatas,
        distances,
    ):
        parent = metadata.get("parent", document)

        if parent in seen_parents:
            continue

        seen_parents.add(parent)

        parent_documents.append(parent)
        parent_metadatas.append(metadata)
        parent_distances.append(distance)

    results["documents"][0] = parent_documents
    results["metadatas"][0] = parent_metadatas

    if has_distances:
        results["distances"][0] = parent_distances

    return results


def delete_embeddings(conversation_id: int, user_id: int) -> None:
    """Remove every chunk belonging to one conversation.

    The filter mirrors search_embeddings exactly -- the same two metadata
    fields, the same `$and` shape -- because a delete that matched differently
    from the search would remove a different set of rows than the one the
    user can see.

    Chroma is not part of the caller's database transaction, so this runs
    after that transaction has committed. The Postgres rows are the record
    that matters; anything left here is a remnant to sweep, not a failure
    that should undo a deletion the user already asked for.
    """
    collection.delete(
        where={
            "$and": [
                {"user_id": user_id},
                {"conversation_id": conversation_id},
            ]
        }
    )

    logger.info(
        "Deleted Chroma chunks for conversation %s",
        conversation_id,
    )
