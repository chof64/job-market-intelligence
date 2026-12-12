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

   The API listens on `http://127.0.0.1:8000` (`GET /` and `GET /api/health`).

2. **Frontend (`frontend/`):**

   ```bash
   cd frontend
   cp .env.example .env
   bun install
   bun run dev
   ```

   The Vite dev server listens on `http://localhost:5173` and proxies `/api/*` requests to `http://127.0.0.1:8000`.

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

For standalone frontend builds targeting a separate API origin, pass `--build-arg VITE_API_BASE_URL=https://api.example.com` when building the frontend image (and configure `CORS_ORIGINS` on the backend).

## Notes & Limitations

- Public job-board APIs (such as Adzuna, Remotive, and Arbeitnow) vary in salary disclosure, currency/period formatting, and regional coverage; briefs include confidence tags, posting counts, and explicit assumptions.
- Attribution links (e.g., linking back to Arbeitnow when its listings are used) should be preserved where required by source terms.
- Never commit API keys, credentials, or `.env` files to this repository.
