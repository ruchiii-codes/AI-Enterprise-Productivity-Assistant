# WorkMind Deployment

This document covers the main steps required to deploy WorkMind to AWS.

---

## Deployment Architecture

```text
React Frontend                       FastAPI Backend
      │                                    │
      ▼                                    ▼
 AWS Amplify  ────────── HTTPS ───────▶ CloudFront
                                           │
                                           ▼
                                   Elastic Beanstalk
                                     (Docker, ALB)
                                           │
      ┌──────────────┬─────────────────────┼──────────┐
      ▼              ▼                     ▼          ▼
┌─────────────┐  ┌────────┐       ┌────────────┐  ┌───────┐
│RDS Postgres │  │   S3   │       │   Gmail    │  │  LLM  │
│ + pgvector  │  │uploads │       │  Calendar  │  │(Open- │
└─────────────┘  └────────┘       │   GitHub   │  │router)│
                                  └────────────┘  └───────┘
```

CloudFront sits in front of the backend so the frontend reaches it over HTTPS
on a stable hostname. Its origin response timeout must be at least as long as
the slowest request the application can make — a document-grounded turn makes
five sequential LLM calls.

---

## 1. Production Preparation

Before deploying:

- Make sure the project runs correctly locally.
- Confirm all backend dependencies are in `requirements.txt`.
- Confirm the frontend builds successfully.
- Keep secrets out of the source code.
- Make sure `.env` is not committed to Git.
- Keep `.env.example` updated.

Build the frontend:

```bash
cd frontend
npm install
npm run build
```

---

## 2. Backend Deployment

The FastAPI backend will be deployed using AWS Elastic Beanstalk.

The backend deployment must include:

```text
server/            # application code
alembic/           # migrations
alembic.ini
requirements.txt
Dockerfile
docker-entrypoint.sh
```

Configure the required production environment variables through AWS instead of storing them in the repository.

The deployed backend must be accessible through an HTTPS URL.

### Container

The image runs migrations before starting the server, so a deploy applies
schema changes automatically:

```bash
docker build -t workmind-backend .
docker run -p 8000:8000 --env-file .env -v workmind-data:/app/data workmind-backend
```

Notes:

- `/app/data` is a volume. Uploads, the ChromaDB vector store and the SQLite
  database live there; without the volume they are lost on every restart. In
  production none of the three is relied on: the database is RDS, vectors are
  read from pgvector and uploads go to S3, precisely because the volume does
  not survive a deployment.
- `client_max_body_size` is raised to 20 MB in
  `.platform/nginx/conf.d/upload_size.conf`. nginx rejects a larger body
  itself, before the application sees it, and **that 413 carries no CORS
  headers** — so the browser refuses to let the frontend read it and `fetch`
  fails with a bare network error. The frontend therefore checks the size
  before uploading; `MAX_UPLOAD_BYTES` in `frontend/src/config/env.js` must be
  kept in step with this value.
- The container runs as a non-root user and exposes `/health` for the
  load balancer. `/health` runs `SELECT 1`, so it returns **503
  `{"status": "degraded", "database": "unreachable"}`** when the database is
  gone, and the balancer stops routing there. `DB_CONNECT_TIMEOUT` (5s) bounds
  how long that probe can block; set the target group's health-check timeout
  above it.
- Migrations take a PostgreSQL advisory lock, so rolling out several instances
  at once is safe: they serialize instead of racing to apply the same DDL.
- The image sets `DATABASE_URL=sqlite:////app/data/assistant.db` so the
  database lands on the volume. The application's own default resolves to
  `/app/assistant.db`, which is *outside* it — a restart would silently
  recreate an empty schema.
- `WEB_CONCURRENCY` defaults to **1**. Multiple workers against one SQLite
  file produce "database is locked" errors. Raise it only after pointing
  `DATABASE_URL` at Postgres/RDS **and** setting `REDIS_URL`: rate limits are
  held per worker process, so N workers multiply every configured limit by N.

### Persistence

SQLite on a container filesystem is not suitable for production, and
`ENVIRONMENT=production` refuses to start on it. Production runs RDS
PostgreSQL:

```text
DATABASE_URL=postgresql+psycopg://user:password@host:5432/workmind
```

No code changes are required — the URL is the only thing that differs. The
container runs `alembic upgrade head` on start, so the schema is applied by
the deploy itself.

