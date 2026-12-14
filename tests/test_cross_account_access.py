"""No account may reach another account's conversations, messages or files.

Reported in the sixth round of production testing as a possible IDOR: account
A owned conversation 242, account B requested /messages/242, and the browser
showed HTTP 200 with 88,064 bytes -- with no access_token in account B's
localStorage at all.

This file is the proof, one request at a time, over every conversation-scoped
endpoint and every method. It exists because reading the code is not evidence:
the dependency and the ownership join both looked correct before this was
written, and a reviewer who stops at "it looks right" is how the bug gets
shipped.

Identity comes from the token and only from the token. No endpoint here takes
a user id from the client, and these tests pass an id in the URL that belongs
to somebody else to confirm it is never honoured.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server.auth.security import ALGORITHM, SECRET_KEY, create_access_token
from server.db.base import Base, get_db
from server.db.models import Conversation, Document, Message, User
from server.main import app

PASSWORD = "secret123"


@pytest.fixture
def db_session(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'security.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)

    session = sessionmaker(bind=engine)()

    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture
def client(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db

    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def make_account(db_session, label):
    """A verified user, a conversation they own, and a message in it."""
    user = User(
        username=f"{label}-{uuid.uuid4().hex[:6]}",
        email=f"{label}-{uuid.uuid4().hex[:6]}@example.com",
        hashed_password="x",
        is_verified=True,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)

    conversation = Conversation(
        title=f"{label}'s conversation",
        user_id=user.id,
    )
    db_session.add(conversation)
    db_session.commit()
    db_session.refresh(conversation)

    db_session.add(
        Message(
            conversation_id=conversation.id,
            role="assistant",
            content=f"{label} private content: salary, address, references",
        )
    )
    db_session.add(
        Document(
            user_id=user.id,
            conversation_id=conversation.id,
            filename=f"{label}-resume.pdf",
            file_path=f"/uploads/{label}-resume.pdf",
        )
    )
    db_session.commit()

    return {
        "user": user,
        "conversation": conversation,
        "headers": {
            "Authorization": (
                f"Bearer {create_access_token({'sub': user.email})}"
            )
        },
    }


@pytest.fixture
def accounts(db_session):
    """Account A and account B, each with their own conversation."""
    return {
        "a": make_account(db_session, "alex"),
        "b": make_account(db_session, "blake"),
    }


def conversation_endpoints(conversation_id):
    """Every conversation-scoped route, as (method, path)."""
    return [
        ("get", f"/messages/{conversation_id}"),
        ("delete", f"/conversations/{conversation_id}"),
        ("put", f"/conversations/{conversation_id}/pin"),
    ]


# -------------------------------------------- the reported request itself


def test_the_reported_request_is_refused_without_a_token(client, accounts):
    """Account B, no token, asking for account A's messages."""
    target = accounts["a"]["conversation"].id

    response = client.get(f"/messages/{target}")

    assert response.status_code == 401
    assert "private content" not in response.text


def test_the_reported_request_returns_nothing_with_account_bs_token(
    client, accounts
):
    """Authenticated as B, asking for A's conversation."""
    target = accounts["a"]["conversation"].id

    response = client.get(
        f"/messages/{target}", headers=accounts["b"]["headers"]
    )

    assert response.status_code == 200
    assert response.json() == []
    assert "private content" not in response.text


def test_account_a_still_reads_its_own_messages(client, accounts):
    """The legitimate case the fix must not break."""
    target = accounts["a"]["conversation"].id

    response = client.get(
        f"/messages/{target}", headers=accounts["a"]["headers"]
    )

    assert response.status_code == 200

    body = response.json()

    assert len(body) == 1
    assert "alex private content" in body[0]["content"]


def test_account_b_still_reads_its_own_messages(client, accounts):
    target = accounts["b"]["conversation"].id

    response = client.get(
        f"/messages/{target}", headers=accounts["b"]["headers"]
    )

    assert response.status_code == 200
    assert len(response.json()) == 1


