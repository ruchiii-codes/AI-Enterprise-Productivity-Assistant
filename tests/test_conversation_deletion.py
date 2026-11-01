"""Deleting a conversation must remove what it was made of.

The row went away and everything behind it stayed: embeddings in
document_chunks and Chroma, PDFs in S3. A user who deleted a conversation
kept its document text in the system indefinitely, searchable by nothing but
present in storage.

Two properties are pinned here. The Postgres side is atomic -- chunks and
conversation go together or neither goes -- and the two stores that cannot
join that transaction are cleaned afterwards, where a failure is logged as a
remnant rather than reported to the user as a deletion that did not happen.
"""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server.db.base import Base
from server.db.models import Conversation, Document, Message, User
from server.services.conversations import conversation_service
from server.services.conversations.conversation_service import (
    delete_conversation,
)


@pytest.fixture
def session(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)

    db = sessionmaker(bind=engine)()

    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture
def stores(monkeypatch):
    """Record what the non-transactional stores were asked to remove."""
    calls = {"chroma": [], "s3": [], "pgvector": []}

    monkeypatch.setattr(
        conversation_service.chroma_service,
        "delete_embeddings",
        lambda conversation_id, user_id: calls["chroma"].append(
            (conversation_id, user_id)
        ),
    )
    monkeypatch.setattr(
        conversation_service.s3_service,
        "delete_object",
        lambda key: calls["s3"].append(key),
    )

    # SQLite has no document_chunks table, so the real helper returns 0.
    # Recorded here to prove it is called inside the transaction.
    def fake_delete(db, conversation_id, user_id):
        calls["pgvector"].append((conversation_id, user_id))
        return 0

    monkeypatch.setattr(
        conversation_service.pgvector_service,
        "delete_embeddings",
        fake_delete,
    )

    return calls


@pytest.fixture
def owned(session):
    """One conversation with a message and two documents, plus an intruder."""
    owner = User(username="o", email="o@e.com", hashed_password="x")
    intruder = User(username="i", email="i@e.com", hashed_password="x")
    session.add_all([owner, intruder])
    session.commit()

    conversation = Conversation(title="Private", user_id=owner.id)
    session.add(conversation)
    session.commit()

    session.add_all(
        [
            Message(
                conversation_id=conversation.id,
                role="user",
                content="a question",
            ),
            Document(
                filename="resume.pdf",
                file_path="/tmp/resume.pdf",
                s3_key="uploads/u1/resume.pdf",
                user_id=owner.id,
                conversation_id=conversation.id,
            ),
            Document(
                filename="jd.pdf",
                file_path="/tmp/jd.pdf",
                s3_key="uploads/u1/jd.pdf",
                user_id=owner.id,
                conversation_id=conversation.id,
            ),
        ]
    )
    session.commit()

    return conversation, owner, intruder


# ------------------------------------------------------ successful delete


def test_the_conversation_and_its_rows_are_removed(session, owned, stores):
    conversation, owner, _ = owned

    assert delete_conversation(session, conversation.id, owner.id) is True

    assert session.query(Conversation).count() == 0
    assert session.query(Message).count() == 0
    assert session.query(Document).count() == 0


def test_chunks_are_deleted_within_the_transaction(session, owned, stores):
    conversation, owner, _ = owned

    delete_conversation(session, conversation.id, owner.id)

    assert stores["pgvector"] == [(conversation.id, owner.id)]


def test_chroma_is_cleaned_with_the_same_scope(session, owned, stores):
    conversation, owner, _ = owned

    delete_conversation(session, conversation.id, owner.id)

    assert stores["chroma"] == [(conversation.id, owner.id)]


def test_every_s3_object_is_removed(session, owned, stores):
    conversation, owner, _ = owned

    delete_conversation(session, conversation.id, owner.id)

    assert sorted(stores["s3"]) == [
        "uploads/u1/jd.pdf",
        "uploads/u1/resume.pdf",
    ]