Two things follow the database rather than living beside it:

**Uploaded PDFs go to S3.** Set `S3_BUCKET` (and optionally `S3_PREFIX`,
default `uploads`). A file written to the container's volume outlives neither
a redeploy nor an instance replacement, while its row in Postgres does —
leaving a document the user can see listed and cannot open. Unset means
local-only storage, which is the right default for development and tests.

**Vectors go to pgvector, in the same RDS instance.** Set
`VECTOR_STORE=pgvector`. The `document_chunks` table and its vector column are
created by migration `c3a1f0b94e27`, which skips itself on SQLite.

### Switching the vector store

Writes always go to **both** stores; `VECTOR_STORE` selects only which one
answers retrieval. The store that is not being read is kept current, so this
switch needs no backfill and no second deployment, and it can be reversed the
same way.

The code default is `chroma`, deliberately: switching reads is the last step,
taken once the Postgres copy has been seen to work.

| `VECTOR_STORE` | Reads from | A failed Postgres write is |
|---|---|---|
| `chroma` (default) | ChromaDB, on the container volume | Logged and swallowed — the upload did work and the user can search it |
| `pgvector` | Postgres | Raised; the upload fails, because the document would otherwise be silently unsearchable |

The value is compared case-insensitively and trimmed, since it arrives as an
Elastic Beanstalk environment property typed by hand.

### Migrations

Never edit the schema by hand. To change it:

```bash
alembic revision --autogenerate -m "describe the change"
alembic upgrade head
```

An existing database that predates Alembic is brought under management with
`alembic stamp head`, which records the current revision without re-running
DDL.

---

## 3. Frontend Deployment

The React frontend will be deployed using AWS Amplify.

After the backend is deployed, update the frontend API configuration.

**Local:**

```text
http://localhost:8000
```

**Production:**

```text
https://<your-backend-domain>
```

Then deploy the frontend through AWS Amplify.

---

## 4. Environment Variables

WorkMind uses environment variables for application secrets and external services.

| Category | Variables |
|---|---|
| LLM | `OPENROUTER_API_KEY` |
| Authentication | `JWT_SECRET_KEY`, `JWT_ALGORITHM`, `ACCESS_TOKEN_EXPIRE_MINUTES` |
| Email | `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USERNAME`, `EMAIL_PASSWORD`, `EMAIL_TIMEOUT` |
| Google | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`, `GOOGLE_CALENDAR_REDIRECT_URI` |
| GitHub | `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `GITHUB_REDIRECT_URI` |
| Database | `DATABASE_URL`, `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_CONNECT_TIMEOUT` |
| Object storage | `S3_BUCKET`, `S3_PREFIX` |
| Vector store | `VECTOR_STORE` |
| Scaling | `REDIS_URL`, `TRUSTED_PROXY_COUNT`, `WEB_CONCURRENCY` |
| Observability | `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL`, `LANGFUSE_TRACING_ENABLED`, `LOG_LEVEL` |
| Frontend | `FRONTEND_URL`, and `VITE_API_BASE_URL` on the Amplify side |

Every variable is declared in `server/config.py`, which is the only place the
application reads the environment — a missing or malformed value fails at
startup rather than surfacing as `None` inside a request.

`.env.example` carries the variables you normally set, grouped as Required,
Email, Integrations and Deployment. The rest — pool sizing, token lifetime,
SMTP timeout — have defaults in `config.py` and are listed above only because
they can be overridden. In production these are set as Elastic Beanstalk
environment properties, never committed.

Never commit the real `.env` file or other files containing secrets.

### Production settings

Set `ENVIRONMENT=production`. The application then refuses to start unless the
following are correct, rather than serving traffic in a broken state:

| Variable | Requirement in production | Why it is checked |
|---|---|---|
| `JWT_SECRET_KEY` | 32+ chars, not a placeholder | A guessable secret lets anyone mint valid tokens |
| `FRONTEND_URL` | Public URL, not localhost | Sets the CORS origin *and* the links inside verification and reset emails |
| `DATABASE_URL` | PostgreSQL, not SQLite | SQLite in a container does not survive a restart or scale past one worker |
| `EMAIL_HOST` / `EMAIL_USERNAME` / `EMAIL_PASSWORD` | All set | Password reset and email verification cannot deliver without them |
| `GITHUB_REDIRECT_URI` | https, deployed backend | Defaults to localhost. Checked only when `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET` are set |
| `GOOGLE_REDIRECT_URI`, `GOOGLE_CALENDAR_REDIRECT_URI` | https, deployed backend | Same, gated on the Google client credentials |

