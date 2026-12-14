"""An unusable PDF is the file's fault, and must be reported as such.

Reported in the ninth round of production testing: empty and corrupt PDF
uploads returned HTTP 500. The server had not failed -- it had correctly
determined that the file could not be used -- but process_document was called
without a guard, so whatever the parser raised escaped as an unhandled
exception.

Three distinct failures reached that same 500, confirmed against the real
libraries before any of this was written:

    empty file      -> EmptyFileError: Cannot read an empty file
    truncated/junk  -> PdfStreamError: Stream has ended unexpectedly
    scan, no text   -> ZeroDivisionError from BM25Okapi, which divides by the
                       corpus size to get its average document length

The third is the one worth dwelling on: that PDF parses perfectly and reports
its page count. It fails several steps later, in the search index, for a
reason that has nothing to do with uploading.
"""

import io

import pytest
from pypdf.errors import EmptyFileError, PdfStreamError

from server.services.rag import document_processor
from server.services.rag.errors import (
    NO_EXTRACTABLE_TEXT,
    UNREADABLE_PDF,
    InvalidDocument,
)


@pytest.fixture(scope="module")
def minimal_pdf():
    """A valid single-page PDF, built rather than committed as a binary."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)

    buffer = io.BytesIO()
    writer.write(buffer)

    return buffer.getvalue()


@pytest.fixture
def upload(monkeypatch, tmp_path):
    """Run process_document against a file on disk, with no stores touched.

    Only the boundaries are faked. The PDF parsing and the chunking are the
    real implementations, because they are what decides whether a file is
    usable.
    """
    written = {}

    def run(content: bytes, extracted_text=None):
        path = tmp_path / "uploaded.pdf"
        path.write_bytes(content)

        monkeypatch.setattr(
            document_processor,
            "save_uploaded_file",
            lambda file, user_id: (path, "resume.pdf", None),
        )

        if extracted_text is not None:
            monkeypatch.setattr(
                document_processor,
                "extract_text_from_pdf",
                lambda _: extracted_text,
            )

        monkeypatch.setattr(
            document_processor,
            "generate_embeddings",
            lambda chunks: [[0.0] for _ in chunks],
        )
        monkeypatch.setattr(
            document_processor,
            "store_embeddings",
            lambda **kwargs: written.setdefault("stored", kwargs),
        )
        monkeypatch.setattr(
            document_processor, "_mirror_to_postgres", lambda **kwargs: None
        )
        monkeypatch.setattr(
            document_processor, "get_collection_count", lambda: 1
        )

        return document_processor.process_document(
            file=object(), user_id=7, conversation_id=3
        )

    run.written = written

    return run


# ------------------------------------------------- the three failing files


def test_an_empty_pdf_is_rejected_as_invalid(upload):
    """Zero bytes. Previously EmptyFileError, and a 500."""
    with pytest.raises(InvalidDocument) as raised:
        upload(b"")

    assert raised.value.detail == UNREADABLE_PDF


def test_a_corrupt_pdf_is_rejected_as_invalid(upload):
    """Not a PDF at all. Previously PdfStreamError, and a 500."""
    with pytest.raises(InvalidDocument) as raised:
        upload(b"this is not a pdf, it is a sentence")

    assert raised.value.detail == UNREADABLE_PDF


def test_a_truncated_pdf_is_rejected_as_invalid(upload):
    """A real header and nothing behind it."""
    with pytest.raises(InvalidDocument):
        upload(b"%PDF-1.4\n")


def test_a_pdf_with_no_extractable_text_is_rejected(upload, minimal_pdf):
    """A scan. It parses, reports its pages, and holds nothing to index."""
    with pytest.raises(InvalidDocument) as raised:
        upload(minimal_pdf, extracted_text="")

    assert raised.value.detail == NO_EXTRACTABLE_TEXT


def test_a_pdf_holding_only_whitespace_is_rejected(upload, minimal_pdf):
    """Checked on the chunks, so what the cleaner strips is caught too."""
    with pytest.raises(InvalidDocument) as raised:
        upload(minimal_pdf, extracted_text="   \n\n\t  \n  ")

    assert raised.value.detail == NO_EXTRACTABLE_TEXT


def test_the_rejection_happens_before_anything_is_indexed(
    upload, minimal_pdf
):
    """The ZeroDivisionError was raised inside the index build itself."""
    with pytest.raises(InvalidDocument):
        upload(minimal_pdf, extracted_text="")

    assert "stored" not in upload.written


# ------------------------------------------------------- the messages


def test_the_unreadable_message_tells_the_user_what_to_do():
    assert "could not be read" in UNREADABLE_PDF
    assert "try uploading it again" in UNREADABLE_PDF


def test_the_no_text_message_explains_scans():
    assert "No text could be extracted" in NO_EXTRACTABLE_TEXT
    assert "scan" in NO_EXTRACTABLE_TEXT


def test_no_parser_internals_reach_the_user():
    """A byte offset means nothing to someone uploading a resume."""
    for message in (UNREADABLE_PDF, NO_EXTRACTABLE_TEXT):
        assert "Stream has ended" not in message
        assert "EOF" not in message
        assert "ZeroDivision" not in message


# --------------------------------------------- a good upload still works


def test_a_readable_pdf_is_still_processed(upload, minimal_pdf):
    """The change must not stand between a valid file and ingestion."""
    result = upload(
        minimal_pdf,
        extracted_text="Alex Morgan is an AI Engineer with RAG experience.",
    )

    assert result["filename"] == "resume.pdf"
    assert result["chunks"] >= 1
    assert "stored" in upload.written


# ------------------------------------- the exception types were confirmed

# Recorded so that a pypdf upgrade which changes them fails here, loudly,
# rather than quietly restoring the 500 by raising something else.


def test_pypdf_still_raises_what_the_fix_catches():
    from pypdf import PdfReader

    with pytest.raises(EmptyFileError):
        PdfReader(io.BytesIO(b"")).pages

    with pytest.raises(PdfStreamError):
        PdfReader(io.BytesIO(b"not a pdf")).pages


def test_the_index_still_cannot_take_an_empty_corpus():
    """The reason the no-text check exists, pinned at its source."""
    from server.services.rag.bm25_service import create_bm25_index

    with pytest.raises(ZeroDivisionError):
        create_bm25_index([])


# ----------------------------------------- the status code the user gets

# Driven through the real route, because the status code is the whole
# complaint: a 500 tells the user the server broke, and they retry the same
# unusable file.


@pytest.fixture
def client(tmp_path):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from server.auth.security import create_access_token
    from server.db.base import Base, get_db
    from server.db.models import Conversation, User
    from server.main import app

    engine = create_engine(
        f"sqlite:///{tmp_path / 'upload.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()

    user = User(
        username="alex",
        email="alex@example.com",
        hashed_password="x",
        is_verified=True,
    )
    session.add(user)
    session.commit()
    session.refresh(user)

    conversation = Conversation(title="Chat", user_id=user.id)
    session.add(conversation)
    session.commit()
    session.refresh(conversation)

    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db

    test_client = TestClient(app)
    test_client.headers.update(
        {"Authorization": f"Bearer {create_access_token({'sub': user.email})}"}
    )
    test_client.conversation_id = conversation.id

    try:
        yield test_client
    finally:
        app.dependency_overrides.clear()
        session.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


def post_pdf(client, content):
    return client.post(
        "/upload/",
        data={"conversation_id": client.conversation_id},
        files={"file": ("resume.pdf", content, "application/pdf")},
    )


def test_an_empty_upload_returns_400_not_500(client):
    """The reported failure."""
    response = post_pdf(client, b"")

    assert response.status_code == 400


def test_a_corrupt_upload_returns_400_not_500(client):
    response = post_pdf(client, b"definitely not a pdf")

    assert response.status_code == 400


def test_the_response_carries_a_message_the_frontend_can_show(client):
    """`detail` is what the client's error parser reads."""
    detail = post_pdf(client, b"").json()["detail"]

    assert detail == UNREADABLE_PDF


def test_the_response_is_not_a_server_error_page(client):
    body = post_pdf(client, b"").text

    assert "Internal Server Error" not in body
    assert "Traceback" not in body
