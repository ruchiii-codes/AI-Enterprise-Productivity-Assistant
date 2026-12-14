# WorkMind Architecture

This document gives a high-level overview of how WorkMind is structured and how its main AI components work together.

---

## 1. System Architecture

WorkMind is built with a React frontend and a FastAPI backend. The backend handles authentication, conversations, RAG, AI routing, memory, and productivity integrations.

```text
                    ┌───────────────────┐
                    │   React Frontend  │
                    │      WorkMind     │
                    └─────────┬─────────┘
                              │
                              ▼
                    ┌───────────────────┐
                    │   FastAPI Backend │
                    └─────────┬─────────┘
                              │
          ┌───────────────────┼───────────────────┐
          │                   │                   │
          ▼                   ▼                   ▼
    ┌──────────┐       ┌─────────────┐      ┌────────────┐
    │   Auth   │       │  AI + RAG   │      │   Tools    │
    │ & Memory │       │             │      │            │
    └─────┬────┘       └──────┬──────┘      └─────┬──────┘
          │                   │                    │
          │                   ▼                    ├── Gmail
          │        ┌─────────────────────┐         ├── Calendar
          │        │    Vector store     │         ├── GitHub
          │        │  pgvector (prod)    │         └── MCP
          │        │  ChromaDB (local)   │
          │        └─────────────────────┘
          ▼
   ┌───────────────┐
   │ RDS Postgres  │  (SQLite in development)
   └───────────────┘

```

## Main Components

| Component | Purpose |
|---|---|
| React Frontend | Chat, conversations, documents, settings and user interface |
| FastAPI Backend | API layer and application logic |
| Authentication | Registration, login, JWT and email verification |
| Memory | Conversation history and persistence |
| RAG | Document retrieval and context generation |
| Tool Layer | Gmail, Calendar, GitHub and MCP operations |
| Vector store | Chunk embeddings and semantic search — pgvector in production, ChromaDB in development |
| Relational database | User, conversation, document and integration data — RDS PostgreSQL in production, SQLite in development |
| Object storage | Uploaded PDFs — S3 in production, the local filesystem in development |

### Storage selection

Three environment variables decide which of each pair is used:
`DATABASE_URL`, `VECTOR_STORE` and `S3_BUCKET`. No code branches on an
"environment"; each component asks its own setting.

The two vector stores are kept in step rather than swapped. **Every upload is
written to both**, and `VECTOR_STORE` selects only which one answers
retrieval. That makes the read side switchable in either direction without a
deployment and without a backfill, since the store that is not being read is
still current. The Postgres mirror is skipped where it cannot exist —
development and the test suite run on SQLite, where the vector table is not
created — so locally Chroma is the only store. While Chroma answers reads, a failed mirror write to Postgres
is logged and swallowed — the upload genuinely did succeed and the user can
search it. Once Postgres answers reads, the same failure means the document is
unsearchable, so the upload fails instead of lying about it.

Chroma's data lives on the container's volume, which no deployment survives.
That is the reason for keeping vectors in Postgres at all.

---

## 2. RAG Pipeline

WorkMind uses Retrieval-Augmented Generation to answer questions using uploaded documents.

```text
PDF Upload
    ↓
Text Extraction
    ↓
Cleaning + Parent-Child Chunking
    ↓
Embeddings
    ↓
Vector store  (ChromaDB, mirrored to pgvector on Postgres)
    ↓
User Query
    ↓
Query Rewriting + Multi-Query + HyDE
    ↓
Semantic Search + BM25
    ↓
Hybrid Retrieval
    ↓
Cross-Encoder Reranking
    ↓
Context Compression
    ↓
LLM
    ↓
Answer
```

| Component | Purpose |
|---|---|
| Embeddings | Represent document chunks as vectors |
| Semantic Search | Find content with similar meaning |
| BM25 | Find relevant keyword matches |
| Hybrid Search | Combine semantic and keyword results |
| Reranker | Reorder results by relevance |
| Context Compression | Keep only useful retrieved information |

Additional retrieval techniques include query rewriting, multi-query retrieval, HyDE, and parent-child retrieval.

### Retrieval settings

| Setting | Value | Purpose |
|---|---|---|
| Embedding model | `BAAI/bge-small-en-v1.5` (384-dim) | Chunk and query vectors |
| Reranker | `cross-encoder/ms-marco-MiniLM-L-6-v2` | Reorders hybrid candidates |
| Candidates per query | 10 | Fetched per search before filtering |
| Context budget | 7 chunks | Passed to the model |
| Distance cutoff | 1.8 | Candidates further away are dropped |

These last three were tuned against `data/evaluation_questions.json`. A
different corpus would need them re-measured.

Two properties of this stage are deliberate and worth stating, because both
were once otherwise:

- **Reranking orders the context; it never shrinks it.** Anything the distance
  filter accepted is kept while a slot in the budget remains. A relevance
  floor applied to unbounded logits is not comparable across content, so it
  must not be what decides how much context the model receives.
- **The question as asked is always searched**, alongside every rewrite and
  expansion of it. A rewrite that drifts can add candidates but cannot replace
  the original.

### Grounding

Generation is history-aware as well as retrieval. A follow-up such as "what
evidence supports that?" carries its referent into the prompt in one of two
forms: the rewritten, reference-resolved question, or — when the rewrite
resolved nothing — the most recent **user** turn.

