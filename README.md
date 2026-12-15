# WorkMind – AI Enterprise Productivity Assistant

[![CI](https://github.com/ruchiii-codes/AI-Enterprise-Productivity-Assistant/actions/workflows/ci.yml/badge.svg)](https://github.com/ruchiii-codes/AI-Enterprise-Productivity-Assistant/actions/workflows/ci.yml)

WorkMind is an AI-powered productivity assistant that brings document intelligence, conversational memory, and productivity tools into one workspace.

It combines RAG, agent-based routing, and integrations with Gmail, Google Calendar, and GitHub to let users ask questions and perform tasks using natural language.

**[Live demo](https://main.d2mxtlhcn93mnr.amplifyapp.com)** · [Architecture](docs/architecture.md) · [Deployment](docs/deployment.md)

---

## Live Demo

WorkMind runs on AWS at
**[main.d2mxtlhcn93mnr.amplifyapp.com](https://main.d2mxtlhcn93mnr.amplifyapp.com)**.

Sign up with any email address — a verification link arrives immediately, and
the account is ready to use. Upload a PDF, then ask a question about it to see
retrieval and citations in action.

<!--
  DEMO ACCOUNT -- uncomment once the account exists (see the README checklist
  in the project notes). Use a password that protects nothing else.

| | |
|---|---|
| Email | `demo@example.com` |
| Password | `your-throwaway-password` |

  Anything uploaded to the demo account is visible to anyone who signs in with it.
-->

<!--
  SCREENSHOT -- drop a PNG at docs/images/rag-answer.png and uncomment:

![A grounded answer with its source citations](docs/images/rag-answer.png)
-->

---

## Features

| Area | Capabilities |
|---|---|
| 📄 **Document AI & RAG** | PDF processing, semantic search, BM25, hybrid retrieval, reranking, context compression |
| 💬 **Memory** | Persistent conversations, follow-ups, conversation search, pinning |
| 🤖 **Agents** | Planner, retriever, summarization, tool orchestration |
| 📧 **Gmail** | Search, read, summarize, send emails |
| 📅 **Calendar** | View, search, create events, scheduling workflows |
| 🐙 **GitHub** | Repositories, issues, pull requests, repository details, activity |
| 🔌 **MCP** | MCP client/server and external tool integration |
| 🔐 **Security** | JWT authentication, bcrypt, email verification, password reset, rate limiting, protected APIs |

---

## Tech Stack

| Layer | Technology |
|---|---|
| Frontend | React, Vite |
| Backend | Python, FastAPI |
| LLM | OpenRouter (`openai/gpt-oss-20b`) |
| Embeddings | SentenceTransformers (`BAAI/bge-small-en-v1.5`, 384-dim) |
| Search | Semantic Search + BM25 |
| Reranking | Cross-Encoder (`cross-encoder/ms-marco-MiniLM-L-6-v2`) |
| Migrations | Alembic |
| Observability | Langfuse (optional) |
| Integrations | Gmail, Google Calendar, GitHub |
| Protocol | MCP |
| Deployment | AWS |

### Storage

The relational database and the vector store are both configurable, and
development and production deliberately run different ones:

| | Local default | Production |
|---|---|---|
| Application data | SQLite (`data/assistant.db`) | RDS PostgreSQL |
| Vectors | ChromaDB (`data/chroma_db`) | pgvector, in the same RDS instance |
| Uploaded PDFs | Local filesystem (`data/uploads`) | S3 |

Nothing in the code changes between the two — `DATABASE_URL`, `VECTOR_STORE`
and `S3_BUCKET` do. Setting `ENVIRONMENT=production` makes the application
*refuse to start* on SQLite, because a database on a container filesystem does
not survive a redeploy.

**Writes go to both vector stores; only reads follow `VECTOR_STORE`.** Keeping
the store that is not being read current means the read side can be switched
either way without a deployment and without a backfill. The code default is
`chroma`; production sets `pgvector`.

---

## Architecture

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
              ┌────────────────────┼────────────────────┐
              │                    │                    │
              ▼                    ▼                    ▼
        ┌───────────┐       ┌────────────┐      ┌──────────────┐
        │   Agents  │       │    RAG     │      │    Tools     │
        │  Planner  │       │ Semantic   │      │ Gmail        │
        │ Retriever │       │ + BM25     │      │ Calendar     │
        │ Summarize │       │ + Reranker │      │ GitHub       │
        └───────────┘       └─────┬──────┘      │ MCP          │
                                  │             └──────────────┘
                                  ▼
                       ┌─────────────────────┐
                       │    Vector store     │
                       │  pgvector (prod)    │
                       │  ChromaDB (local)   │
                       └─────────────────────┘
```

For the detailed architecture, see [Architecture Documentation](docs/architecture.md).

---

## Multi-Tool Workflows

WorkMind can combine multiple tools in a single request.

**GitHub → Gmail**

Find my recent GitHub activity and email me a summary.

**Calendar → Gmail**

Check my calendar for tomorrow and email me a summary.

**Gmail → Calendar**

Find my recent WorkMind emails and add a summary to my calendar.

---

## Project Structure

```text
AI-Enterprise-Productivity-Assistant/
├── frontend/                   # React frontend
├── server/                     # FastAPI backend
│   ├── main.py                 # App factory, middleware, router registration
│   ├── config.py               # Typed settings (pydantic-settings)
│   ├── api/                    # HTTP routers (thin)
│   ├── auth/                   # JWT, password hashing, dependencies
│   ├── db/                     # Engine, session, SQLAlchemy models
│   ├── schemas/                # Pydantic request/response models
│   ├── services/
│   │   ├── rag/                # Ingestion + retrieval pipeline
│   │   ├── agents/             # Planner, orchestrator, chat, summarization
│   │   ├── tools/              # Tool dispatch
│   │   ├── conversations/      # Conversation + message persistence
│   │   ├── integrations/       # Gmail, Calendar, GitHub
│   │   ├── mcp/                # MCP client + server
│   │   ├── multi_tool/         # Multi-tool selection and execution
│   │   ├── providers/          # LLM and email clients
│   │   └── evaluation/         # Retrieval and agent evaluation
│   └── utils/                  # Cache, rate limiter
├── alembic/                    # Database migrations
├── scripts/                    # Evaluation and maintenance scripts
├── tests/                      # Tests
├── docs/                       # Technical documentation
├── Dockerfile
├── pyproject.toml
├── requirements.txt            # Direct dependencies
├── requirements-dev.txt        # Test + lint tooling
├── requirements.lock.txt       # Exact resolved environment
└── README.md
```

---

## Run Locally

### Backend

```bash
git clone https://github.com/ruchiii-codes/AI-Enterprise-Productivity-Assistant.git
cd AI-Enterprise-Productivity-Assistant

python -m venv .venv
.venv\Scripts\activate          # source .venv/bin/activate on macOS/Linux

pip install -r requirements-dev.txt
copy .env.example .env          # cp .env.example .env on macOS/Linux

# Create/upgrade the database schema
alembic upgrade head

uvicorn server.main:app --reload
```

`OPENROUTER_API_KEY` and `JWT_SECRET_KEY` are required; the app fails at
startup with a clear message if either is missing. Everything else has a
development default: SQLite, a local ChromaDB directory and local file
storage, so no AWS account is needed to run or develop against it. The
embedding and reranking models download on first use.

### Tests

Backend:

```bash
pytest
ruff check server tests
```

Frontend:

```bash
cd frontend
npm run test:run       # Vitest, once -- what CI runs
npm run test:coverage  # with a coverage report
npm run lint
```

CI runs all of these on every push and pull request; see
[.github/workflows/ci.yml](.github/workflows/ci.yml).

### Database migrations

Schema changes are managed by Alembic, never by editing tables by hand:

```bash
alembic revision --autogenerate -m "describe the change"
alembic upgrade head
```

### Frontend

```bash
cd frontend
npm install
cp .env.example .env     # copy .env.example .env on Windows
npm run dev
```

The frontend reads one variable, `VITE_API_BASE_URL`, which defaults to
`http://localhost:8000`. API keys, OAuth credentials and email settings belong
in the **backend** `.env` at the repository root, never here — anything Vite
builds is public. See [frontend/README.md](frontend/README.md).

> Never commit a real `.env` file.

---

## Known Limitations

Measured against the deployed system rather than the design, and listed here
because knowing where a system is weak is part of running it.

**Hybrid retrieval is semantic-only in practice.** The BM25 index is built in
process memory at upload time, so it is lost on every restart and replaced —
not extended — by each new upload. Retrieval therefore runs on embeddings
alone unless a document was uploaded since the container last started.

**Reranking currently has no effect on the final ordering.** The cross-encoder
returns unbounded logits, measured between −11.5 and −11.0 on this content
against a `min_score` floor of 0.1 — so the floor admits nothing and the
ordering falls through to vector distance. Reranking is also explicitly not
allowed to *shrink* the context: whatever the distance filter accepted is kept
while a slot remains. It used to be allowed to, which meant a floor that is
not comparable across content was deciding how much context the model
received.

**Source attribution is best-effort.** The model is asked to declare which
documents it used, and the declaration is validated against the retrieved
context. When it omits or mangles that declaration — which happens more often
on long, multi-part questions — the system falls back to citing everything
retrieved. It never drops a correct citation, but it does sometimes list a
document the answer did not rely on.

**Routing is corrected deterministically, not trusted.** The planner is an
LLM, and three of its decisions are now overridden in code rather than
prompted for. It has been observed returning `direct_llm` for document
questions despite being told documents were present; when documents exist,
retrieval runs regardless, and the turn answers generally only if that search
finds nothing. It also cannot represent a request naming two integrations —
its schema has room for one tool — so "find my GitHub activity and email me a
summary" is matched in code and routed to the chained workflow. The cost of
the first override is roughly 15–20 seconds added to general questions asked
in a conversation that holds documents.

**Latency, and a thin timeout margin.** A document-grounded turn makes five
sequential LLM calls and typically completes in 15–30 seconds. Each call is
bounded at 45 seconds while the proxy chain in front of the app allows 120, so
a turn in which several calls run slow can exhaust the request before the
answer is written. Multi-query expansion and HyDE are independent and could
run concurrently; they do not.

**Retrieval tuning is corpus-specific.** The distance cutoff (1.8) and the
seven-chunk context budget were tuned against the evaluation set in
`data/evaluation_questions.json`. A different corpus would need them
re-measured.

**Single-instance assumptions.** Rate limiting keeps its counters in process
memory unless `REDIS_URL` is set, so configured limits multiply by the number
of workers and instances.

---

## Documentation

| Document | Description |
|---|---|
| [Architecture](docs/architecture.md) | RAG, agents, integrations, MCP, evaluation, and security |
| [Deployment](docs/deployment.md) | AWS deployment and production configuration |

---

## Deployment

WorkMind runs on AWS.

```text
          React Frontend                    FastAPI Backend
                │                                  │
                ▼                                  ▼
          AWS Amplify  ──────── HTTPS ──────▶  CloudFront
                                                   │
                                                   ▼
                                           Elastic Beanstalk
                                             (Docker, ALB)
                                                   │
                              ┌────────────────────┼────────────┐
                              ▼                    ▼            ▼
                      ┌───────────────┐      ┌──────────┐  ┌─────────┐
                      │ RDS Postgres  │      │    S3    │  │  LLM /  │
                      │  + pgvector   │      │ uploads  │  │  OAuth  │
                      └───────────────┘      └──────────┘  └─────────┘
```

The container runs `alembic upgrade head` before starting the server, so a
deploy applies schema changes itself. Migrations take a PostgreSQL advisory
lock, so rolling out several instances at once serializes rather than racing.

See [Deployment Documentation](docs/deployment.md) for the deployment guide.
