from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from server.auth.dependencies import get_current_user
from server.db.base import get_db
from server.db.models import User
from server.services.conversations.conversation_service import (
    create_conversation,
    delete_conversation,
    get_user_conversations,
    search_user_conversations,
    toggle_pin_conversation,
)

router = APIRouter(
    prefix="/conversations",
    tags=["Conversations"],
)


@router.post("/")
def new_conversation(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):

    conversation = create_conversation(
        db=db,
        user_id=current_user.id,
    )

    return conversation


@router.get("/")
def list_conversations(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):

    return get_user_conversations(
        db=db,
        user_id=current_user.id,
    )

@router.get("/search")
def search_conversations(
    q: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return search_user_conversations(
        db=db,
        user_id=current_user.id,
        query=q,
    )

@router.delete("/{conversation_id}")
def remove_conversation(
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    deleted = delete_conversation(
        db=db,
        conversation_id=conversation_id,
        user_id=current_user.id,
    )

    # 404, not a 200 whose body says "not found".
    #
    # delete_conversation returns None for a conversation this user does not
    # own, so nothing was ever deleted across accounts -- the authorisation
    # held. What was wrong is that the refusal was reported as success: a
    # caller reading the status code, and anything monitoring or testing by
    # status code, saw 200 and concluded the delete had happened. A refusal
    # that announces itself as success is how this class of bug stays hidden.
    #
    # 404 rather than 403, matching the chat route, and deliberately the same
    # answer a conversation that does not exist gets: 403 would confirm that
    # the id belongs to somebody, which is an enumeration oracle.
    if deleted is None:
        raise HTTPException(
            status_code=404,
            detail="Conversation not found.",
        )

    return {
        "message": "Conversation deleted successfully."
    }

@router.put("/{conversation_id}/pin")
def pin_conversation(
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conversation = toggle_pin_conversation(
        db=db,
        conversation_id=conversation_id,
        user_id=current_user.id,
    )

    # Same policy as the delete route above, for the same reason: the pin was
    # correctly refused, but reporting it as 200 told the caller it had
    # worked.
    if conversation is None:
        raise HTTPException(
            status_code=404,
            detail="Conversation not found.",
        )

    return {
        "message": "Conversation pin status updated.",
        "is_pinned": conversation.is_pinned,
        "pinned_at": conversation.pinned_at,
    }
