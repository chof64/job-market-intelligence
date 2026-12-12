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

1. Copy `.env.example` to `.env` in the relevant app directory and configure your PostgreSQL connection, OpenAI-compatible LLM endpoint/model, and job API credentials (never commit `.env` or secrets).
2. Run the seed script in `backend/` to populate PostgreSQL with normalized job postings.
3. Start the backend API server and the frontend dev server following the instructions in `backend/` and `frontend/`.

## Notes & Limitations

- Public job-board APIs (such as Adzuna, Remotive, and Arbeitnow) vary in salary disclosure, currency/period formatting, and regional coverage; briefs include confidence tags, posting counts, and explicit assumptions.
- Attribution links (e.g., linking back to Arbeitnow when its listings are used) should be preserved where required by source terms.
- Never commit API keys, credentials, or `.env` files to this repository.
