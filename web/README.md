# Akesis Web

The public product site (`/`) and the operator console (`/app`) for **Akesis V1**.

## Architecture & Technology Stack

- **Framework:** React 19 + TypeScript
- **Bundler / Dev Server:** Vite
- **Routing:** React Router v7 (with deep link support)
- **Styling:** Native CSS design system in `src/design/` (`--ak-*` tokens, CSS Modules, self-hosted OFL fonts in `public/fonts`). The legacy console stylesheet (`src/index.css`) loads only with the `/app` chunk until Phase 2 rebuilds the console.
- **Motion:** GSAP + ScrollTrigger, Lenis smooth scroll on the landing page only (fine pointer, wide screen, no reduced-motion preference). Motion is opt-in: `src/design/motion.ts`.
- **Icons:** Lucide React
- **Testing:** Vitest + React Testing Library (unit and component), Playwright + axe-core (end-to-end, accessibility, visual regression)

---

## Local Development & Prerequisites

### 1. Backend Prerequisite
Before launching the frontend, ensure the Akesis backend API server is running on `http://127.0.0.1:8000`:
```bash
# In the repository root
uv run uvicorn src.apps.api.main:app --host 0.0.0.0 --port 8000
```

### 2. Install Dependencies
```bash
cd web
npm install
```

### 3. Launch Development Server
```bash
npm run dev
```
The Vite development server will launch on `http://localhost:5173`.

---

## Vite Proxy & API Routing Behavior

In development mode, Vite is configured (`vite.config.ts`) with reverse-proxy rules:
- `/v1/*` $\rightarrow$ `http://127.0.0.1:8000/v1/*`
- `/health/*` $\rightarrow$ `http://127.0.0.1:8000/health/*`

Because browser API requests use relative paths (e.g. `/v1/workspaces/{id}/incidents`), the session cookie is same-origin and no local CORS configuration or port hardcoding is required.

---

## Production Deployment & Reverse Proxy Assumptions

In production:
1. Static frontend assets are built with `npm run build` and served via Nginx, Caddy, AWS CloudFront, or Cloudflare Pages.
2. The reverse proxy maps:
   - `/` $\rightarrow$ Static files (`dist/index.html` with SPA fallback, which also serves `/app/…` deep links)
   - `/v1` $\rightarrow$ Akesis FastAPI backend service
   - `/health/` (with the slash: the probes `/health/liveness` and `/health/readiness`) $\rightarrow$ Akesis FastAPI backend service. Bare `/health` must reach the SPA, which redirects it to `/app/health`. The Vite dev proxy uses the same rule.
3. **No shared API secrets in static client code:**
   - Client code must **never** bundle or store shared API secrets (GitHub App keys or client secrets, Slack signing secrets, Gemini API keys). Sign-in uses an HttpOnly session cookie that page code cannot read (ADR-0012).
   - Any secret bundled into frontend JavaScript is publicly extractable by end users.
   - When Akesis runs behind an identity-aware proxy (IAP), SSO, or Cloudflare Access, authentication is enforced at the network/proxy layer.

---

## Commands & Verification

| Command | Description |
| :--- | :--- |
| `npm run dev` | Start local Vite development server on port 5173 |
| `npm run typecheck` | Run strict TypeScript validation (`tsc -b`) |
| `npm run lint` | Run oxlint |
| `npm test` | Run Vitest unit & integration test suite |
| `npm run test:e2e` | Run Playwright end-to-end, accessibility and visual tests (see below) |
| `npm run build` | Compile optimized production bundle to `dist/` |
| `npm run preview` | Preview production build locally |

---

## End-to-end tests

Playwright runs against the production build (`vite preview`) in two projects, desktop (1440×900) and mobile (390×844, touch). It covers routing and redirects, keyboard access, the motion policy (pinning only with rich motion, nothing under reduced motion or touch), horizontal overflow, and axe (no serious or critical WCAG 2.1 AA violations). Specs are `e2e/landing.spec.ts` and `e2e/console.spec.ts`; some tests are desktop-only or mobile-only and show as skipped in the other project.

No backend is needed: the tests answer API requests in the browser (`e2e/fixtures.ts`). The config (`playwright.config.ts`) builds the app and serves it on `http://127.0.0.1:4173`. Outside CI, a server already answering on that address is reused **without rebuilding**, so stop any old preview first.

### Running the tests

All commands run from `web/`, after `npm ci`.

In the pinned image CI uses (needed for the visual tests to match):

```bash
docker run --rm --ipc=host -e HOME=/tmp -u "$(id -u):$(id -g)" -v "$PWD":/work -w /work \
  mcr.microsoft.com/playwright:v1.65.1-noble npx playwright test --workers=2
```

Directly on your machine (quicker to debug; screenshot comparisons may fail because fonts render differently):

```bash
npx playwright install chromium   # once
npm run test:e2e
npm run test:e2e -- --project=desktop e2e/console.spec.ts   # one project, one file
```

The image tag must match the `@playwright/test` version in `package.json`.

### In CI

The `Frontend (types, lint, unit, e2e, a11y, visual)` job in `.github/workflows/ci.yml` runs type check, lint, unit tests, production build and then Playwright. With `CI` set, a failed test is retried once, `test.only` is rejected, and the HTML report is uploaded as the `playwright-report` artifact when the job fails.

The 3D backdrop is not covered: its files in `public/scene/` are not in Git, the visual tests run with reduced motion, and the pinning test turns WebGL 2 off. The page works without the backdrop.

### Updating visual baselines

Visual baselines live in `e2e/landing.spec.ts-snapshots/` and are generated inside the same image CI uses, so font rendering matches. To update them after an intended visual change:

```bash
docker run --rm --ipc=host -e HOME=/tmp -u "$(id -u):$(id -g)" -v "$PWD":/work -w /work \
  mcr.microsoft.com/playwright:v1.65.1-noble npx playwright test --update-snapshots
```

Review the changed PNGs before committing them.

---

## Routes

- `/` is the public landing page. Every product claim on it lives in `src/site/content.ts`.
- `/app/…` is the operator console. The old paths (`/incidents…`, `/pipelines`, `/deliveries`, `/health`) redirect to `/app/…`.

## Views & Operational Workspaces (under `/app`)

1. **Overview / Command Center (`/app`):** Real-time API liveness & readiness status, recent incidents, recent pipelines, and operational counts accurately derived from loaded records.
2. **Incidents List (`/app/incidents`):** Dense table of CI incidents with search and category filters. Excludes patch diff content to minimize network transfer.
3. **Incident Detail Workspace (`/app/incidents/:incidentId`):** On-demand incident inspection featuring root-cause diagnosis, syntax-highlighted unified diff viewer, sandbox stdout/stderr execution terminal logs, and GitHub Pull Request link.
4. **Pipeline Explorer (`/app/pipelines`):** Full audit view of orchestrator pipeline executions, linking diagnosis, fix proposal, and approval records without exposing internal raw JSON blobs.
5. **System Health (`/app/health`):** Live API probe inspector (`/health/liveness`, `/health/readiness`) with full transparency on backend isolation boundaries.
