# AGENTS.md — Job Market Intelligence

## 1. Product Overview

**Job Market Intelligence** is a chat-first web application built with **LangGraph** (backend) and **OpenUI** (frontend). It turns real job-posting data into clear, evidence-backed market intelligence for employers, recruiters, and hiring analysts—answering how competitive a role is, what competitive compensation looks like, which skills to lead with, and ad-hoc questions about the indexed job market.

Rather than dumping walls of plain text, the frontend iterates on a traditional chat UI by using **OpenUI** to generate context-appropriate visual components on the fly and appending **next-prompt suggestions** at the end of responses.

---

## 2. Tech Stack & Architecture

This repository (`chof64/job-market-intelligence`) is a **loose monorepo** with two apps:

- **Backend (`backend/`):** Python, **FastAPI** (lightweight ASGI API layer with native Pydantic and SSE support), **LangGraph**, **LangChain**, **Pydantic**, and **PostgreSQL**.
- **Frontend (`frontend/`):** Static client-side **React + OpenUI** app (`@openuidev/react-lang`, `@openuidev/react-ui`).
- **LLM Provider:** Single shared **OpenAI API-compatible** provider module configured via environment variables (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`) so the model is easily swappable across all workflows.
- **Database:** **PostgreSQL** for normalized job postings, pre-seeded market stats, LangGraph checkpoints, and chat session history.

### Modular Directory Layout

Prioritize simplicity and straightforwardness. Keep shared infrastructure (`api/`, `providers/`, `tools/`, `data/`, `schemas/`) independent of workflows, and group workflow-specific state, nodes, and edges together under `workflows/`:

```text
job-market-intelligence/
├── backend/
│   ├── api/                        # FastAPI app, routes (chat/stream, resume, sessions, stats)
│   ├── db/                         # Postgres connector (pool, checkpointer, lifespan)
│   ├── providers/                  # Shared OpenAI-compatible LLM client & env config
│   ├── workflows/                  # LangGraph workflows grouped by domain
│   │   ├── router.py               # Entry intent router (extensible for future workflows)
│   │   └── general/                # state.py, nodes.py, edges.py, graph.py, parser.py
│   ├── tools/                      # Shared LangChain @tool functions (DB query, stats, live fetch)
│   ├── data/                       # Source parsers/translators, seed scripts (Postgres connector lives in db/)
│   ├── schemas/                    # Pydantic models (chat/threads, jobs, analysis, rollups)
│   └── .env.example
├── frontend/
│   ├── src/
│   │   ├── api/                    # HTTP / SSE client for chat, resume, and session history
│   │   ├── components/             # Chat thread, sidebar, OpenUI renderers, next-prompt chips
│   │   ├── store/                  # Client state & localStorage thread ID persistence
│   │   └── App.tsx
│   └── package.json
├── AGENTS.md
└── README.md
```

---

## 3. Data Pipeline & Hot Database

To keep stats and queries fast from the first message, job postings are fetched and normalized **beforehand** to seed PostgreSQL:

`external job endpoints -> per-source parser/translator -> PostgreSQL (normalized postings) -> query/stats @tool -> LangGraph agent`

- **Initial Public Sources:** Adzuna, Remotive, and Arbeitnow (`arbeitnow.com/api/job-board-api` and `arbeitnow.co.uk/api/job-board-api`).
- **Unified Schema:** Each source has a small translator/parser normalizing fields (title, company, location, posted date, nullable salary min/max/currency/period, skills, source, canonical URL/ID) into a single PostgreSQL table with deduplication.
- **Live Fallback & Freshness:** The agent can query PostgreSQL via a `@tool` and optionally trigger live fetches or refreshes when results are sparse or stale. Respect API terms and include source attribution (e.g., linking back to Arbeitnow) where required. Never scrape sites whose terms forbid scraping.

---

## 4. Workflows (LangGraph)

An **entry router** (`workflows/router.py`) inspects incoming user messages and dispatches to the appropriate workflow. It currently routes everything to the general workflow; new dedicated workflows plug in as peer folders under `backend/workflows/` plus a router branch.

### General Workflow (`workflows/general/`)
ReAct-style `StateGraph` with an explicit `TypedDict` state schema and checkpointer:
1. **Agent (`agent` node):** Streams the model with bound `@tool`s (`.bind_tools(...)`), capped at `max_tool_steps` (default 5) tool rounds per turn; past the cap it answers from gathered context only.
2. **Tools (`tools` node):** Executes Postgres market tools (overview, snapshot, skill insights, job search), deterministic salary conversion, and TinyFish web search/fetch when configured.
3. **Finalize (`finalize` node):** Parses the reply into ordered Markdown/OpenUI blocks plus 2–3 **next-prompt suggestions**; completed turns persist to Postgres threads with 7-day retention.

---

## 5. Sessions, Chat History & Frontend UX

- **Account-Free Session Persistence:** Each chat is an independent session (`session_id` / `thread_id`) that users can revisit.
  - **Backend (PostgreSQL):** Persists full chat messages, session metadata (`last_active_at`), and LangGraph thread checkpoints.
  - **Frontend (`localStorage`):** Stores the user's list of `session_id`s locally so returning users see their own chat history without authentication.
  - **Retention / Cleanup:** Automatically purge sessions (and associated history/checkpoints) older than **7 days** since the last user interaction.
- **OpenUI & Next-Prompt Suggestions:**
  - Treat the backend's structured Pydantic payloads as the source of truth for numbers and metrics—never let UI generation invent or alter computed stats.
  - Render clarifying questions interactively (choices/inputs) and market data as clean visual components.
  - Append 2–3 contextual **next-prompt suggestions** at the end of assistant turns to guide exploration.

---

## 6. Engineering Principles

1. **Keep it simple and modular:** Favor clear, small modules over clever abstractions. Every state field, node, edge, and schema should have a single, obvious purpose.
2. **Deterministic logic stays in Python:** Do counts, deduplication, retry caps (`<= 2`), unit/currency normalization, medians/IQRs, and `>200` batch merges in Python—use the LLM for intent routing, ambiguity detection, query planning, skill extraction, and synthesis.
3. **Provider configurability:** All LLM calls go through `backend/providers/` using env-configured OpenAI-compatible settings, with retries/fallbacks for structured output reliability.
4. **Repo hygiene:** Never commit `.env` files, API keys, or database credentials. Keep `.env.example` up to date whenever a new env var is introduced.