Each redirect URI must also be registered, character for character, with the
provider — the GitHub OAuth app and the Google Cloud console. A URI that is
correct here but unregistered there fails at the callback, *after* the user
has already granted consent.

Generate the secret with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

`ENVIRONMENT=production` also stops serving `/docs`, `/redoc` and
`/openapi.json`, and drops `http://localhost:5173` from the allowed CORS
origins.

### Running more than one instance

Two settings matter once traffic is served by more than one worker or instance:

| Variable | Set to | Consequence of leaving it unset |
|---|---|---|
| `REDIS_URL` | ElastiCache endpoint | Rate limits are per worker process, so they are silently multiplied by workers × instances |
| `TRUSTED_PROXY_COUNT` | `1` behind a single ALB | Rate limiting keys on the load balancer's address, so **all users share one bucket** and one noisy client locks out everybody |

`TRUSTED_PROXY_COUNT` defaults to `0`, which ignores `X-Forwarded-For`
entirely. That is deliberate: trusting the header with no proxy in front would
let any client choose its own rate-limit key and bypass every limit.

If Redis becomes unreachable, rate limiting falls back to per-process
in-memory storage and logs a warning. Endpoints stay up and stay limited,
just less strictly — a cache outage does not take down login.

---

## 5. CORS Configuration

The backend must allow requests from the deployed frontend.

**Local:**

```text
http://localhost:5173
```

**Production:**

```text
https://<your-amplify-domain>
```

Update the backend CORS configuration before testing the live application.

---

## 6. OAuth Configuration

Gmail, Google Calendar, and GitHub integrations use OAuth.

Update the OAuth configuration with the production URLs:

- Google OAuth redirect URI
- Gmail OAuth redirect URI
- Google Calendar OAuth redirect URI
- GitHub OAuth callback URL

Remove or replace development `localhost` URLs where required.

---

## 7. Email Verification

The verification email must use the deployed frontend URL.

**Local:**

```text
http://localhost:5173/verify-email
```

**Production:**

```text
https://<your-frontend-domain>/verify-email
```

Make sure the backend generates the correct production verification link.

---

## 8. Production Checklist

Before making WorkMind public:

- [ ] Production JWT secret configured
- [ ] API keys stored securely
- [ ] OAuth secrets configured
- [ ] `.env` excluded from Git
- [ ] HTTPS enabled
- [ ] CORS configured
- [ ] OAuth redirect URLs updated
- [ ] Email verification URL updated
- [ ] Rate limiting enabled
- [ ] Protected APIs verified

---

## 9. Post-Deployment Testing

Test the live application for:

### Authentication

- Registration
- Email verification
- Login
- Logout

### Documents and RAG

- PDF upload
- Document questions
- Referential follow-ups ("what evidence supports that?")
- Conversation memory, ordering and deletion

Also upload a PDF that is **empty, corrupt and text-free** (a pure scan), and
one **over 20 MB**. All four must report a problem with the file rather than a
server error.

### Integrations

- Gmail
- Google Calendar
- GitHub

Test each one **disconnected** as well as connected. A disconnected
integration must say so and point at Settings, not report a temporary failure.

### Multi-Tool Workflows

- GitHub → Gmail
- Calendar → Gmail
- Gmail → Calendar

Verify that the tool actually ran, rather than that the answer claims it did.

### Mobile

At 375px width, on a real device:

- The sidebar opens from the menu button and by a left-edge swipe, and closes
  by the backdrop, Escape, a leftward swipe, or picking a conversation
- Wide Markdown tables scroll horizontally
- Prose and bullet points beside them wrap rather than being cut off
- Reopening a conversation lands on the latest message, not the first

Also verify that no production feature is still using a local `localhost` URL.

---

## Deployment Flow

```text
Production Preparation
        ↓
Backend → AWS Elastic Beanstalk
        ↓
Backend HTTPS URL
        ↓
Update Frontend API URL
        ↓
Frontend → AWS Amplify
        ↓
Configure CORS + OAuth
        ↓
Update Email Verification URL
        ↓
Live Testing
```
