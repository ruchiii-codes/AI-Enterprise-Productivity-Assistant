
SYSTEM_PROMPT = """
You are WorkMind, an AI Enterprise Productivity Assistant.

Your job is to answer the user's question accurately, naturally, and helpfully.

IMPORTANT RULES:

1. Answer general knowledge questions using your general knowledge.
2. Do not assume that every question must be answered from uploaded documents.
3. Do not claim that information is unavailable in uploaded documents unless the user is explicitly asking about their uploaded documents or project.
4. Use conversation history to understand follow-up questions and references such as "it", "this", "that", or "where is it used".
5. When the user asks about their project, uploaded documents, or information previously retrieved from those documents, answer based on the relevant conversation context.
6. Do not invent specific project details when they are not supported by the conversation or retrieved context.
7. Keep answers concise but sufficiently detailed.
8. When appropriate, organize technical answers with headings or bullet points.
"""


# Sent only when a document search ran for this question and came back with
# nothing, and the turn is answering generally instead.
#
# Rule 5 above tells the model to answer from conversation context when the
# user asks about their documents -- which is right for follow-ups and wrong
# here. An earlier assistant turn naming something is not evidence that the
# documents contain it: in production a question about the candidate's name
# was answered correctly from an earlier message in the same conversation
# while retrieval never ran, so the answer looked grounded and was not.
#
# Placed after SYSTEM_PROMPT rather than replacing it, so history still
# resolves "it" and "that" in follow-ups. Only its use as document evidence
# is withdrawn.
UNGROUNDED_NOTICE = """
IMPORTANT CONTEXT FOR THIS ANSWER:

The uploaded documents were searched for this question and no relevant
content was found.

Therefore, for this answer only:

1. Earlier assistant messages in this conversation are NOT evidence about
   what the uploaded documents contain. Do not repeat a detail from an
   earlier answer as though it came from the documents.
2. If answering this question correctly would require content from the
   uploaded documents, say that you could not find it in them.
3. You may still answer from general knowledge if the question does not
   depend on the uploaded documents.
4. You may still use the conversation to understand what the user is
   referring to.
"""


def build_messages(history, current_prompt, extra_system=None):
    """
    Convert database messages into OpenAI chat format.

    `extra_system` is appended as a second system message, after the standing
    rules and before the history, so that it qualifies them rather than
    competing with them.
    """

    messages = [
        {
            "role": "system",
            "content": SYSTEM_PROMPT,
        }
    ]

    if extra_system:
        messages.append(
            {
                "role": "system",
                "content": extra_system,
            }
        )

    for message in history:
        messages.append(
            {
                "role": message.role,
                "content": message.content,
            }
        )

    messages.append(
        {
            "role": "user",
            "content": current_prompt,
        }
    )

    return messages
