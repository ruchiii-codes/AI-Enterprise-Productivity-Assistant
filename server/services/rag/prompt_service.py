"""The grounded RAG prompt, and the parsing of what the model declares back.

Sources used to be reported as "every document that reached the context",
which is what retrieval produced rather than what the answer rested on. A
question answered entirely from a resume still listed an unrelated job
description underneath it, because a chunk of that job description happened
to be among the candidates. The prompt below asks the model to name the
sources it actually used, and `parse_declared_sources` reads that back.

The identifiers are request-scoped labels (S1, S2, ...), not filenames. A
model asked to echo a filename will reformat it -- dropping an extension,
fixing what looks like a typo, collapsing the repeated underscores in
`JD_Delivery_Operations_Lead_RL_Training__2__1__2__1__1_.pdf` -- and the
result no longer matches anything. A two-character label gives it nothing to
tidy up, and every label is validated against the context anyway.
"""

import re

# The exact sentence rule 8 below tells the model to return when the context
# cannot answer the question. Defined once and interpolated into the prompt so
# that callers can recognise the refusal without matching a literal that only
# exists inside an f-string -- if the wording here changes, every check that
# imports this constant changes with it.
NOT_FOUND_RESPONSE = "I couldn't find the answer in the uploaded documents."

# The trailing declaration, e.g. "SOURCES: S1, S3". Anchored to the end
# because the model may legitimately use the word "sources" inside an answer;
# only the final line is the declaration. DOTALL is deliberately not used --
# the identifier list must not run across lines.
_SOURCES_PATTERN = re.compile(
    r"\n*\s*SOURCES\s*:\s*([^\n]*)\s*$",
    re.IGNORECASE,
)

_IDENTIFIER_PATTERN = re.compile(r"S\d+", re.IGNORECASE)

# Past this, the resolved form is not a resolved question any more.
#
# The rewriter is told "Do not answer the question", and this model has
# ignored a conditional instruction four times in this system. A rewrite that
# came back as a full answer would, interpolated below, become ungrounded
# context sitting next to the documents -- the exact thing the grounded path
# exists to prevent. Length is a blunt test, but it is the one that does not
# depend on the model behaving.
MAX_RESOLVED_QUESTION_LENGTH = 300

_WHITESPACE = re.compile(r"\s+")


