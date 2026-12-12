# AGENTS.md — Talent Market Scout

## 1. Project Brief & Domain Context

**Talent Market Scout** is a human-in-the-loop AI agent built with **LangGraph** and **LangChain** that turns a hiring request into an evidence-backed talent market brief for **employers, staffing firms, recruiters, or Customer Success Managers (CSMs)** planning a hiring campaign.

Rather than acting as a job-board search assistant for candidates or an applicant-matching tool, the agent analyzes existing market job postings to answer three core hiring questions:
1. **Can we hire?** — Open posting volume, recency, competing employers, and a single **Hiring outlook** (`Favourable`, `Competitive`, or `Hard to fill` with a one-line reason).
2. **How much will it cost to compete?** — Pay disclosure share and normalized salary benchmarks (median and middle 50% / IQR) in a single consistent currency and pay period.
3. **How should we position the role?** — Actionable recommendations including a suggested job title, target salary band, and top skills to lead the job description with, backed by per-insight confidence tags (`High`, `Medium`, `Low`) and posting counts.

---

## 2. Repository & Two-App Architecture

This repository (`chof64/job-market-intelligence`) is organized as a **loose monorepo** with a **static client-side frontend** and a **Python backend**:

```text
job-market-intelligence/
├── backend/              # Python (FastAPI, LangGraph, LangChain, Pydantic)
│   ├── app/
│   │   ├── api/            # FastAPI routes (start/stream run, resume interrupt, get brief)
│   │   ├── graph/          # StateGraph, TypedDict state, nodes, conditional edges, checkpointer
│   │   ├── tools/          # @tool jobs API client, rate-limit/timeout/error handling, deduplicator
│   │   ├── analysis/       # Batching (>200), pay normalization, skill canonicalization, stats
│   │   ├── schemas/        # Pydantic models for MarketBrief, insights, outlook, run notes
│   │   └── formatters/     # JSON & Markdown brief serializers
│   ├── samples/            # Clear run + ambiguous run (JSON, Markdown, questions asked)
│   └── .env.example
├── frontend/             # Static React + OpenUI client app
│   ├── src/
│   │   ├── api/            # HTTP / SSE client for start, resume, and brief retrieval
│   │   ├── components/     # Chat thread, HITL question prompt, OpenUI brief views
│   │   ├── store/          # Session/thread state (e.g., Zustand)
│   │   └── App.tsx
│   └── package.json
├── AGENTS.md
└── README.md
```

### Architectural Boundaries
- **Backend (`Python + FastAPI + LangGraph + LangChain`) is the source of truth:** Holds secrets/API keys server-side, owns the `StateGraph` and checkpointer (`MemorySaver`), runs deterministic Python logic (deduplication, retry caps, `>200` posting batching, pay/unit normalization, statistical aggregation), and produces validated Pydantic `MarketBrief` outputs in both **JSON** and **Markdown**.
- **Frontend (`React + OpenUI` static client app):** Starts as a chat interface and dynamically renders OpenUI components based on context (interactive choices/inputs for `1–3` clarifying questions and structured brief views with Markdown/JSON inspection), while tracking `thread_id` so HITL resumes continue on the exact same LangGraph thread.

---

## 3. Hard Requirements & Core Workflow

### Technical Minimum Bar
- **Explicit LangGraph `StateGraph` & Typed State:** Use a typed state schema (such as `TypedDict`) where every field has a clear purpose and can be explained.
- **Step 2 HITL Pause & Resume:** Pause on ambiguous requests (e.g., `"Engineer, Texas"`) using `interrupt(...)` with **1–3 targeted questions**, and resume on the same `thread_id` via `Command(resume=...)` with answers merged into state. Skip the pause when the request is already clear (e.g., `"Data Analyst, Bangalore"`).
- **Checkpointer:** Attach a checkpointer (such as `MemorySaver`) when compiling the graph so paused runs preserve state across `interrupt(...)` and `Command(resume=...)` on the same `thread_id`.
- **Two Conditional Routing Gates:**
  1. **Clarity gate:** Clarify (`interrupt(...)`) vs. skip pause.
  2. **Sufficiency / retry gate:** Enough postings vs. broaden search and re-fetch—capped at **at most 2 retries**, then proceed with available postings and document thin data/assumptions in the brief.
