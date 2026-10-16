"""The Postgres vector store, its dual-write, and the read-side flag.

The engine is replaced with a recorder in every test, so nothing here needs
PostgreSQL, pgvector, or a network. What is asserted is the SQL that would be
sent and the shape that comes back -- in particular that the shape matches
chroma_service's, since get_parent_documents and search_documents consume
either one without knowing which.
"""

import logging
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError

from server.config import settings
from server.services.rag import (
    document_processor,
    pgvector_service,
    search_service,
)


class FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def scalar_one(self):
        return self._rows[0][0] if self._rows else 0


class FakeConnection:
    def __init__(self, calls, rows):
        self._calls = calls
        self._rows = rows

    def execute(self, statement, parameters=None):
        self._calls.append((str(statement), parameters))

        return FakeResult(self._rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class FakeEngine:
    """Records statements instead of executing them."""

    def __init__(self, rows=(), dialect="postgresql"):
        self.calls = []
        self.rows = list(rows)
        self.dialect = SimpleNamespace(name=dialect)

    def begin(self):
        return FakeConnection(self.calls, self.rows)

    def connect(self):
        return FakeConnection(self.calls, self.rows)


def chunk_row(content="a chunk", parent="a parent", distance=0.81):
    """One row shaped as the SELECT returns it."""
    return SimpleNamespace(
        content=content,
        parent_content=parent,
        filename="report.pdf",
        chunk_index=0,
        parent_index=0,
        user_id=7,
        conversation_id=3,
        distance=distance,
    )


@pytest.fixture
def engine(monkeypatch):
    """Install a recording engine; the test chooses the rows it returns."""

    def use(rows=(), dialect="postgresql"):
        fake = FakeEngine(rows=rows, dialect=dialect)
        monkeypatch.setattr(pgvector_service, "engine", fake)

        return fake

    return use


# ------------------------------------------------- availability


def test_postgres_can_hold_vectors(engine):
    engine(dialect="postgresql")

    assert pgvector_service.is_available() is True


def test_sqlite_cannot_hold_vectors(engine):
    """Development and the test suite run here; the migration skips it too."""
    engine(dialect="sqlite")

    assert pgvector_service.is_available() is False


# ------------------------------------------------- literals


def test_an_embedding_is_rendered_as_a_pgvector_literal():
    assert pgvector_service._vector_literal([0.5, -1.25, 2.0]) == (
        "[0.5,-1.25,2.0]"
    )


def test_a_numpy_style_embedding_is_converted_first():
    """generate_embeddings returns numpy arrays, not lists."""

    class Arrayish:
        def tolist(self):
            return [1.0, 2.0]

    assert pgvector_service._vector_literal(Arrayish()) == "[1.0,2.0]"


# ------------------------------------------------- writes


def test_one_row_is_inserted_per_chunk(engine):
    fake = engine()

    stored = pgvector_service.store_embeddings(
        chunks=["first", "second"],
        embeddings=[[0.1], [0.2]],
        filename="report.pdf",
        parent_chunks=["parent one", "parent two"],
        user_id=7,
        conversation_id=3,
    )

    assert stored == 2

    statement, parameters = fake.calls[0]

    assert "INSERT INTO document_chunks" in statement
    assert len(parameters) == 2


def test_each_chunk_is_paired_with_its_own_parent(engine):
    fake = engine()

    pgvector_service.store_embeddings(
        chunks=["first", "second"],
        embeddings=[[0.1], [0.2]],
        filename="report.pdf",
        parent_chunks=["parent one", "parent two"],
        user_id=7,
        conversation_id=3,
    )

    _, parameters = fake.calls[0]

    assert parameters[0]["content"] == "first"
    assert parameters[0]["parent_content"] == "parent one"
    assert parameters[1]["content"] == "second"
    assert parameters[1]["parent_content"] == "parent two"


def test_the_chunk_itself_is_the_parent_when_none_is_given(engine):
    fake = engine()

    pgvector_service.store_embeddings(
        chunks=["only"],
        embeddings=[[0.1]],
        filename="report.pdf",
        user_id=7,
        conversation_id=3,
    )

    _, parameters = fake.calls[0]

    assert parameters[0]["parent_content"] == "only"


def test_the_caller_scope_is_stored_on_every_row(engine):
    """User isolation depends on these columns being present to filter on."""
    fake = engine()

    pgvector_service.store_embeddings(
        chunks=["a", "b"],
        embeddings=[[0.1], [0.2]],
        filename="report.pdf",
        user_id=7,
        conversation_id=3,
    )

    _, parameters = fake.calls[0]

    assert all(row["user_id"] == 7 for row in parameters)
    assert all(row["conversation_id"] == 3 for row in parameters)


def test_storing_nothing_touches_no_database(engine):
    fake = engine()

    assert pgvector_service.store_embeddings(
        chunks=[],
        embeddings=[],
        filename="report.pdf",
        user_id=7,
    ) == 0

    assert fake.calls == []


# ------------------------------------------------- reads


def test_the_result_has_chroma_s_shape(engine):
    """search_documents indexes [0] on each key, whichever store answered."""
    engine(rows=[chunk_row()])

    results = pgvector_service.search_embeddings(
        [0.1], user_id=7, conversation_id=3
    )

    assert set(results) == {"documents", "metadatas", "distances"}
    assert results["documents"] == [["a chunk"]]
    assert results["distances"] == [[0.81]]


def test_the_metadata_keys_match_chroma(engine):
    """get_parent_documents reads parent_id and parent; sources render these."""
    engine(rows=[chunk_row()])

    results = pgvector_service.search_embeddings([0.1], user_id=7)

    assert results["metadatas"][0][0] == {
        "filename": "report.pdf",
        "chunk": 0,
        "parent_id": 0,
        "parent": "a parent",
        "user_id": 7,
        "conversation_id": 3,
    }


def test_the_distance_is_squared_to_match_chroma(engine):
    """Chroma uses hnswlib's l2 space, which reports squared distances.

    search_documents filters on `distance < 1.8`, measured against those. A
    bare `<->` here would quietly change which chunks pass the filter.
    """
    fake = engine(rows=[chunk_row()])

    pgvector_service.search_embeddings([0.1], user_id=7)

    statement, _ = fake.calls[0]

    assert "POWER(embedding <-> CAST(:query AS vector), 2)" in statement


def test_results_are_ordered_by_the_bare_operator(engine):
    """Squaring is monotonic, so ordering on <-> keeps any future index usable."""
    fake = engine(rows=[chunk_row()])

    pgvector_service.search_embeddings([0.1], user_id=7)

    statement, _ = fake.calls[0]

    assert "ORDER BY embedding <-> CAST(:query AS vector)" in statement


def test_both_scopes_are_filtered_when_both_are_given(engine):
    fake = engine(rows=[chunk_row()])

    pgvector_service.search_embeddings([0.1], user_id=7, conversation_id=3)

    statement, parameters = fake.calls[0]

    assert "user_id = :user_id" in statement
    assert "conversation_id = :conversation_id" in statement
    assert parameters["user_id"] == 7
    assert parameters["conversation_id"] == 3


def test_a_user_without_a_conversation_still_filters_by_user(engine):
    """Requiring both would make this caller search every user's chunks."""
    fake = engine(rows=[chunk_row()])

    pgvector_service.search_embeddings([0.1], user_id=7)

    statement, parameters = fake.calls[0]

    assert "user_id = :user_id" in statement
    assert "conversation_id" not in statement.split("WHERE")[1].split("ORDER")[0]
    assert "conversation_id" not in parameters


def test_no_scope_means_no_where_clause(engine):
    fake = engine(rows=[chunk_row()])

    pgvector_service.search_embeddings([0.1])

    statement, _ = fake.calls[0]

    assert "WHERE" not in statement


def test_an_empty_store_returns_empty_lists_not_an_error(engine):
    engine(rows=[])

    results = pgvector_service.search_embeddings([0.1], user_id=7)

    assert results["documents"] == [[]]
    assert results["metadatas"] == [[]]
    assert results["distances"] == [[]]


def test_the_count_queries_the_chunk_table(engine):
    fake = engine(rows=[(42,)])

    assert pgvector_service.get_collection_count() == 42

    statement, _ = fake.calls[0]

    assert "SELECT COUNT(*) FROM document_chunks" in statement


# ------------------------------------------------- dual write


@pytest.fixture
def mirror_args():
    return {
        "chunks": ["a"],
        "embeddings": [[0.1]],
        "filename": "report.pdf",
        "parent_chunks": ["a"],
        "user_id": 7,
        "conversation_id": 3,
    }


def test_nothing_is_mirrored_when_postgres_cannot_hold_vectors(
    monkeypatch, mirror_args
):
    """Quiet on SQLite rather than warning on every development upload."""
    monkeypatch.setattr(pgvector_service, "is_available", lambda: False)
    monkeypatch.setattr(
        pgvector_service,
        "store_embeddings",
        lambda **kwargs: pytest.fail("must not be called"),
    )

    document_processor._mirror_to_postgres(**mirror_args)


def test_a_failure_does_not_break_the_upload_while_chroma_is_read(
    monkeypatch, mirror_args, caplog
):
    """The upload worked and the user can search; an error would be false."""
    monkeypatch.setattr(pgvector_service, "is_available", lambda: True)
    monkeypatch.setattr(settings, "VECTOR_STORE", "chroma")

    def explode(**kwargs):
        raise RuntimeError("postgres unavailable")

    monkeypatch.setattr(pgvector_service, "store_embeddings", explode)

    with caplog.at_level(logging.ERROR):
        document_processor._mirror_to_postgres(**mirror_args)

    assert any(
        "Could not mirror" in record.getMessage()
        for record in caplog.records
    )


def test_a_failure_raises_once_postgres_answers_reads(
    monkeypatch, mirror_args
):
    """Then the same failure means the document is unsearchable."""
    monkeypatch.setattr(pgvector_service, "is_available", lambda: True)
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")

    def explode(**kwargs):
        raise RuntimeError("postgres unavailable")

    monkeypatch.setattr(pgvector_service, "store_embeddings", explode)

    with pytest.raises(RuntimeError):
        document_processor._mirror_to_postgres(**mirror_args)


def test_a_successful_mirror_is_recorded(monkeypatch, mirror_args, caplog):
    monkeypatch.setattr(pgvector_service, "is_available", lambda: True)
    monkeypatch.setattr(
        pgvector_service, "store_embeddings", lambda **kwargs: 1
    )

    with caplog.at_level(logging.INFO):
        document_processor._mirror_to_postgres(**mirror_args)

    assert any(
        "Mirrored 1 chunks to Postgres" in record.getMessage()
        for record in caplog.records
    )


# ------------------------------------------------- read routing


def test_reads_go_to_chroma_by_default(monkeypatch):
    monkeypatch.setattr(settings, "VECTOR_STORE", "chroma")

    monkeypatch.setattr(
        search_service, "search_embeddings", lambda *a, **k: "chroma"
    )
    monkeypatch.setattr(
        pgvector_service,
        "search_embeddings",
        lambda *a, **k: pytest.fail("must not be called"),
    )

    assert search_service._search(object(), user_id=7) == "chroma"


def test_reads_go_to_postgres_when_the_flag_is_set(monkeypatch):
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    monkeypatch.setattr(pgvector_service, "is_available", lambda: True)

    monkeypatch.setattr(
        search_service,
        "search_embeddings",
        lambda *a, **k: pytest.fail("must not be called"),
    )
    monkeypatch.setattr(
        pgvector_service, "search_embeddings", lambda *a, **k: "postgres"
    )

    assert search_service._search(object(), user_id=7) == "postgres"


def test_the_flag_is_read_case_insensitively(monkeypatch):
    """It is typed by hand into an Elastic Beanstalk property."""
    monkeypatch.setattr(settings, "VECTOR_STORE", "  PgVector  ")

    assert settings.pgvector_reads is True


def test_the_flag_falls_back_to_chroma_where_postgres_cannot_hold_vectors(
    monkeypatch,
):
    """A production flag must not break development on SQLite."""
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    monkeypatch.setattr(pgvector_service, "is_available", lambda: False)

    monkeypatch.setattr(
        search_service, "search_embeddings", lambda *a, **k: "chroma"
    )

    assert search_service._search(object(), user_id=7) == "chroma"


def test_a_database_failure_falls_back_to_chroma(monkeypatch, caplog):
    """The flag set before the migration ran would otherwise 500 every turn.

    execute() is called outside the try in chat_service, so an error escaping
    here reaches the client as an unexplained 500 on every chat request.
    """
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    monkeypatch.setattr(pgvector_service, "is_available", lambda: True)

    def explode(*args, **kwargs):
        raise ProgrammingError(
            "SELECT 1",
            {},
            Exception('relation "document_chunks" does not exist'),
        )

    monkeypatch.setattr(pgvector_service, "search_embeddings", explode)
    monkeypatch.setattr(
        search_service, "search_embeddings", lambda *a, **k: "chroma"
    )

    with caplog.at_level(logging.ERROR):
        assert search_service._search(object(), user_id=7) == "chroma"

    assert any(
        "falling back to Chroma" in record.getMessage()
        for record in caplog.records
    )


def test_a_code_bug_is_not_swallowed_by_the_fallback(monkeypatch):
    """A TypeError from pgvector_service is a bug, not a database fault.

    Hiding it behind Chroma results that look correct is how it would survive
    to production unnoticed.
    """
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    monkeypatch.setattr(pgvector_service, "is_available", lambda: True)

    def explode(*args, **kwargs):
        raise TypeError("embedding is not iterable")

    monkeypatch.setattr(pgvector_service, "search_embeddings", explode)
    monkeypatch.setattr(
        search_service,
        "search_embeddings",
        lambda *a, **k: pytest.fail("Chroma must not answer for a code bug"),
    )

    with pytest.raises(TypeError):
        search_service._search(object(), user_id=7)


def test_the_fallback_keeps_the_caller_scope(monkeypatch):
    """Isolation has to survive the fallback, not just the happy path."""
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    monkeypatch.setattr(pgvector_service, "is_available", lambda: True)

    def explode(*args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("connection lost"))

    monkeypatch.setattr(pgvector_service, "search_embeddings", explode)

    seen = {}

    def record(
        query_embedding, top_k=None, user_id=None, conversation_id=None
    ):
        seen["user_id"] = user_id
        seen["conversation_id"] = conversation_id

        return "chroma"

    monkeypatch.setattr(search_service, "search_embeddings", record)

    assert search_service._search(
        object(), user_id=7, conversation_id=3
    ) == "chroma"

    assert seen == {"user_id": 7, "conversation_id": 3}


def test_the_scope_is_passed_through_to_whichever_store_answers(monkeypatch):
    """Isolation is enforced by the store; the router must not drop it."""
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    monkeypatch.setattr(pgvector_service, "is_available", lambda: True)

    seen = {}

    def record(
        query_embedding, top_k=None, user_id=None, conversation_id=None
    ):
        seen["user_id"] = user_id
        seen["conversation_id"] = conversation_id

        return {}

    monkeypatch.setattr(pgvector_service, "search_embeddings", record)

    search_service._search(object(), user_id=7, conversation_id=3)

    assert seen == {"user_id": 7, "conversation_id": 3}