def test_no_part_of_the_other_conversation_leaks(client, accounts):
    """Not the content, not the title, not the ids."""
    target = accounts["a"]["conversation"].id

    response = client.get(
        f"/messages/{target}", headers=accounts["b"]["headers"]
    )

    assert "alex" not in response.text.lower()
    assert str(accounts["a"]["user"].id) not in response.text


# ------------------------------------------- every method, no credentials


@pytest.mark.parametrize("method,path", conversation_endpoints(242))
def test_no_conversation_endpoint_answers_without_a_token(
    client, accounts, method, path
):
    """Including conversation 242, the id from the report."""
    response = getattr(client, method)(path)

    assert response.status_code == 401


@pytest.mark.parametrize(
    "path",
    [
        "/conversations/",
        "/conversations/search?q=private",
        "/documents/",
        "/auth/me",
    ],
)
def test_no_listing_endpoint_answers_without_a_token(client, path):
    assert client.get(path).status_code == 401


def test_chat_is_refused_without_a_token(client, accounts):
    response = client.post(
        "/chat",
        json={
            "question": "what is in this conversation",
            "conversation_id": accounts["a"]["conversation"].id,
        },
    )

    assert response.status_code == 401


def test_upload_is_refused_without_a_token(client, accounts):
    response = client.post(
        "/upload/",
        data={"conversation_id": accounts["a"]["conversation"].id},
        files={"file": ("x.pdf", b"%PDF-1.4", "application/pdf")},
    )

    assert response.status_code == 401


# ------------------------------------- cross-account, with a valid token


def test_account_b_cannot_delete_account_as_conversation(
    client, accounts, db_session
):
    target = accounts["a"]["conversation"].id

    response = client.delete(
        f"/conversations/{target}", headers=accounts["b"]["headers"]
    )

    assert response.status_code == 404

    # Still there.
    assert (
        db_session.query(Conversation).filter(Conversation.id == target).first()
        is not None
    )


def test_account_b_cannot_pin_account_as_conversation(client, accounts):
    target = accounts["a"]["conversation"].id

    response = client.put(
        f"/conversations/{target}/pin", headers=accounts["b"]["headers"]
    )

    assert response.status_code == 404


def test_account_b_cannot_chat_into_account_as_conversation(client, accounts):
    """A turn written here would put B's question in A's history."""
    target = accounts["a"]["conversation"].id

    response = client.post(
        "/chat",
        json={"question": "hello", "conversation_id": target},
        headers=accounts["b"]["headers"],
    )

    assert response.status_code == 404


def test_account_b_cannot_upload_into_account_as_conversation(
    client, accounts
):
    target = accounts["a"]["conversation"].id

    response = client.post(
        "/upload/",
        data={"conversation_id": target},
        files={"file": ("x.pdf", b"%PDF-1.4", "application/pdf")},
        headers=accounts["b"]["headers"],
    )

    assert response.status_code in (403, 404)


def test_account_bs_conversation_list_holds_only_its_own(client, accounts):
    response = client.get("/conversations/", headers=accounts["b"]["headers"])

    assert response.status_code == 200

    titles = [item["title"] for item in response.json()]

    assert titles == ["blake's conversation"]


def test_search_does_not_reach_across_accounts(client, accounts):
    """The content is there to be found; it must not be findable by B."""
    response = client.get(
        "/conversations/search?q=private", headers=accounts["b"]["headers"]
    )

    assert response.status_code == 200
    assert "alex" not in response.text.lower()


def test_account_b_cannot_list_account_as_documents(client, accounts):
    """conversation_id is a client-supplied filter, not an authorisation."""
    target = accounts["a"]["conversation"].id

    response = client.get(
        f"/documents/?conversation_id={target}",
        headers=accounts["b"]["headers"],
    )

    assert response.status_code == 200
    assert response.json() == []
    assert "alex-resume.pdf" not in response.text