def test_documents_without_an_s3_key_are_skipped(session, owned, stores):
    """Rows written before object storage existed have only file_path."""
    conversation, owner, _ = owned

    session.add(
        Document(
            filename="old.pdf",
            file_path="/tmp/old.pdf",
            s3_key=None,
            user_id=owner.id,
            conversation_id=conversation.id,
        )
    )
    session.commit()

    delete_conversation(session, conversation.id, owner.id)

    assert None not in stores["s3"]
    assert len(stores["s3"]) == 2


# ---------------------------------------------------- ownership isolation


def test_another_user_cannot_delete_it(session, owned, stores):
    conversation, _, intruder = owned

    assert delete_conversation(session, conversation.id, intruder.id) is None

    # Nothing removed, nowhere.
    assert session.query(Conversation).count() == 1
    assert session.query(Document).count() == 2
    assert stores == {"chroma": [], "s3": [], "pgvector": []}


def test_an_unknown_conversation_deletes_nothing(session, owned, stores):
    _, owner, _ = owned

    assert delete_conversation(session, 999999, owner.id) is None

    assert session.query(Conversation).count() == 1
    assert stores["s3"] == []


# ------------------------------------------------------------- rollback


def test_a_database_failure_rolls_back_and_raises(
    session, owned, stores, monkeypatch
):
    """Nothing may be removed from S3 or Chroma on a failed delete."""
    conversation, owner, _ = owned

    def explode(db, conversation_id, user_id):
        raise SQLAlchemyError("relation does not exist")

    monkeypatch.setattr(
        conversation_service.pgvector_service, "delete_embeddings", explode
    )

    with pytest.raises(SQLAlchemyError):
        delete_conversation(session, conversation.id, owner.id)

    assert session.query(Conversation).count() == 1
    assert session.query(Document).count() == 2

    # The external stores were never touched, so there is nothing to undo.
    assert stores["chroma"] == []
    assert stores["s3"] == []


# -------------------------------------- failures after the commit lands


def test_a_chroma_failure_does_not_fail_the_deletion(
    session, owned, stores, monkeypatch
):
    """The conversation is already gone; saying otherwise would be a lie."""
    conversation, owner, _ = owned

    def explode(conversation_id, user_id):
        raise RuntimeError("chroma unreachable")

    monkeypatch.setattr(
        conversation_service.chroma_service, "delete_embeddings", explode
    )

    assert delete_conversation(session, conversation.id, owner.id) is True

    assert session.query(Conversation).count() == 0

    # S3 cleanup still runs: one store failing must not skip the other.
    assert len(stores["s3"]) == 2


def test_a_missing_s3_object_does_not_fail_the_deletion(
    session, owned, stores, monkeypatch
):
    conversation, owner, _ = owned

    def explode(key):
        raise RuntimeError("NoSuchKey")

    monkeypatch.setattr(
        conversation_service.s3_service, "delete_object", explode
    )

    assert delete_conversation(session, conversation.id, owner.id) is True
    assert session.query(Conversation).count() == 0


def test_one_failing_s3_object_does_not_strand_the_others(
    session, owned, stores, monkeypatch
):
    conversation, owner, _ = owned

    attempted = []

    def sometimes_explode(key):
        attempted.append(key)

        if key.endswith("resume.pdf"):
            raise RuntimeError("NoSuchKey")

    monkeypatch.setattr(
        conversation_service.s3_service, "delete_object", sometimes_explode
    )

    assert delete_conversation(session, conversation.id, owner.id) is True

    # Both were attempted, not just the ones before the failure.
    assert len(attempted) == 2


def test_a_post_commit_failure_is_logged_with_the_key(
    session, owned, stores, monkeypatch, caplog
):
    """The log is the only record of what still needs sweeping."""
    conversation, owner, _ = owned

    monkeypatch.setattr(
        conversation_service.s3_service,
        "delete_object",
        lambda key: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    with caplog.at_level("ERROR"):
        delete_conversation(session, conversation.id, owner.id)

    assert "uploads/u1/resume.pdf" in caplog.text
