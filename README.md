# Talent Market Scout

An agentic hiring market-intelligence system built for employers, recruiters, and Customer Success Managers (CSMs) to evaluate hiring competition, compensation benchmarks, skill demand, and hiring difficulty from real job postings.

## Repository Structure

This repository uses a loose monorepo layout separating the static client UI from the Python agent backend:

- `backend/` — Python agent engine (`FastAPI`, `LangGraph`, `LangChain`, `Pydantic`), job-source ingestion/normalization, deterministic + LLM batch analysis (`>200` postings), and `samples/` runs.
- `frontend/` — Static client-side `React + OpenUI` application for conversational intake, human-in-the-loop (HITL) clarification prompts, and structured brief viewing.
- `AGENTS.md` — Detailed project brief, architecture, requirements, and context for coding agents and contributors.

## Setup & Running (Planned / In Progress)

1. Copy `.env.example` to `.env` in the target app directory and configure your LLM and jobs API credentials (never commit `.env` or secrets).
2. Follow the setup instructions inside `backend/` and `frontend/` as each module is scaffolded.

## Notes & Limitations

- Initial repository setup: architecture and agent specifications are documented first; full backend and frontend implementations are being built incrementally.
- Public job board APIs vary in salary disclosure, currency/period formatting, and regional/remote coverage; briefs include confidence tags, posting counts, and assumptions.
- Do not commit API keys, secrets, or assessment reference PDFs to this repository.