def test_account_a_still_lists_its_own_documents(client, accounts):
    target = accounts["a"]["conversation"].id

    response = client.get(
        f"/documents/?conversation_id={target}",
        headers=accounts["a"]["headers"],
    )

    assert response.status_code == 200
    assert [item["filename"] for item in response.json()] == [
        "alex-resume.pdf"
    ]


def test_account_a_can_still_delete_its_own_conversation(client, accounts):
    """The legitimate path, confirmed after all the refusals above."""
    target = accounts["a"]["conversation"].id

    response = client.delete(
        f"/conversations/{target}", headers=accounts["a"]["headers"]
    )

    assert response.status_code == 200


# ------------------------------------------------------- bad credentials


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_a_malformed_token_is_refused(client, accounts):
    target = accounts["a"]["conversation"].id

    response = client.get(
        f"/messages/{target}", headers=bearer("not-a-jwt")
    )

    assert response.status_code == 401


def test_a_token_signed_with_another_key_is_refused(client, accounts):
    """The forgery that would otherwise grant anything."""
    target = accounts["a"]["conversation"].id

    forged = jwt.encode(
        {
            "sub": accounts["a"]["user"].email,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=30),
        },
        "attacker-key",
        algorithm=ALGORITHM,
    )

    response = client.get(f"/messages/{target}", headers=bearer(forged))

    assert response.status_code == 401
    assert "private content" not in response.text


def test_an_expired_token_is_refused(client, accounts):
    target = accounts["a"]["conversation"].id

    expired = jwt.encode(
        {
            "sub": accounts["a"]["user"].email,
            "exp": datetime.now(timezone.utc) - timedelta(minutes=1),
        },
        SECRET_KEY,
        algorithm=ALGORITHM,
    )

    response = client.get(f"/messages/{target}", headers=bearer(expired))

    assert response.status_code == 401


def test_a_token_without_a_subject_is_refused(client, accounts):
    target = accounts["a"]["conversation"].id

    no_subject = jwt.encode(
        {"exp": datetime.now(timezone.utc) + timedelta(minutes=30)},
        SECRET_KEY,
        algorithm=ALGORITHM,
    )

    response = client.get(f"/messages/{target}", headers=bearer(no_subject))

    assert response.status_code == 401


def test_a_token_for_a_deleted_user_is_refused(client, accounts, db_session):
    """Well-formed, correctly signed, and the subject no longer exists."""
    target = accounts["b"]["conversation"].id
    headers = accounts["b"]["headers"]

    db_session.delete(accounts["b"]["user"])
    db_session.commit()

    assert client.get(f"/messages/{target}", headers=headers).status_code == 401


def test_an_empty_bearer_is_refused(client, accounts):
    target = accounts["a"]["conversation"].id

    assert (
        client.get(f"/messages/{target}", headers=bearer("")).status_code
        == 401
    )


def test_an_unsigned_token_is_refused(client, accounts):
    """alg=none, the classic. jose must not accept it."""
    target = accounts["a"]["conversation"].id

    response = client.get(
        f"/messages/{target}",
        headers=bearer(
            "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0."
            "eyJzdWIiOiJhbGV4QGV4YW1wbGUuY29tIn0."
        ),
    )

    assert response.status_code == 401


# ----------------------------------- a conversation that does not exist


def test_an_unknown_conversation_is_not_distinguishable_from_a_foreign_one(
    client, accounts
):
    """Both answer the same way, so the response cannot enumerate ids.

    /messages returns an empty list either way and the mutating routes
    return 404 either way, so a caller learns nothing about whether a
    conversation exists.
    """
    foreign = accounts["a"]["conversation"].id
    headers = accounts["b"]["headers"]

    assert client.get("/messages/999999", headers=headers).json() == (
        client.get(f"/messages/{foreign}", headers=headers).json()
    )

    assert client.delete(
        "/conversations/999999", headers=headers
    ).status_code == client.delete(
        f"/conversations/{foreign}", headers=headers
    ).status_code
