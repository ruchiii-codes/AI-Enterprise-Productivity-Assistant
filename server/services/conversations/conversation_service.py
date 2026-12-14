import logging

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from server.db.models import Conversation
from server.services.providers import s3_service
from server.services.rag import chroma_service, pgvector_service
from server.utils.time_utils import utcnow

logger = logging.getLogger(__name__)


def create_conversation(
    db: Session,
    user_id: int,
    title: str = "New Conversation",
):
    """
    Create a new conversation.
    """

    conversation = Conversation(
        title=title,
        user_id=user_id,
    )

    db.add(conversation)
    db.commit()
    db.refresh(conversation)

    return conversation


def get_conversation(
    db: Session,
    conversation_id: int,
    user_id: int,
):
    """
    Return a conversation owned by the user.
    """

    return (
        db.query(Conversation)
        .filter(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
        .first()
    )


def get_user_conversations(
    db: Session,
    user_id: int,
):
    """
    Return all conversations of a user with message counts.
    """

    conversations = (
        db.query(Conversation)
        .filter(
            Conversation.user_id == user_id
        )
        # Newest first. The id is the only creation-order signal this table
        # has -- Conversation carries no created_at column -- and because ids
        # are unique and monotonic, ordering on it is total: there is no tie
        # for a secondary key to break, which is what a timestamp would have
        # needed. Descending, so the conversation a user just started is the
        # one at the top of their list.
        #
        # Pinned conversations still come first as a group, and still in pin
        # order within it. That grouping is a separate feature from
        # chronological order and is deliberately left as it was.
        .order_by(
            Conversation.is_pinned.desc(),
            Conversation.pinned_at.asc(),
            Conversation.id.desc(),
        )
        .all()
    )

    return [
        {
            "id": conversation.id,
            "title": conversation.title,
            "user_id": conversation.user_id,
            "message_count": len(conversation.messages),
            "is_pinned": conversation.is_pinned,
            "pinned_at": conversation.pinned_at,
        }
        for conversation in conversations
    ]

def update_conversation_title(
    db: Session,
    conversation_id: int,
    user_id: int,
    title: str,
):
    """
    Update the title of a conversation owned by the user.
    """

    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
        .first()
    )

    if conversation is None:
        return None

    conversation.title = title.strip()

    db.commit()
    db.refresh(conversation)

    return conversation

def delete_conversation(
    db: Session,
    conversation_id: int,
    user_id: int,
):
    """
    Delete a conversation owned by the user.
    """

    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
        .first()
    )

    if conversation is None:
        return None

    # Collected BEFORE anything is deleted. The cascade removes the Document
    # rows along with the conversation, and with them the only record of
    # which objects in S3 belonged to it.
    s3_keys = [
        document.s3_key
        for document in conversation.documents
        if document.s3_key
    ]

    # Chunks first, conversation second, one transaction.
    #
    # Order matters even inside a transaction, because the chunks are found
    # BY conversation_id: were the conversation row to go first, anything
    # that then failed would leave rows nothing can locate again. Both
    # statements are in the same session, so they commit together or not at
    # all.
    try:
        pgvector_service.delete_embeddings(
            db,
            conversation_id=conversation_id,
            user_id=user_id,
        )

        db.delete(conversation)
        db.commit()

    except SQLAlchemyError:
        # Nothing has been removed from Chroma or S3 yet, so a rollback here
        # returns the conversation to exactly the state it was in.
        db.rollback()

        logger.exception(
            "Failed to delete conversation %s; rolled back",
            conversation_id,
        )

        raise

    # Past this point the deletion HAS happened. The conversation is gone and
    # the user cannot reach any of it. What follows is cleanup of two stores
    # that cannot join the transaction above, and a failure in either is a
    # remnant to sweep -- not a reason to tell the user their deletion failed,
    # and not something to retry by undoing a commit that already succeeded.
    try:
        chroma_service.delete_embeddings(
            conversation_id=conversation_id,
            user_id=user_id,
        )

    except Exception:
        logger.exception(
            "Conversation %s deleted, but its Chroma chunks remain",
            conversation_id,
        )

    for key in s3_keys:
        try:
            s3_service.delete_object(key)

        # Logged with the key so the object can be found and removed later.
        # Deleting an absent object is not an error in S3, so reaching here
        # means something else went wrong.
        except Exception:
            logger.exception(
                "Conversation %s deleted, but S3 object %s remains",
                conversation_id,
                key,
            )

    return True

def toggle_pin_conversation(
    db: Session,
    conversation_id: int,
    user_id: int,
):
    """
    Toggle the pinned status of a conversation owned by the user.
    """

    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
        .first()
    )

    if conversation is None:
        return None

    if conversation.is_pinned:
        conversation.is_pinned = False
        conversation.pinned_at = None
    else:
        conversation.is_pinned = True
        conversation.pinned_at = utcnow()

    db.commit()
    db.refresh(conversation)

    return conversation

def search_user_conversations(
    db: Session,
    user_id: int,
    query: str,
):
    """
    Search a user's conversations by title or message content.
    """

    search_term = query.strip()

    if not search_term:
        return []

    conversations = (
        db.query(Conversation)
        .filter(Conversation.user_id == user_id)
        .all()
    )

    results = []

    for conversation in conversations:
        title = conversation.title or ""

        title_match = search_term.lower() in title.lower()

        matching_message = None

        if not title_match:
            for message in conversation.messages:
                if search_term.lower() in (message.content or "").lower():
                    matching_message = message
                    break

        if title_match or matching_message:
            result = {
                "id": conversation.id,
                "title": title or "New Conversation",
                "is_pinned": conversation.is_pinned,
                "pinned_at": conversation.pinned_at,
            }

            if matching_message:
                content = matching_message.content or ""
                index = content.lower().find(search_term.lower())

                start = max(0, index - 60)
                end = min(len(content), index + len(search_term) + 100)

                snippet = content[start:end].strip()

                if start > 0:
                    snippet = "..." + snippet

                if end < len(content):
                    snippet += "..."

                result["snippet"] = snippet
            else:
                result["snippet"] = ""

            results.append(result)

    return results
