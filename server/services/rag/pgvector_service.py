"""The Postgres copy of the vector store.

Mirrors chroma_service's interface so that retrieval can read from either
without the caller knowing which. Chroma's data lives on a container volume
that no deployment survives; these rows outlive the container.

Raw SQL rather than an ORM model: the vector column has no SQLAlchemy type
without an extra dependency, and declaring the table on Base.metadata with a
custom type would make `alembic revision --autogenerate` the only thing that
understands it. The migration carries the schema instead.

get_parent_documents is NOT duplicated here. It is pure dictionary work on the
result shape -- it touches neither store -- so search_service keeps using
chroma_service's, and both paths feed it the same structure.
"""

import logging

from sqlalchemy import text

from server.db.base import engine

logger = logging.getLogger(__name__)

_TABLE = "document_chunks"


def is_available() -> bool:
    """True when the configured database can hold vectors.

    Development and the test suite run on SQLite, where the migration skips
    itself and the table does not exist. Callers use this to stay quiet there
    rather than attempting a write that cannot succeed.
    """
    return engine.dialect.name == "postgresql"


def _vector_literal(embedding) -> str:
    """Render one embedding as a pgvector input literal.

    repr() rather than a fixed precision: these are float32 values and the
    distance filter is tuned to three decimal places, so rounding on the way
    in would move results for no benefit.
    """
    values = (
        embedding.tolist()
        if hasattr(embedding, "tolist")
        else list(embedding)
    )

    return "[" + ",".join(repr(float(value)) for value in values) + "]"


def store_embeddings(
    chunks,
    embeddings,
    filename,
    parent_chunks=None,
    user_id=None,
    conversation_id=None,
):
    """Store child chunks, their parents and their vectors. Returns the count.

    One transaction for the whole document: a document that half-inserted
    would be worse than one that is absent, because retrieval would return a
    partial answer and look correct.
    """
    # The filename is the user's own wording, so it stays out of the logs.
    logger.debug(
        "Storing %d chunks for user %s, conversation %s",
        len(chunks),
        user_id,
        conversation_id,
    )

    rows = []

    for index, chunk in enumerate(chunks):
        parent = (
            parent_chunks[index]
            if parent_chunks is not None
            else chunk
        )

        rows.append(
            {
                "user_id": user_id,
                "conversation_id": conversation_id,
                "filename": filename,
                "chunk_index": index,
                "parent_index": index,
                "content": chunk,
                "parent_content": parent,
                "embedding": _vector_literal(embeddings[index]),
            }
        )

    if not rows:
        return 0

    statement = text(
        f"""
        INSERT INTO {_TABLE}
            (user_id, conversation_id, filename, chunk_index, parent_index,
             content, parent_content, embedding)
        VALUES
            (:user_id, :conversation_id, :filename, :chunk_index,
             :parent_index, :content, :parent_content,
             CAST(:embedding AS vector))
        """
    )

    with engine.begin() as connection:
        connection.execute(statement, rows)

    return len(rows)


def get_collection_count():
    """Number of stored chunks, across all users."""
    with engine.connect() as connection:
        return connection.execute(
            text(f"SELECT COUNT(*) FROM {_TABLE}")
        ).scalar_one()


def search_embeddings(
    query_embedding,
    top_k=3,
    user_id=None,
    conversation_id=None,
):
    """Return the nearest chunks in chroma_service's result shape.

    The distance is SQUARED L2, which is what Chroma returns: it uses hnswlib,
    whose l2 space reports squared distances. search_service filters on
    `distance < 1.8`, a threshold measured against those values -- returning
    pgvector's plain `<->` here would silently change which chunks pass.

    Ordering uses the bare operator so that a vector index, if one is ever
    added, is still usable; squaring is monotonic, so the order is identical.
    """
    parameters = {
        "query": _vector_literal(query_embedding),
        "top_k": top_k,
    }

    # Filter on whatever scope the caller supplied, matching Chroma: requiring
    # both would make a caller that knew only the user search everyone.
    conditions = []

    if user_id is not None:
        conditions.append("user_id = :user_id")
        parameters["user_id"] = user_id

    if conversation_id is not None:
        conditions.append("conversation_id = :conversation_id")
        parameters["conversation_id"] = conversation_id

    # Built from fixed fragments only; every value is bound.
    where = ""

    if conditions:
        where = "WHERE " + " AND ".join(conditions)

    statement = text(
        f"""
        SELECT content,
               parent_content,
               filename,
               chunk_index,
               parent_index,
               user_id,
               conversation_id,
               POWER(embedding <-> CAST(:query AS vector), 2) AS distance
        FROM {_TABLE}
        {where}
        ORDER BY embedding <-> CAST(:query AS vector)
        LIMIT :top_k
        """
    )

    with engine.connect() as connection:
        rows = list(connection.execute(statement, parameters))

    logger.debug("Retrieved %d chunks from Postgres", len(rows))

    # Chroma nests one list per query. One query is sent here, so the callers
    # that index [0] -- and get_parent_documents, which mutates in place --
    # work against either store unchanged.
    return {
        "documents": [[row.content for row in rows]],
        "metadatas": [
            [
                {
                    "filename": row.filename,
                    "chunk": row.chunk_index,
                    "parent_id": row.parent_index,
                    "parent": row.parent_content,
                    "user_id": row.user_id,
                    "conversation_id": row.conversation_id,
                }
                for row in rows
            ]
        ],
        "distances": [[row.distance for row in rows]],
    }


def delete_embeddings(db, conversation_id: int, user_id: int) -> int:
    """Remove every chunk belonging to one conversation. Returns the count.

    Takes the caller's Session rather than opening its own connection, which
    is the whole point: this runs inside the transaction that deletes the
    conversation row, so the chunks and the conversation go together or
    neither goes. A separate connection would commit independently and could
    leave one without the other.

    Deliberately does NOT commit. The caller owns the transaction.

    `user_id` is redundant -- conversation_id already identifies the owner's
    rows -- and is bound anyway, so that a wrong conversation_id deletes
    nothing rather than another user's chunks.
    """
    if not is_available():
        return 0

    statement = text(
        f"""
        DELETE FROM {_TABLE}
        WHERE conversation_id = :conversation_id
          AND user_id = :user_id
        """
    )

    result = db.execute(
        statement,
        {"conversation_id": conversation_id, "user_id": user_id},
    )

    deleted = result.rowcount or 0

    logger.info(
        "Deleting %d chunk(s) for conversation %s",
        deleted,
        conversation_id,
    )

    return deleted
