"""The newest conversation belongs at the top of the list.

Reported in the fifth round of production testing: the sidebar showed the
oldest conversation first, so the one a user had just started sat at the
bottom of a list they had to scroll to reach.

The ordering was ascending in three places at once -- the ORDER BY here, the
shared comparator in the client, and a third copy of that comparator inlined
in the send handler. The client sorts whatever the API returns, so the server
alone could not have fixed it, and the inline copy would have reverted the
list to oldest-first on the next message sent.

The id is the ordering key because Conversation has no created_at column. It
is also the better key: ids are unique and monotonic, so the order is total
and no two rows can tie. A timestamp can repeat -- two conversations created
in the same millisecond, or a backfill that stamped a batch identically --
and would need a secondary key to stay deterministic.
"""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server.db.base import Base
from server.db.models import Message, User
from server.services.conversations.conversation_service import (
    create_conversation,
    get_user_conversations,
)
from server.utils.time_utils import utcnow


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
def user(session):
    account = User(
        username="alex",
        email="alex@example.com",
        hashed_password="x",
    )
    session.add(account)
    session.commit()
    session.refresh(account)

    return account


def conversations(session, user, titles):
    """Create in the order given, so the last one is the newest."""
    created = []

    for title in titles:
        created.append(
            create_conversation(db=session, user_id=user.id, title=title)
        )

    return created


def titles_of(listed):
    return [item["title"] for item in listed]


# ------------------------------------------------- descending by default


def test_the_newest_conversation_comes_first(session, user):
    """The reported failure, the right way round."""
    conversations(session, user, ["oldest", "middle", "newest"])

    assert titles_of(get_user_conversations(session, user.id)) == [
        "newest",
        "middle",
        "oldest",
    ]


def test_a_single_conversation_is_returned(session, user):
    conversations(session, user, ["only"])

    assert titles_of(get_user_conversations(session, user.id)) == ["only"]


def test_no_conversations_returns_an_empty_list(session, user):
    assert get_user_conversations(session, user.id) == []


def test_the_order_is_strictly_descending_by_id(session, user):
    conversations(session, user, [f"c{index}" for index in range(10)])

    ids = [item["id"] for item in get_user_conversations(session, user.id)]

    assert ids == sorted(ids, reverse=True)


def test_a_conversation_created_now_leads_the_existing_ones(session, user):
    """What the user does every time they start a chat."""
    conversations(session, user, ["first", "second"])

    create_conversation(db=session, user_id=user.id, title="just started")

    assert titles_of(get_user_conversations(session, user.id))[0] == (
        "just started"
    )


# ----------------------------------------------- ties and equal stamps

# Conversation has no timestamp to tie on, which is the point. These pin that
# the ordering stays total regardless of what the pin timestamps do.


def test_identical_pin_timestamps_still_order_deterministically(
    session, user
):
    """Equal secondary keys must not make the result arbitrary."""
    created = conversations(session, user, ["a", "b", "c"])

    stamp = utcnow()

    for conversation in created:
        conversation.is_pinned = True
        conversation.pinned_at = stamp

    session.commit()

    first = titles_of(get_user_conversations(session, user.id))
    second = titles_of(get_user_conversations(session, user.id))

    assert first == second
    assert first == ["c", "b", "a"]


def test_repeated_calls_return_the_same_order(session, user):
    conversations(session, user, ["a", "b", "c", "d"])

    assert get_user_conversations(session, user.id) == (
        get_user_conversations(session, user.id)
    )


# --------------------------------------------- pinning still comes first


def test_pinned_conversations_lead_the_list(session, user):
    """The grouping is a separate feature and must survive the fix."""
    created = conversations(session, user, ["old", "new"])

    created[0].is_pinned = True
    created[0].pinned_at = utcnow()
    session.commit()

    assert titles_of(get_user_conversations(session, user.id)) == [
        "old",
        "new",
    ]


def test_unpinned_conversations_are_newest_first_behind_the_pinned_ones(
    session, user
):
    created = conversations(session, user, ["one", "two", "three", "four"])

    created[1].is_pinned = True
    created[1].pinned_at = utcnow()
    session.commit()

    assert titles_of(get_user_conversations(session, user.id)) == [
        # Pinned.
        "two",
        # The rest, newest first.
        "four",
        "three",
        "one",
    ]


def test_unpinning_returns_a_conversation_to_its_place_in_the_order(
    session, user
):
    created = conversations(session, user, ["one", "two", "three"])

    created[0].is_pinned = True
    created[0].pinned_at = utcnow()
    session.commit()

    assert titles_of(get_user_conversations(session, user.id))[0] == "one"

    created[0].is_pinned = False
    created[0].pinned_at = None
    session.commit()

    assert titles_of(get_user_conversations(session, user.id)) == [
        "three",
        "two",
        "one",
    ]


# ------------------------------------------- the rest of the payload


def test_another_users_conversations_are_not_listed(session, user):
    """Ordering must not have widened what the query returns."""
    other = User(
        username="someone",
        email="someone@example.com",
        hashed_password="x",
    )
    session.add(other)
    session.commit()
    session.refresh(other)

    conversations(session, user, ["mine"])
    create_conversation(db=session, user_id=other.id, title="theirs")

    assert titles_of(get_user_conversations(session, user.id)) == ["mine"]


def test_every_field_the_client_reads_is_still_present(session, user):
    conversations(session, user, ["one"])

    listed = get_user_conversations(session, user.id)[0]

    assert set(listed) == {
        "id",
        "title",
        "user_id",
        "message_count",
        "is_pinned",
        "pinned_at",
    }


def test_message_counts_follow_their_own_conversation(session, user):
    """The count must not be read off a neighbouring row after reordering."""
    created = conversations(session, user, ["quiet", "busy"])

    for index in range(3):
        session.add(
            Message(
                conversation_id=created[1].id,
                role="user",
                content=f"message {index}",
            )
        )

    session.commit()

    listed = get_user_conversations(session, user.id)

    counts = {item["title"]: item["message_count"] for item in listed}

    assert counts == {"busy": 3, "quiet": 0}


def test_the_whole_list_is_returned_without_pagination(session, user):
    """There is no limit or offset on this endpoint, and nothing assumes one.

    Recorded so that adding pagination later has to confront the ordering
    rather than inherit it: an offset over a list whose order changed between
    requests silently skips and repeats rows.
    """
    conversations(session, user, [f"c{index}" for index in range(25)])

    assert len(get_user_conversations(session, user.id)) == 25
