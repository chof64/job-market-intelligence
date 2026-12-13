# Job Market Intelligence

An AI-powered job market intelligence web application built with **LangGraph** and **OpenUI**. It evolves the traditional chat interface by generating context-aware, easily digestible visual interfaces on the fly—helping hiring teams, recruiters, and analysts explore market demand, compensation benchmarks, skill trends, and hiring difficulty from real job postings.

## Key Features

- **Adaptive Chat UI (OpenUI):** Starts as a familiar chat interface and dynamically renders structured, visually scannable components based on context, ending each turn with **next-prompt suggestions**.
- **Multi-Workflow Agent Engine (LangGraph):**
  - **Market Intelligence Workflow:** Structured hiring-analysis flow with human-in-the-loop (HITL) clarification, bounded search broadening, batched analysis (`>200` postings), and validated `JSON` + `Markdown` briefs.
  - **Open-Ended Workflow (Fallback):** Tool-enabled conversational flow for general questions, database stats, and follow-ups when a prompt falls outside a dedicated workflow.
- **Pre-Seeded Hot Database (PostgreSQL):** Ingests and normalizes postings from public job-board endpoints beforehand so market stats, queries, and benchmarks are fast out of the box.
- **Account-Free Chat History:** Full conversation history is persisted in PostgreSQL while session references are stored in browser `localStorage`, with automatic cleanup of sessions inactive for **7 days**.

## Repository Structure

Loose monorepo separating the static frontend client from the Python backend:

- `backend/` — Python (`FastAPI`, `LangGraph`, `LangChain`, `Pydantic`, `PostgreSQL`) agent engine, OpenAI-compatible LLM provider layer, modular workflows, tools, and job-source ingestion/seeding.
- `frontend/` — Static client-side `React + OpenUI` web application for chat, HITL prompts, dynamic UI rendering, and local session management.
- `AGENTS.md` — Concise architecture, workflow specs, and engineering guidelines for contributors and coding agents.

## Getting Started

### Prerequisites

Install the project-pinned toolchain (`bun`, `python`, `uv`) with [mise](https://mise.jdx.dev/):

```bash
mise install
```

### Local Development

1. **Backend (`backend/`):**

   ```bash
   cd backend
   cp .env.example .env
   uv sync
   uv run uvicorn api.main:app --reload
   ```

   The API listens on `http://127.0.0.1:8000` (`GET /` and `GET /health`), with no subdomain or subpath routing config required (Coolify can route a subdomain like `https://api.example.com` or strip a `/api` subpath prefix directly to `/`). `CORS_ORIGINS` is unset by default (no cross-origin requests are allowed), so set it explicitly when serving cross-origin—including local development (for example, `CORS_ORIGINS=http://localhost:5173` in `backend/.env` when connecting the Vite dev server).

2. **Frontend (`frontend/`):**

   ```bash
   cd frontend
   cp .env.example .env
   bun install
   bun run dev
   ```

   `VITE_API_BASE_URL` is unset by default (the landing page runs standalone and displays "Not configured"). Set `VITE_API_BASE_URL` in `frontend/.env` to connect to the backend—for example `http://127.0.0.1:8000` locally, `https://api.example.com`, or `https://example.com/api`.

### Docker

Each app builds and runs independently:

```bash
# Backend container
docker build -t jmi-backend ./backend
docker run --rm -p 8000:8000 jmi-backend

# Frontend container
docker build -t jmi-frontend ./frontend
docker run --rm -p 8080:80 jmi-frontend
```

By default, the frontend image builds with `VITE_API_BASE_URL` unset. Pass `--build-arg VITE_API_BASE_URL=https://api.example.com` or `--build-arg VITE_API_BASE_URL=https://example.com/api` when baking an API base URL into the image (and set `CORS_ORIGINS` on the backend when serving cross-origin).

The backend container accepts optional `PORT` (default `8000`) and `BASE_PATH` (default `""`, e.g., `-e BASE_PATH=/api` so Swagger UI at `/docs` resolves `/api/openapi.json` when mounted under a subpath in Coolify).

## Notes & Limitations

- Public job-board APIs (such as Adzuna, Remotive, and Arbeitnow) vary in salary disclosure, currency/period formatting, and regional coverage; briefs include confidence tags, posting counts, and explicit assumptions.
- Attribution links (e.g., linking back to Arbeitnow when its listings are used) should be preserved where required by source terms.
- Never commit API keys, credentials, or `.env` files to this repository.
