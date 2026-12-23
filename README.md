# Job Market Intelligence

An AI-powered hiring and labor-market intelligence web application built with **LangGraph**, **FastAPI**, and **OpenUI**. This project started as a hands-on build challenge to create a job-market scout using **LangGraph**—exploring stateful multi-step orchestration, tool-driven market analysis, and context-aware generative UI.

Turn natural-language hiring queries into structured market briefs—or explore job-market data interactively through a conversational chat interface.

---

## Features

* **General Conversational Workflow (LangGraph):** A tool-enabled ReAct agent for job-market Q&A, database stats, salary conversions, and follow-ups, with bounded tool steps, SSE-streamed tokens, and OpenUI-renderable answers. An entry router dispatches messages so dedicated workflows can plug in later as peers.
* **Generative Chat UI (React + OpenUI):** Renders visual components tailored to context alongside conversational responses and follow-up prompt suggestions.
* **Unlisted Chat Threads:** Every conversation gets a shareable `/chat/<uuid>` link with server-persisted history; anyone with the link can revisit and continue it, and idle threads expire after 7 days.
* **Pre-Seeded Job Data & Checkpointing:** Normalizes listings from public job-board endpoints into a database for fast querying and stats, paired with LangGraph checkpointing for multi-turn state persistence.
* **Provider-Agnostic LLM Configuration:** Connects to OpenAI-compatible chat endpoints configured via environment variables.

---

## Repository Layout

```text
job-market-intelligence/
├── backend/                  # Python · FastAPI · LangGraph · LangChain
│   ├── api/                  # API routes and application entrypoints
│   ├── providers/            # LLM provider configuration
│   ├── workflows/            # Intent routing and workflow graphs
│   ├── tools/                # LangChain @tool definitions
│   ├── data/ & db/           # Data ingestion, normalization, and persistence
│   ├── schemas/              # Pydantic models and response schemas
│   └── tests/                # Backend test suite
├── frontend/                 # React · Vite · TypeScript · OpenUI
│   └── src/
├── AGENTS.md                 # Agent development notes and conventions
├── LICENSE                   # MIT License
└── README.md
```

---

## Getting Started

### Prerequisites

* **Python** (managed via `uv` / `pyproject.toml`)
* **Node.js / Bun** for the frontend (`frontend/package.json`)
* An LLM API key and any required job-board API credentials

### 1. Clone & Configure Environment

```bash
git clone https://github.com/chof64/job-market-intelligence.git
cd job-market-intelligence
cp backend/.env.example backend/.env
cp frontend/.env.example frontend/.env
```

Fill in the required provider, database, and API variables in `backend/.env` and `frontend/.env` before starting the services.

### 2. Run the Backend

```bash
cd backend
uv sync
uv run uvicorn api.main:app --reload
```

### 3. Run the Frontend

```bash
cd frontend
bun install
bun run dev
```

---

## Data Sources & Known Limitations

* **Public Job-Board Coverage:** Job listings are sourced from public job-board APIs rather than restricted scraping; coverage varies by role, location, and remote availability.
* **Salary & Skill Normalization:** Compensation disclosures and pay periods vary across postings, and extracted skill names can contain synonyms or spelling variants—treat salary ranges and market signals as directional and verify sample sizes.
* **Early-Stage Build:** Active features, schemas, and persistence settings are evolving as workflows and data pipelines are expanded.

---

## License

This project is licensed under the [MIT License](LICENSE).
