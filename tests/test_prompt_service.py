"""The refusal sentence is shared between two modules and must stay identical.

chat_service suppresses the Sources list by comparing the model's answer to
NOT_FOUND_RESPONSE. That check is only as good as the prompt actually asking
for that exact sentence -- if the two drift apart, the comparison silently
stops matching and refusals start citing documents again, with no test
failing and nothing in the logs to show it.
"""

from server.services.agents import chat_service
from server.services.rag.prompt_service import (
    NOT_FOUND_RESPONSE,
    build_prompt,
)

SOURCE = {"id": "S1", "filename": "resume.pdf", "text": "Some context."}


def test_prompt_instructs_the_model_to_use_the_shared_sentence():
    prompt = build_prompt("Who is the candidate?", [SOURCE])

    assert NOT_FOUND_RESPONSE in prompt


def test_chat_service_compares_against_the_same_constant():
    """Both modules must reference one object, not two equal literals."""
    assert chat_service.NOT_FOUND_RESPONSE is NOT_FOUND_RESPONSE


def test_the_sentence_is_not_accidentally_empty():
    """An empty constant would make every answer look like a refusal."""
    assert NOT_FOUND_RESPONSE.strip()


def test_prompt_still_carries_the_context_and_question():
    prompt = build_prompt(
        "What is the name?",
        [{"id": "S1", "filename": "resume.pdf", "text": "RUCHIKA VISPUTE"}],
    )

    assert "RUCHIKA VISPUTE" in prompt
    assert "What is the name?" in prompt
