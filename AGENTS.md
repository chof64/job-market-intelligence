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
│   │   ├── market_intelligence/    # state.py, nodes.py, edges.py, graph.py
│   │   └── open_ended/             # state.py, nodes.py, edges.py, graph.py
│   ├── tools/                      # Shared LangChain @tool functions (DB query, stats, live fetch)
│   ├── data/                       # Source parsers/translators, seed scripts (Postgres connector lives in db/)
│   ├── schemas/                    # Pydantic models (MarketBrief, session/chat, UI payloads)
│   └── .env.example
├── frontend/
│   ├── src/
│   │   ├── api/                    # HTTP / SSE client for chat, resume, and session history
│   │   ├── components/             # Chat thread, HITL prompts, OpenUI renderers, next-prompt chips
│   │   ├── store/                  # Client state & localStorage session ID persistence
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

An **entry router** inspects incoming user messages and dispatches to the appropriate workflow. New custom workflows can be added as peer folders under `backend/workflows/`.

### A. Market Intelligence Workflow (`workflows/market_intelligence/`)
Structured `StateGraph` with an explicit `TypedDict` state schema and checkpointer:
1. **Intake & Clarity Gate (Conditional Edge 1):** Parse role, location, and optional constraints (seniority, work mode, currency). If ambiguous (e.g., `"Engineer, Texas"`), pause via `interrupt(...)` with **1–3 targeted questions** and resume on the same `thread_id` via `Command(resume=...)`. If clear, skip the pause.
2. **Search Plan, Tool Retrieval & Retry Gate (Conditional Edge 2):** Use a model-bound LangChain `@tool` (`.bind_tools(...)`) to query/fetch postings and deduplicate them. If postings are too sparse, broaden criteria and retry **at most 2 times**; otherwise proceed and note thin data in the brief.
3. **Batched Analysis (`>200` Postings):** Split postings into batches when exceeding 200 and merge results across three dimensions:
   - **Demand & volume:** Count, recency, and top hiring employers.
   - **Compensation:** Normalized median, middle 50% (IQR), and pay-disclosure share in a single currency and pay period.
   - **Skills:** Counted once per posting with spelling/alias variants merged (e.g., `"Postgres"` / `"PostgreSQL"`).
4. **Structured Output:** Generate a validated Pydantic `MarketBrief` (`.with_structured_output(...)`) serialized to **JSON** and **Markdown** containing:
   - **Summary** (2–3 sentences)
   - **Insights** (each with `High` / `Medium` / `Low` confidence tag and posting count)
   - **Recommendations** (suggested job title, target salary band, top JD skills)
   - **Hiring outlook** (`Favourable`, `Competitive`, or `Hard to fill` + one-line reason)
   - **Run notes** (Q&A, postings analyzed, assumptions/edge cases)
5. **Edge-Case Resilience:** Gracefully handle `>200` postings, sparse results, vague inputs/answers, missing or mixed-period/currency salaries, and API rate limits, timeouts, or errors.

### B. Open-Ended Workflow (`workflows/open_ended/`)
Fallback LangGraph workflow for messages that do not map to the Market Intelligence workflow (e.g., quick questions, total jobs indexed, database stats, or follow-ups on an existing brief). Equipped with shared `@tool`s (DB stats, posting search, etc.) and returns concise, OpenUI-renderable answers plus **next-prompt suggestions**.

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