def _normalise(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip().lower()


def _resolved_question_block(question: str, resolved_question) -> str:
    """The reference-resolution block, or "" when there is nothing to add.

    Returned empty for a standalone question so that the prompt is byte for
    byte the one this function produced before the block existed. The great
    majority of questions are standalone, and a change that alters every
    prompt to fix a minority of them is a worse trade than one that is inert
    outside the case it addresses.
    """

    if not resolved_question or not resolved_question.strip():
        return ""

    if len(resolved_question) > MAX_RESOLVED_QUESTION_LENGTH:
        return ""

    # Compared loosely: a rewrite that differs only in case or spacing has
    # resolved nothing, and saying so in the prompt would be noise.
    if _normalise(question) == _normalise(resolved_question):
        return ""

    return f"""
WHAT THIS QUESTION REFERS TO:

The question above refers back to earlier turns in this conversation. With
those references resolved, it reads:

"{resolved_question.strip()}"

Use this ONLY to understand what the question points at -- which project,
which answer, which "it". The USER QUESTION above is what you must answer,
and its wording governs. If the resolved form asks something different from
what the user actually asked, follow the USER QUESTION.

This resolved form is not document content and is not evidence. Rules 1-12
still apply in full: answer only from the DOCUMENT CONTEXT above.
"""


def _earlier_topic_block(topic, question: str = "") -> str:
    """The fallback referent: what an earlier turn in this conversation asked.

    Used only when the rewrite resolved nothing. A question whose entire
    content is a reference -- "What evidence supports that?" -- cannot be
    answered without one, and the rewrite is not a reliable way to get it:
    the rewriter is told to resolve references and not to answer, and asked
    for the evidence behind a claim it does two other things instead. It
    returns the question unchanged, or it reasons about the pronoun until its
    budget is gone and comes back empty. Both were silently swallowed, and the
    model then received "What evidence supports that?" with no conversation
    attached and correctly reported that the context did not answer it.

    The user's own earlier question, never the assistant's earlier answer.
    That distinction is the whole safety of this block: a previous answer is
    model output, and putting it next to the documents would make it available
    as evidence for the next one -- the contamination UNGROUNDED_NOTICE exists
    to prevent. An earlier question is the user's words, and it carries the
    subject ("my WorkMind project") without asserting anything about it.
    """

    if not topic or not topic.strip():
        return ""

    if len(topic) > MAX_RESOLVED_QUESTION_LENGTH:
        return ""

    # A repeated question names no subject the question does not already
    # carry, and telling the model it "refers back" to itself is noise.
    if question and _normalise(question) == _normalise(topic):
        return ""

    return f"""
WHAT THIS QUESTION REFERS TO:

This question refers back to an earlier turn in this conversation. The
earlier turn asked:

"{topic.strip()}"

Use this ONLY to identify the subject the question points at -- which
project, which document, which "it" or "that". Answer the USER QUESTION
above, about that subject, from the DOCUMENT CONTEXT.

This is an earlier question, not document content and not evidence. Rules
1-12 still apply in full: answer only from the DOCUMENT CONTEXT above.
"""


def build_prompt(
    question: str,
    sources: list[dict],
    resolved_question: str | None = None,
    earlier_topic: str | None = None,
):
    """Build a grounded RAG prompt.

    `sources` is one entry per distinct document in the context:
    {"id": "S1", "filename": "resume.pdf", "text": "..."}. Chunks are grouped
    by document before they get here, so the model sees whole documents to
    cite rather than being asked to reason about chunk boundaries it has no
    reason to care about.

    `resolved_question` is the rewritten query retrieval searched on, included
    so that a referential follow-up has a referent.

    Retrieval was already history-aware and generation was not: the rewriter
    resolves "your previous answer" into something searchable, the right
    chunks come back, and then the model is handed the unresolved question
    with no conversation attached. Asked for the evidence behind an answer it
    cannot see, it correctly reported that the context did not answer the
    question -- a refusal produced by a resume that contained the evidence.

    Passed alongside the original rather than replacing it. Rewrites drift;
    one that wandered from a job description onto a resume is what
    `tests/test_search_service.py` pins. Answering a drifted question would
    trade a loud, honest failure for a quiet, plausible wrong answer.
    """

    blocks = "\n\n".join(
        f"[{source['id']}] {source['filename']}\n{source['text']}"
        for source in sources
    )

    identifiers = ", ".join(source["id"] for source in sources)

    # The rewrite first, because it resolves the question itself rather than
    # merely naming its subject. The earlier turn is the fallback for when it
    # resolved nothing -- never both, so the prompt carries one account of
    # what the question refers to, not two that could disagree.
    resolved_block = _resolved_question_block(question, resolved_question)

    if not resolved_block:
        resolved_block = _earlier_topic_block(earlier_topic, question)

    prompt = f"""
You are WorkMind, an AI Enterprise Knowledge Assistant.

You must answer the user's question using ONLY the information contained
in the provided document context.

STRICT RULES:

1. Use the document context as the only source of truth.
2. If the answer is present anywhere in the context, answer the question.
3. Do not require the context to contain the exact wording of the question.
4. Use semantic understanding to connect the question with relevant information.
5. You may combine information from multiple parts of the context, but only
   when those parts describe the same subject. A technology, model,
   database, framework, chunk size, or configuration value stated for one
   project, role, or document belongs to that one alone. Never attribute it
   to another, and never fill a gap in one subject's description with a
   detail taken from a different subject. If the context does not state a
   detail for the subject being asked about, say so rather than supplying
   the nearest equivalent from elsewhere. When the question compares two
   subjects, answer for each separately and keep their details apart.
6. Do not add facts from your own knowledge.
7. Do not invent qualifications, requirements, experience, or details.
8. If the context genuinely does not contain enough information to answer,
   reply exactly:
   "{NOT_FOUND_RESPONSE}"
9. Answer the question directly.
10. Do not use a fixed answer format such as Definition/Explanation unless
    it naturally fits the question.
11. Keep the answer clear and concise.
12. Use Markdown when useful.

SOURCE ATTRIBUTION:

Each document below is labelled with an identifier in square brackets.
After your answer, add one final line listing ONLY the identifiers of the
documents whose content you actually used:

SOURCES: {identifiers or "S1"}

List only what you used. If you used one document, list one identifier. Do
not list a document you did not draw on. Omit the line entirely if you
answered that the context does not contain the answer.

DOCUMENT CONTEXT:
-----------------

{blocks}

-----------------

USER QUESTION:
{question}
{resolved_block}
ANSWER:
"""

    return prompt


def parse_declared_sources(answer: str, valid_ids):
    """Split a model answer into (clean_answer, declared_ids).

    `declared_ids` is None whenever the declaration cannot be trusted -- no
    line, nothing parseable on it, or not one identifier that belongs to this
    request's context. None means "fall back", and the caller keeps the full
    retrieved list; it never means "no sources". Dropping a correct citation
    because a model skipped a line would be a worse failure than showing one
    document too many.

    Identifiers outside `valid_ids` are discarded rather than failing the
    whole declaration: a model that cites S1 and invents S9 still told us
    something true about S1. If nothing survives, the result is None and the
    caller falls back.
    """

    if not answer:
        return answer, None

    match = _SOURCES_PATTERN.search(answer)

    if match is None:
        return answer, None

    clean_answer = answer[: match.start()].rstrip()

    # An answer that is nothing but a SOURCES line is not an answer. Keep the
    # original text rather than returning an empty string to the user.
    if not clean_answer:
        return answer, None

    valid = {identifier.upper() for identifier in valid_ids}

    declared = []

    for found in _IDENTIFIER_PATTERN.findall(match.group(1)):
        identifier = found.upper()

        if identifier in valid and identifier not in declared:
            declared.append(identifier)

    if not declared:
        return clean_answer, None

    return clean_answer, declared
