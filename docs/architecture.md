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

### Main Components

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

`DATABASE_URL`, `VECTOR_STORE` and `S3_BUCKET` decide which of each pair is
used. No code branches on an "environment"; each component reads its own
setting.

The two vector stores are kept in step rather than swapped: **every upload is
written to both**, and `VECTOR_STORE` selects only which one answers
retrieval. The read side is therefore switchable in either direction with no
backfill and no deployment. The Postgres mirror is skipped on SQLite, where
the vector table is not created, so development and tests use Chroma alone.

Chroma's data lives on the container volume, which no deployment survives —
that is why vectors are kept in Postgres at all. See
[Switching the vector store](deployment.md#switching-the-vector-store) for the
operational detail.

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

### Retrieval settings

| Setting | Value | Purpose |
|---|---|---|
| Embedding model | `BAAI/bge-small-en-v1.5` (384-dim) | Chunk and query vectors |
| Reranker | `cross-encoder/ms-marco-MiniLM-L-6-v2` | Reorders hybrid candidates |
| Candidates per query | 10 | Fetched per search before filtering |
| Context budget | 7 chunks | Passed to the model |
| Distance cutoff | 1.8 | Candidates further away are dropped |

The last three were tuned against `data/evaluation_questions.json` and would
need re-measuring on a different corpus.

Two properties of this stage are deliberate:

- **Reranking orders the context; it never shrinks it.** Anything the distance
  filter accepted is kept while a budget slot remains. A relevance floor on
  unbounded logits is not comparable across content, so it must not decide how
  much context the model receives.
- **The question as asked is always searched**, alongside every rewrite and
  expansion. A rewrite that drifts can add candidates but never replace the
  original.

### Grounding

A follow-up such as "what evidence supports that?" carries its referent into
the prompt as either the rewritten, reference-resolved question or — when the
rewrite resolved nothing — the most recent **user** turn.

Never an earlier *assistant* turn: a previous answer is model output, and
placing it beside the documents would let one answer become the evidence for
the next. The original question stays authoritative; the resolved form only
identifies what it points at, and is dropped when it adds nothing.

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

The planner is an LLM, and three of its decisions are taken in code instead —
each a case where no prompt wording could fix the outcome, because the
classifier either cannot express the answer or has been observed ignoring the
instruction:

| Override | Why |
|---|---|
| A whole-document summary classified as retrieval | "Summarize this document" is not a search for a passage; it needs the summarization route, not the seven most relevant chunks |
| `direct_llm` while documents exist | The planner returns it for document questions despite being told documents are present. Retrieval runs anyway, and the turn answers generally only if the search finds nothing |
| GitHub activity requested by email | Two integrations in one sentence, which the single-tool schema cannot represent. Asked for both, the classifier named neither |

The predicate for the GitHub-by-email override lives in the planner and is
imported by the orchestrator, so the routing decision and the workflow it
routes to cannot drift apart.

---

## 4. Productivity Integrations

All three connect by OAuth, and each one's results can feed a chained
workflow.

| Integration | Operations |
|---|---|
| Gmail | Search, read, summarize and send emails |
| Google Calendar | View upcoming events, search, view tomorrow's events, create events |
| GitHub | View the connected account, list repositories, view issues and pull requests, repository details, recent activity |

---

## 5. Model Context Protocol (MCP)

MCP gives the agent a standard interface for exposing tools and capabilities
to external systems.

```text
WorkMind Agent
      ↓
   MCP Client
      ↓
   MCP Server
      ↓
 External Tools
```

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
| Secrets | Environment variables, never committed — see [Deployment](deployment.md#4-environment-variables) |

### Password Reset

`POST /auth/forgot-password` issues a `secrets.token_urlsafe(32)` token, emails
it as a `{FRONTEND_URL}/reset-password?token=...` link, and stores only its
**SHA-256 hash**. Lookup hashes the presented token, so read access to the
database alone cannot reset anyone's password — deliberately stricter than the
verification token, which is stored in plaintext.

Three further properties:

- **One-hour expiry**, against 24 hours for email verification, because a reset
  token grants account takeover. It is cleared on use, so a link cannot be
  replayed.
- **The same 200 response whether or not the address is registered.** Differing
  would make the endpoint an oracle for which emails have accounts.
- `POST /auth/reset-password` **marks the account verified** — whoever followed
  the link has demonstrated control of the inbox.

### Rate Limits

Applied by slowapi, keyed on client address:

| Endpoint | Limit |
|---|---|
| `POST /auth/login` | 10/minute |
| `POST /auth/register` | 5/minute |
| `POST /auth/forgot-password` | 5/minute |
| `POST /auth/reset-password` | 5/minute |
| `POST /chat` | 30/minute |