Never an earlier *assistant* turn. A previous answer is model output, and
placing it beside the documents would let one answer become the evidence for
the next. An earlier question is the user's own words and names a subject
without asserting anything about it.

The original question always remains authoritative; the resolved form is
supplied only to identify what the question points at, and is dropped when it
adds nothing.

---

## 3. Agentic AI & Orchestration

WorkMind uses a planner-based approach to decide how a request should be handled.

```text
User Request
     ↓
   Planner
     ↓
 Route / Intent
     │
 ┌───┼────────────┐
 ▼   ▼            ▼
RAG Summary     Tool
                  ↓
             Orchestrator
                  ↓
          External Service
                  ↓
              Response
```

| Component | Purpose |
|---|---|
| Planner | Determines the required route and action |
| Retriever | Retrieves relevant document context |
| Summarizer | Creates concise summaries |
| Tool Dispatcher | Executes the selected tool |
| Orchestrator | Coordinates multi-step workflows |

WorkMind supports workflows where one tool's result is used by another tool.
Three chained workflows are implemented:

- GitHub → Gmail
- Calendar → Gmail
- Gmail → Calendar

### Deterministic routing overrides

The planner is an LLM, and three of its decisions are taken in code instead.
Each is a case where no prompt wording could fix the outcome, because the
classifier either cannot express the answer or has been observed ignoring the
instruction:

| Override | Why |
|---|---|
| A whole-document summary classified as retrieval | "Summarize this document" is not a search for a passage; it needs the summarization route, not the seven most relevant chunks |
| `direct_llm` while documents exist | The planner has returned it for document questions despite being told documents were present. Retrieval runs anyway, and the turn answers generally only if the search finds nothing |
| GitHub activity requested by email | Two integrations in one sentence, which the single-tool schema cannot represent. Asked for both, the classifier named neither tool, and the turn explained to the user how to call the GitHub API themselves while holding a live GitHub connection |

The predicate for the GitHub-by-email override lives in the planner and is
imported by the orchestrator, so the routing decision and the workflow it
routes to cannot drift apart.

---

## 4. Productivity Integrations

### Gmail

WorkMind can:

- Search emails
- Read messages
- Summarize emails
- Send emails
- Use email results in workflows

### Google Calendar

WorkMind can:

- View upcoming events
- Search events
- View tomorrow's events
- Create events
- Use calendar results in workflows

### GitHub

WorkMind can:

- View the connected GitHub account
- List repositories
- View issues
- View pull requests
- Get repository details
- View recent activity

---

## 5. Model Context Protocol (MCP)

WorkMind includes MCP support for connecting AI workflows with external tools.

```text
WorkMind Agent
      ↓
   MCP Client
      ↓
   MCP Server
      ↓
 External Tools
```

MCP provides a standard interface for exposing tools and capabilities to the AI system.
---

## 6. Evaluation

The retrieval pipeline is evaluated by comparing different retrieval approaches.

```text
Semantic Retrieval
        ↓
Hybrid Retrieval
        ↓
Hybrid + Reranking
```

| Metric | What it measures |
|---|---|
| Precision@K | Relevance of retrieved results |
| Recall@K | Coverage of relevant results |
| MRR | Position of the first relevant result |
| Hit Rate | Whether a relevant result was retrieved |
| Failure Analysis | Common retrieval failure cases |

---

## 7. Security

WorkMind uses several layers of application security.

| Area | Implementation |
|---|---|
| Authentication | JWT-based authentication |
| Passwords | bcrypt hashing |
| Email | Email verification |
| Password Reset | Emailed single-use token, hashed at rest, 1-hour expiry |
| APIs | Protected authenticated routes |
| User Isolation | User-specific data and integrations |
| Rate Limiting | Per-endpoint request limits (slowapi) |
| Secrets | Environment variables |

OAuth is used for connected productivity services such as Gmail, Google Calendar, and GitHub.

### Password Reset

`POST /auth/forgot-password` issues a `secrets.token_urlsafe(32)` token,
emails it as a `{FRONTEND_URL}/reset-password?token=...` link, and stores only
its **SHA-256 hash** on the user row. Lookup hashes the presented token, so
read access to the database alone cannot reset anyone's password — this is
deliberately stricter than the verification token, which is stored in plaintext.

The token expires after **one hour**, rather than the 24 hours allowed for
email verification, because a reset token grants account takeover. It is
cleared on use, so a link cannot be replayed.

The endpoint returns the **same 200 response whether or not the address is
registered**. Responding differently would turn it into an oracle for
discovering which emails have accounts.

`POST /auth/reset-password` validates the token and expiry, sets the new hash,
clears the token, and marks the account verified — whoever followed the link
has demonstrated control of the inbox.

### Rate Limits

Applied by slowapi, keyed on client address:

| Endpoint | Limit |
|---|---|
| `POST /auth/login` | 10/minute |
| `POST /auth/register` | 5/minute |
| `POST /auth/forgot-password` | 5/minute |
| `POST /auth/reset-password` | 5/minute |
| `POST /chat` | 30/minute |

Sensitive values such as API keys, OAuth secrets, email credentials, and JWT secrets should never be committed to the repository.
