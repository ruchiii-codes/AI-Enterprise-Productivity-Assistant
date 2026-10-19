"""Message reads must be scoped to the conversation's owner.

`GET /messages/{conversation_id}` authenticates the caller but took the
conversation id straight from the URL, so any signed-in user could read any
conversation by incrementing an integer. Every sibling endpoint -- uploads,
documents, conversations -- already filters on the owner; this one did not.
"""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server.db.base import Base
from server.db.models import Conversation, Message, User
from server.services.conversations.message_service import get_messages


@pytest.fixture
def session(tmp_path):
    """A throwaway database, never the configured one."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)

    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = factory()

    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture
def conversation(session):
    """One conversation owned by `owner`, plus an unrelated `intruder`."""
    owner = User(
        username="owner",
        email="owner@example.com",
        hashed_password="x",
    )
    intruder = User(
        username="intruder",
        email="intruder@example.com",
        hashed_password="x",
    )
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
                content="What is in my document?",
            ),
            Message(
                conversation_id=conversation.id,
                role="assistant",
                content="Something confidential.",
            ),
        ]
    )
    session.commit()

    return conversation, owner, intruder


def test_owner_reads_their_own_messages(session, conversation):
    conversation, owner, _ = conversation

    messages = get_messages(
        db=session,
        conversation_id=conversation.id,
        user_id=owner.id,
    )

    assert [message.role for message in messages] == ["user", "assistant"]


def test_other_user_cannot_read_the_conversation(session, conversation):
    """The regression. Before the fix this returned the owner's messages."""
    conversation, _, intruder = conversation

    messages = get_messages(
        db=session,
        conversation_id=conversation.id,
        user_id=intruder.id,
    )

    assert messages == []


def test_unknown_conversation_returns_nothing(session, conversation):
    """A conversation that does not exist must not fall back to unscoped."""
    _, owner, _ = conversation

    messages = get_messages(
        db=session,
        conversation_id=999999,
        user_id=owner.id,
    )

    assert messages == []
