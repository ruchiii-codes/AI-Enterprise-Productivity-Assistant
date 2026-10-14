"""The pgvector migration's dialect guard and downgrade protection.

Alembic's `op` is replaced with a recorder, so no database is touched and no
SQL is executed. What is asserted is which statements the revision *would*
issue, and -- more importantly -- that the downgrade issues none of them while
the read flag still points at Postgres.

Loaded by path because alembic/versions is not an importable package.
"""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.config import settings

MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "c3a1f0b94e27_add_pgvector_document_chunks.py"
)


class FakeOp:
    """Stands in for alembic.op, recording statements instead of running them."""

    def __init__(self, dialect):
        self.executed = []
        self._dialect = dialect

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name=self._dialect))

    def execute(self, statement):
        self.executed.append(str(statement))


@pytest.fixture
def migration(monkeypatch):
    """Load the revision with a recording `op` bound to a chosen dialect."""

    def use(dialect="postgresql"):
        spec = importlib.util.spec_from_file_location(
            "pgvector_migration_under_test", MIGRATION_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        recorder = FakeOp(dialect)
        monkeypatch.setattr(module, "op", recorder)

        return module, recorder

    return use


# ------------------------------------------------- revision identity


def test_the_revision_follows_the_s3_key_revision(migration):
    module, _ = migration()

    assert module.revision == "c3a1f0b94e27"
    assert module.down_revision == "b7c41d9e2a05"


def test_the_dimension_matches_the_embedding_model(migration):
    """BAAI/bge-small-en-v1.5 produces 384 dimensions."""
    module, _ = migration()

    assert module.EMBEDDING_DIMENSIONS == 384


# ------------------------------------------------- upgrade


def test_upgrade_creates_the_extension_table_and_index(migration):
    module, recorder = migration("postgresql")

    module.upgrade()

    statements = " ".join(recorder.executed)

    assert "CREATE EXTENSION IF NOT EXISTS vector" in statements
    assert "CREATE TABLE document_chunks" in statements
    assert "vector(384)" in statements
    assert "CREATE INDEX ix_document_chunks_scope" in statements


def test_upgrade_does_nothing_on_sqlite(migration):
    """The Dockerfile default is SQLite and the entrypoint runs under set -e."""
    module, recorder = migration("sqlite")

    module.upgrade()

    assert recorder.executed == []


# ------------------------------------------------- downgrade guard


def test_downgrade_refuses_while_postgres_answers_reads(
    migration, monkeypatch
):
    """The protection: dropping the table under the read path is unrecoverable."""
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")

    module, recorder = migration("postgresql")

    with pytest.raises(RuntimeError) as raised:
        module.downgrade()

    # Nothing was dropped. This is the assertion that matters most.
    assert recorder.executed == []

    message = str(raised.value)

    assert "VECTOR_STORE=chroma" in message
    assert "document_chunks" in message


def test_downgrade_proceeds_once_the_flag_is_back_on_chroma(
    migration, monkeypatch
):
    monkeypatch.setattr(settings, "VECTOR_STORE", "chroma")

    module, recorder = migration("postgresql")

    module.downgrade()

    statements = " ".join(recorder.executed)

    assert "DROP INDEX IF EXISTS ix_document_chunks_scope" in statements
    assert "DROP TABLE IF EXISTS document_chunks" in statements


def test_the_guard_is_case_insensitive_like_the_flag(migration, monkeypatch):
    """The property is typed by hand into the Elastic Beanstalk console."""
    monkeypatch.setattr(settings, "VECTOR_STORE", "  PgVector  ")

    module, recorder = migration("postgresql")

    with pytest.raises(RuntimeError):
        module.downgrade()

    assert recorder.executed == []


def test_the_dialect_check_runs_before_the_guard(migration, monkeypatch):
    """A SQLite downgrade is a no-op even with the flag set, and must not raise."""
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")

    module, recorder = migration("sqlite")

    module.downgrade()

    assert recorder.executed == []


def test_the_extension_is_never_dropped(migration, monkeypatch):
    """Dropping it would fail if anything else came to depend on it."""
    monkeypatch.setattr(settings, "VECTOR_STORE", "chroma")

    module, recorder = migration("postgresql")

    module.downgrade()

    assert not any("DROP EXTENSION" in s for s in recorder.executed)
