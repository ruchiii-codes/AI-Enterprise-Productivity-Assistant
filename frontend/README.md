# WorkMind Frontend

The React single-page application for WorkMind. It talks to the FastAPI
backend over REST and holds no business logic of its own.

For the project overview, architecture and deployment, see the
[root README](../README.md) and [docs/](../docs).

---

## Requirements

- Node.js 22+
- The backend running on `http://localhost:8000` (see the root README)

## Setup

```bash
npm install
cp .env.example .env
npm run dev
```

The dev server runs on `http://localhost:5173`.

## Configuration

One variable, read once at boot by `src/config/env.js`:

| Variable | Default | Purpose |
|---|---|---|
| `VITE_API_BASE_URL` | `http://localhost:8000` | Base URL of the FastAPI backend |

Vite only exposes variables prefixed with `VITE_`. `.env` is gitignored;
`.env.example` is the tracked template. Nothing secret belongs here — anything
Vite builds ships to the browser. API keys and OAuth credentials go in the
backend `.env` at the repository root.

`src/config/env.js` also holds `MAX_UPLOAD_BYTES` (20 MB), which **must stay
in step with `client_max_body_size` in
`.platform/nginx/conf.d/upload_size.conf`**. nginx rejects a larger body
before the application sees it, and that response carries no CORS headers, so
the browser cannot read it — the size is checked here to give the user a real
message instead of a bare network error.

## Scripts

| Script | Purpose |
|---|---|
| `npm run dev` | Dev server with hot module replacement |
| `npm run build` | Production build into `dist/` |
| `npm run preview` | Serve the production build locally |
| `npm run lint` | ESLint over the whole project |
| `npm run test` | Vitest in watch mode |
| `npm run test:run` | Vitest once — what CI runs |
| `npm run test:coverage` | Vitest with a v8 coverage report |

## Structure

```text
src/
├── api/            # One HTTP client + one module per resource
├── app/            # Route-level plumbing (ProtectedRoute)
├── components/
│   ├── chat/       # Message list, composer, conversation list and search
│   ├── layout/     # AppLayout, Sidebar, ProfileMenu, nav items
│   └── ui/         # Shared presentational pieces (Brand, Field, ...)
├── config/         # Environment and storage-key constants
├── context/        # AuthContext provider and its context object
├── hooks/          # useAuth, useMobileSidebar
├── pages/          # One component per route
├── styles/         # theme.css plus per-area stylesheets
└── test/           # Vitest setup
```

### Conventions

- **All HTTP goes through `api/client.js`.** It attaches the bearer token,
  unwraps the backend's `detail` error field, and on a 401 clears the token
  and redirects to `/login`. Pages never call `fetch` directly.
- **Auth state lives in `AuthContext`.** The context object is declared in
  `context/auth-context.js`, separate from the provider component, so the
  provider file only exports a component and React Fast Refresh keeps working.
- **Routes are code-split.** `App.jsx` eagerly imports Login only; every other
  page is `lazy()`-loaded so signing in does not download the whole app.
- **Tests sit beside the code they cover** (`Login.jsx` / `Login.test.jsx`).

## Tests

```bash
npm run test:run
```

101 tests over the API client, upload validation, route protection, the mobile
sidebar, Markdown overflow, and the Login, Chat, ForgotPassword, ResetPassword
and NotFound pages. They run in jsdom against mocked `fetch` — no backend is
required.

Two limits of jsdom are worth knowing before adding to these:

- **There is no layout engine.** Nothing can report that an element is wider
  than its container, so the mobile tests assert structure and the CSS
  contract — that a table has a scroll container, that the flex item can
  shrink — rather than rendered geometry. Viewport-dependent behaviour is
  driven by stubbing `window.matchMedia`, which jsdom does not implement.
- **Vitest stubs CSS imports to an empty string**, `?raw` included. A test
  that needs the stylesheet's text must read it from disk, or it will assert
  against nothing and pass.
