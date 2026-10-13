"""summarize_latest_pdf reads from S3, with local files as the legacy path.

The database is a temporary SQLite file, S3 is mocked, and extraction and the
model call are stubbed -- so nothing here needs AWS, a bucket or a network.
"""

import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server.config import settings
from server.db.base import Base
from server.db.models import Document, User
from server.services.agents import summarization_service as service
from server.services.providers import s3_service

SUMMARY = "a summary"


@pytest.fixture
def session_factory(tmp_path, monkeypatch):
    """Point the service at a throwaway database."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)

    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(service, "SessionLocal", factory)

    try:
        yield factory
    finally:
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture
def stubs(monkeypatch):
    """Record which file was read; never call a model."""
    read_paths = []

    monkeypatch.setattr(
        service,
        "extract_text_from_pdf",
        lambda path: read_paths.append(path) or "document text",
    )
    monkeypatch.setattr(service, "generate_response", lambda prompt: SUMMARY)

    return read_paths


def make_document(factory, *, file_path, s3_key=None, user_id=1):
    session = factory()

    session.add(
        User(
            id=user_id,
            username=f"user{uuid.uuid4().hex[:8]}",
            email=f"user-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="x",
        )
    )
    session.add(
        Document(
            filename="report.pdf",
            file_path=file_path,
            s3_key=s3_key,
            user_id=user_id,
            conversation_id=5,
        )
    )
    session.commit()
    session.close()


def test_a_document_with_a_key_is_fetched_from_s3_and_cleaned_up(
    session_factory, stubs, tmp_path, monkeypatch
):
    downloaded = tmp_path / "downloaded.pdf"
    downloaded.write_bytes(b"%PDF-1.4")

    monkeypatch.setattr(s3_service, "download_to_temp", lambda key: downloaded)

    make_document(session_factory, file_path="ignored.pdf", s3_key="uploads/u1/x.pdf")

    assert service.summarize_latest_pdf(user_id=1, conversation_id=5) == SUMMARY
    assert stubs == [str(downloaded)]

    # The temporary download does not survive the call.
    assert not downloaded.exists()


def test_a_legacy_document_is_read_from_disk(
    session_factory, stubs, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "UPLOAD_DIR", tmp_path)

    local = tmp_path / "u1_abc_report.pdf"
    local.write_bytes(b"%PDF-1.4")

    def fail(key):
        raise AssertionError("S3 must not be used for a legacy document")

    monkeypatch.setattr(s3_service, "download_to_temp", fail)

    make_document(session_factory, file_path=str(local), s3_key=None)

    assert service.summarize_latest_pdf(user_id=1, conversation_id=5) == SUMMARY
    assert stubs == [str(local)]


def test_a_download_failure_returns_none_rather_than_raising(
    session_factory, stubs, monkeypatch
):
    def explode(key):
        raise RuntimeError("s3 unavailable")

    monkeypatch.setattr(s3_service, "download_to_temp", explode)

    make_document(session_factory, file_path="ignored.pdf", s3_key="uploads/u1/x.pdf")

    assert service.summarize_latest_pdf(user_id=1, conversation_id=5) is None
    assert stubs == []


def test_the_temporary_file_is_removed_when_summarization_fails(
    session_factory, stubs, tmp_path, monkeypatch
):
    downloaded = tmp_path / "downloaded.pdf"
    downloaded.write_bytes(b"%PDF-1.4")

    monkeypatch.setattr(s3_service, "download_to_temp", lambda key: downloaded)
    monkeypatch.setattr(
        service,
        "generate_response",
        lambda prompt: (_ for _ in ()).throw(RuntimeError("model down")),
    )

    make_document(session_factory, file_path="ignored.pdf", s3_key="uploads/u1/x.pdf")

    with pytest.raises(RuntimeError):
        service.summarize_latest_pdf(user_id=1, conversation_id=5)

    # Cleanup happens in a finally, so a failure leaves nothing behind.
    assert not downloaded.exists()


def test_a_missing_legacy_file_still_returns_none(
    session_factory, stubs, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "UPLOAD_DIR", tmp_path)

    make_document(
        session_factory,
        file_path=str(tmp_path / "gone.pdf"),
        s3_key=None,
    )

    assert service.summarize_latest_pdf(user_id=1, conversation_id=5) is None


def test_no_document_for_the_user_returns_none(session_factory, stubs):
    make_document(session_factory, file_path="x.pdf", s3_key=None, user_id=1)

    assert service.summarize_latest_pdf(user_id=2, conversation_id=5) is None


def test_an_anonymous_caller_reads_nothing(session_factory, stubs):
    make_document(session_factory, file_path="x.pdf", s3_key="uploads/u1/x.pdf")

    assert service.summarize_latest_pdf() is None
    assert stubs == []


def test_a_path_outside_the_upload_directory_is_refused(
    session_factory, stubs, tmp_path, monkeypatch
):
    outside = tmp_path / "elsewhere"
    outside.mkdir()

    target = outside / "secret.pdf"
    target.write_bytes(b"%PDF-1.4")

    monkeypatch.setattr(settings, "UPLOAD_DIR", tmp_path / "uploads")
    (tmp_path / "uploads").mkdir()

    make_document(session_factory, file_path=str(target), s3_key=None)

    assert service.summarize_latest_pdf(user_id=1, conversation_id=5) is None
    assert stubs == []


def test_path_objects_are_used_for_cleanup(session_factory, stubs, tmp_path, monkeypatch):
    """download_to_temp returns a Path; cleanup relies on that."""
    downloaded = tmp_path / "downloaded.pdf"
    downloaded.write_bytes(b"%PDF-1.4")

    monkeypatch.setattr(s3_service, "download_to_temp", lambda key: Path(downloaded))

    make_document(session_factory, file_path="ignored.pdf", s3_key="uploads/u1/x.pdf")

    assert service.summarize_latest_pdf(user_id=1, conversation_id=5) == SUMMARY
    assert not downloaded.exists()
