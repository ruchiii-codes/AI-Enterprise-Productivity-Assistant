"""add pgvector document chunks

Revision ID: c3a1f0b94e27
Revises: b7c41d9e2a05
Create Date: 2026-10-15 00:00:00.000000

Creates the pgvector extension and `document_chunks`, the Postgres copy of the
vector store.

Chroma's data lives under /app/data, declared as an anonymous Docker volume.
Every deployment -- and every environment-property change, since environment
variables cannot be altered on a running container -- starts a new container
with a new volume, so the entrypoint reseeds the store from the image and every
embedding written in production since the image was built is gone. The rows in
`documents` survive, which leaves the application believing it holds documents
it can no longer search. Keeping the vectors in Postgres ends that.

CREATE EXTENSION requires rds_superuser on RDS, which the master user holds.
The application connects as that user, and pgvector is on the supported
extension list for the engine in use (PostgreSQL 18.3).

Nothing is imported here, deliberately. The only vectors reachable at migration
time are the image's seed, which is a developer's local store carrying user_id
and conversation_id values from a different database; importing them would put
development rows into a production table. The production copies are regenerated
by re-uploading, which costs only compute: embeddings are derived data and the
PDFs themselves are in S3.

No vector index. At this size an exact scan is both fast and more accurate than
an approximate one, and it avoids depending on a pgvector new enough for HNSW.
Add one (hnsw, vector_l2_ops) when the table reaches tens of thousands of rows.
The btree index below is what the scope filter actually uses.

NOTE to anyone running `alembic revision --autogenerate` later: document_chunks
is deliberately absent from Base.metadata, because its vector column has no ORM
type in this project. Autogenerate will therefore propose DROP TABLE
document_chunks. Do not accept it.

Skipped on anything other than PostgreSQL. Development and the test suite run
on SQLite, which has neither the extension nor the type, and the entrypoint
runs migrations under `set -e` -- so failing here would stop the container
starting at all.

DOWNGRADING DESTROYS EVERY STORED VECTOR. Set VECTOR_STORE=chroma and let the
environment restart BEFORE running the downgrade: dropping the table while
Postgres is still answering reads takes retrieval down immediately, and the
rows are not recoverable from the dropped table. downgrade() refuses to run
while the flag still points at Postgres, for that reason.
"""
from typing import Sequence, Union

from alembic import op
from server.config import settings

# revision identifiers, used by Alembic.
revision: str = 'c3a1f0b94e27'
down_revision: Union[str, Sequence[str], None] = 'b7c41d9e2a05'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# BAAI/bge-small-en-v1.5, the model in embedding_service, produces 384
# dimensions. A mismatch here is rejected by pgvector on insert rather than
# silently truncating, which is the behaviour we want.
EMBEDDING_DIMENSIONS = 384


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    """Create the extension, the chunk table, and its scope index."""
    if not _is_postgres():
        return

    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.execute(
        f"""
        CREATE TABLE document_chunks (
            id              SERIAL PRIMARY KEY,
            user_id         INTEGER,
            conversation_id INTEGER,
            filename        TEXT,
            chunk_index     INTEGER NOT NULL,
            parent_index    INTEGER NOT NULL,
            content         TEXT NOT NULL,
            parent_content  TEXT NOT NULL,
            embedding       vector({EMBEDDING_DIMENSIONS}) NOT NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )

    # Every search filters on the caller's scope before ranking, so this is
    # the index that earns its keep. user_id leads because a query may supply
    # it alone, while conversation_id never arrives without it.
    op.execute(
        "CREATE INDEX ix_document_chunks_scope "
        "ON document_chunks (user_id, conversation_id)"
    )


def downgrade() -> None:
    """Drop the table. THIS DESTROYS EVERY STORED VECTOR.

    Refused while VECTOR_STORE still points at Postgres. Dropping the table
    out from under the read path takes retrieval down for every user at once,
    and nothing survives to roll forward to -- so the order has to be: set
    VECTOR_STORE=chroma, let the environment restart, then downgrade.

    The extension is left in place: dropping it would fail if anything else
    has come to depend on it, and an unused extension costs nothing.
    """
    if not _is_postgres():
        return

    if settings.pgvector_reads:
        raise RuntimeError(
            "Refusing to drop document_chunks while VECTOR_STORE=pgvector. "
            "Set VECTOR_STORE=chroma, wait for the environment to restart, "
            "then run this downgrade."
        )

    op.execute("DROP INDEX IF EXISTS ix_document_chunks_scope")
    op.execute("DROP TABLE IF EXISTS document_chunks")