- **Tool Calling & Deduplication:** Expose public jobs API access via a LangChain `@tool` bound to the model (`.bind_tools(...)`), let the model decide tool usage/parameters within workflow steps, and deduplicate postings before analysis.
- **Structured Output (`JSON` + `Markdown`):** Produce the brief through Pydantic models (`.with_structured_output(...)`)—not ad-hoc free-text parsing—containing:
  - **Summary:** 2–3 sentences on the role and location.
  - **Insights:** Findings, each with a confidence tag (`High`, `Medium`, `Low`) and the posting count behind it.
  - **Recommendations:** Suggested job title, salary band, and top skills to lead the job description with.
  - **Hiring outlook:** One of `Favourable`, `Competitive`, or `Hard to fill`, with a one-line reason.
  - **Run notes:** Questions asked and answers given, postings analyzed, and assumptions/edge-case notes.

### Analysis & Edge-Case Requirements
- **Three Analysis Dimensions & `>200` Batching:** Analyze **Demand & volume** (count, recency, top employers), **Compensation** (median, middle 50%, and pay-disclosure share in a single currency and period), and **Skills** (counted once per posting with spelling/alias variants merged, such as `"Postgres"` and `"PostgreSQL"`). Split into batches and merge results when postings exceed **200**.
- **Edge-Case Resilience:** Handle `>200` postings, niche roles or small locations with sparse results, vague requests or vague clarification answers, missing or inconsistent salary data (hourly vs. annual, missing pay, currency normalization), and jobs API rate limits, timeouts, and errors without crashing.

### Deliverables & Constraints
- Keep secrets in `.env` (never committed) and **never commit the assessment PDF** to the repo.
- Include `samples/` containing two sample runs—one clear request (e.g., `"Data Analyst, Bangalore"`) and one ambiguous request (e.g., `"Engineer, Texas"`)—each with JSON brief, Markdown brief, and questions asked (if any).
- Do not scrape sites whose terms forbid scraping or rely on an off-the-shelf labor-market/salary product as the core logic.

---

## 4. Planned Enhancements & Design Notes

- **Multi-Source Ingestion -> Translators/Parsers -> Store -> Query Tool:** Support pluggable public job sources (candidates discussed: Adzuna, Remotive, and Arbeitnow endpoints `arbeitnow.com/api/job-board-api` and `arbeitnow.co.uk/api/job-board-api`), normalizing payloads into a unified posting schema, storing/querying via a query tool, and triggering refreshes on staleness intervals or low-return queries. Note any API terms/attribution requirements (such as linking back to Arbeitnow when used) and data-coverage caveats in run notes and docs.
- **Model & Guardrail Strategy:** DeepSeek V4.1 Flash is planned for chat/clarification, query/broadening decisions, extraction, and brief synthesis, paired with deterministic Python code for math/dedup/batching/caps and retries/fallbacks for structured output reliability.
- **Optional / Stretch Extras:** Retries or fallback model on malformed output, optional second HITL pause for search-plan review, parallel batch analysis via LangGraph `Send`, and cross-run preferences via LangGraph `Store`.

---

## 5. Agent Guidance for Working in This Repo

1. **Prioritize the core backend & deliverables first:** Lock down the `StateGraph`, typed state, `MemorySaver` + `interrupt()` / `Command(resume=...)`, conditional edges (max 2 retries), jobs `@tool` + deduplication, `>200` batching, Pydantic `MarketBrief` (`JSON` + `Markdown`), edge cases, and `samples/` runs before polishing secondary UI extras.
2. **Keep deterministic logic out of LLM prompts:** Perform counts, deduplication, retry counters (`<= 2`), unit/currency conversions, medians/IQRs, and batch merges in deterministic Python code.
3. **Keep state and schemas explainable:** Every `TypedDict` state field, node, conditional edge, and Pydantic field should have a clear purpose that can be explained in documentation, the 1-page write-up, and the 2–3 minute demo walkthrough.
4. **Enforce security and repo hygiene:** Never write real API keys or `.env` files into tracked files, and never add the assessment PDF to git.
