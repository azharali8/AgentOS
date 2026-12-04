# AgentOS

**A multi-agent software engineering platform for repository inspection, patch generation, test execution, and human-approved code changes.**

[![Python](https://img.shields.io/badge/Python-%3E%3D3.11.14-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?logo=fastapi&logoColor=white)](backend/app/main.py)
[![Next.js](https://img.shields.io/badge/Next.js-15.1.7-000000?logo=nextdotjs&logoColor=white)](frontend/package.json)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

AgentOS turns a natural-language or voice engineering instruction into a stateful, inspectable workflow. Instead of emitting unverified code snippets, a Supervisor agent coordinates specialized agents to analyze a target repository, propose structured patches, pause for human approval, run test suites, diagnose failures, and produce execution evidence.

---

## Project Status

AgentOS is under **active development** (API `0.3.0`, package metadata `0.1.0`).

- **Implemented & locally usable:** FastAPI backend, SQLite persistence, LangGraph checkpointing, Supervisor and specialized agents, patch validation and approval gates, Next.js Control Center, Python SDK (`sdk/agentos/`), and Ollama model routing.
- **Optional:** Redis-backed task queue, distributed locking, rate limiting, and event bus (`requirements-redis.txt`); AssemblyAI live speech-to-text for voice commands.
- **Not production-ready out of the box:** The checked-in `docker-compose.yml` leaves PostgreSQL credentials and some environment secrets unset, and application-level workspace checks are not an OS/container sandbox.

---

## Key Capabilities

| Area | Implemented Behavior |
| :--- | :--- |
| **Multi-Agent Orchestration** | Supervisor task decomposition and dependency-aware dispatch across Coding, Testing, Debugging, Reviewer, Research, and Security agents using LangGraph with SQLite checkpoints. |
| **Coding & Patch Validation** | Structured patch proposals checked for schema validity, Python syntax, whitespace-only edits, assertion/test preservation, path bounds, and original-file SHA-256 hashes before application. |
| **Testing & Bounded Recovery** | Executes project test runners, records failure artifacts, and routes failures through bounded diagnosis, repair proposals, renewed human approval, and retesting. |
| **Human-in-the-Loop Approval** | Generated patches and repair attempts pause at approval checkpoints (`WAITING_APPROVAL`) until explicitly approved or rejected. |
| **Workspace Isolation** | Canonical path validation, traversal/UNC/null-byte rejection, sensitive-file blocking, idle-workspace guards (`@workspace_transition`), and protection against targeting the AgentOS checkout itself. |
| **Model Routing** | Ollama integration with `AGENTOS_AUTO` verified pool failover, per-user local model preference, and resumable capacity checkpoints (`resume-model`). |
| **Interfaces** | Versioned FastAPI REST API (`/api/v1`), WebSocket event streaming, Next.js 15 Control Center, Python SDK (`sdk/agentos/`), and CLI (`backend/scripts/agentos_cli.py`). |
| **Voice Integration (Optional)** | Browser audio capture, AssemblyAI transcription, intent classification, and Command Gateway dispatch; browser `SpeechSynthesis` for feedback. |
| **Evaluation & Observability** | Metrics collection, hierarchical execution traces, audit logs, and standalone benchmark/evaluation scripts (`backend/scripts/evaluation/`, `evaluation/recovery_pilot/`). |

---

## Architecture Overview

The Next.js Control Center (and optional Voice Agent) dispatches requests to the FastAPI backend. The Supervisor coordinates specialized agents over a LangGraph state graph backed by SQLite (or optional Redis/PostgreSQL).

```mermaid
flowchart TD
    U[User] --> UI[Next.js Control Center / SDK / CLI]
    UI -->|REST / WebSocket| API[FastAPI /api/v1]
    UI -->|Optional Audio| VOICE[Voice Agent & AssemblyAI STT]
    VOICE --> API
    API --> SUP[Supervisor & Task Decomposition]
    CTX[Repository Context & Intelligence] --> SUP
    SUP --> CODE[Coding Agent: Propose Patch]
    CODE --> VAL[Validate Schema, Syntax, Hashes & Paths]
    VAL --> APP{Human Approval}
    APP -->|Approved| APPLY[Apply Verified Patch]
    APP -->|Rejected| CANCEL[Cancelled Result]
    APPLY --> TEST[Testing Agent: Run Tests]
    TEST -->|Failure within budget| DBG[Debugger: Diagnosis & Repair]
    DBG --> CODE
    TEST -->|Pass| REV[Reviewer Agent]
    REV --> OUT[Persisted Task, Artifacts & Audit Events]
    CANCEL --> OUT
    OUT --> UI
```

---

## Repository Structure

```text
AgentOS/
├── backend/
│   ├── app/
│   │   ├── agents/          # Supervisor and specialized domain agents
│   │   ├── api/routes/      # FastAPI routers (/api/v1/* modularized into v1_*.py)
│   │   ├── auth/            # Authentication and RBAC (USER, DEVELOPER, ADMIN, VIEWER)
│   │   ├── code/            # Patch models, validation, and safe applier
│   │   ├── config/          # Pydantic settings and environment configuration
│   │   ├── db/              # SQLAlchemy models, session lifecycle, Alembic migrations
│   │   ├── evaluation/      # Runtime profiler, metrics collector, benchmark suites
│   │   ├── llm/             # Ollama and provider adapters
│   │   ├── security/        # Approval manager, rate limiter, sensitive-file policies
│   │   ├── services/        # Task, workspace, project, artifact, trace, and queue services
│   │   ├── tools/           # Filesystem, terminal, code, and git tools
│   │   ├── voice/           # AssemblyAI STT, command router, WebSocket voice pipeline
│   │   └── workflows/       # LangGraph multi-agent workflow definitions
│   ├── scripts/
│   │   ├── evaluation/      # Standalone phase benchmark and load-test scripts
│   │   ├── agentos_cli.py   # CLI client
│   │   └── run_worker.py    # Optional standalone worker process
│   └── tests/               # Unit and integration test suites
├── config/                  # YAML definitions (agents.yaml, security.yaml, tools.yaml)
├── docs/                    # Architecture audits and verification reports
├── evaluation/              # Recovery pilot evaluator and datasets
├── examples/sdk/            # Python SDK usage examples
├── frontend/                # Next.js 15 / React 19 / TypeScript Control Center
├── scripts/                 # Utility scripts (e.g., verify_ollama_models.py)
├── sdk/agentos/             # Python SDK package
├── .env.example             # Environment configuration template
├── .github/workflows/       # CI and security GitHub Actions workflows
├── Dockerfile               # Backend container build
├── docker-compose.yml       # Multi-service Compose template (requires configuration)
├── pyproject.toml           # Python project metadata and pytest configuration
├── requirements.txt         # Core Python dependencies
└── requirements-redis.txt   # Optional Redis coordination dependencies
```

---

## Technology Stack

| Layer | Technology |
| :--- | :--- |
| **Backend API** | Python `>=3.11.14`, FastAPI, Pydantic v2, Uvicorn |
| **Orchestration** | LangGraph, LangChain Core, `langgraph-checkpoint-sqlite` |
| **Persistence** | SQLAlchemy 2, Alembic, SQLite (default); optional Redis (`redis>=5.0.1`) and PostgreSQL (`psycopg2-binary`) |
| **Model Runtime** | Ollama (`http://localhost:11434`) with structured-output validation |
| **Frontend** | Next.js `15.1.7`, React `19`, TypeScript `5.7.3`, Tailwind CSS, Lucide Icons |
| **Voice (Optional)** | AssemblyAI speech-to-text, browser `MediaRecorder` / `SpeechSynthesis` |
| **Testing & CI** | `pytest`, `pytest-asyncio`, Node built-in test runner (`node --test`), ESLint, GitHub Actions |

---

## Prerequisites

- **Python 3.11.14 or newer** (declared in `pyproject.toml` and `.python-version`)
- **Node.js 20** and `npm` (matching `.github/workflows/ci.yml`)
- **Git**
- **Ollama** running locally (or reachable at `OLLAMA_BASE_URL`) with at least one compatible model
- **Optional:** An **AssemblyAI API key** for live voice transcription; **Redis** if enabling distributed queue/rate-limit/event backends

---

## Installation and Setup

### 1. Clone and create a Python environment

```bash
git clone https://github.com/azharali8/AgentOS.git
cd AgentOS
python -m venv .venv
```

Activate the virtual environment:

```bash
# macOS / Linux
source .venv/bin/activate
```

```powershell
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
```

### 2. Install backend dependencies

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

For optional Redis-backed queue, rate-limit, and event-bus support:

```bash
python -m pip install -r requirements-redis.txt
```

### 3. Configure environment variables

Copy the example template to `.env`:

```bash
# macOS / Linux
cp .env.example .env
```

```powershell
# Windows PowerShell
Copy-Item .env.example .env
```

Set `WORKSPACE_ROOT` to an external project directory (separate from the AgentOS checkout), and verify available Ollama models:

```bash
ollama list
python scripts/verify_ollama_models.py
```

`verify_ollama_models.py` writes an ignored, local `data/model-verification.json` cache valid for 7 days.

### 4. Initialize the database

Database tables are initialized automatically on FastAPI startup via `init_db()` in `backend/app/main.py` (default SQLite path: `data/agentos.db`).

### 5. Install frontend dependencies

```bash
cd frontend
npm ci
```

---

## Environment Configuration

Key settings defined in [backend/app/config/settings.py](backend/app/config/settings.py) and [.env.example](.env.example):

| Variable | Purpose | Default | Required |
| :--- | :--- | :--- | :--- |
| `WORKSPACE_ROOT` | Absolute path to the active target project directory | `<repo>/workspace` | Optional (recommended) |
| `LLM_PROVIDER` | Active LLM adapter | `ollama` | Optional |
| `OLLAMA_BASE_URL` | Ollama server URL | `http://localhost:11434` | Optional |
| `OLLAMA_MODEL` | Model name or `AGENTOS_AUTO` pool routing | `AGENTOS_AUTO` | Optional |
| `DATABASE_URL` | SQLAlchemy database URL | `sqlite:///./data/agentos.db` | Optional |
| `AUTH_ENABLED` | Enforce JWT / API key auth (`false` for local quickstart) | `false` | Optional |
| `JWT_SECRET` | Signing secret for JWT tokens (change outside localhost) | Placeholder dev string | Required in prod |
| `API_KEY_SALT` | Salt for API key hashing (change outside localhost) | Placeholder dev string | Required in prod |
| `QUEUE_BACKEND` | Task queue backend (`sqlite` or `redis`) | `sqlite` | Optional |
| `RATE_LIMIT_BACKEND` | Rate limiter backend (`memory` or `redis`) | `memory` | Optional |
| `EVENT_BACKEND` | Event stream backend (`db`, `redis`, or `both`) | `db` | Optional |
| `REDIS_URL` | Redis connection string when Redis backends are enabled | `redis://localhost:6379/0` | Optional |
| `VOICE_PROVIDER` | Speech-to-text provider | `assemblyai` | Optional |
| `ASSEMBLYAI_API_KEY` | API key for live AssemblyAI voice transcription | Unset | Optional (for voice) |

---

## Running AgentOS

### 1. Start the backend

From the repository root with `.venv` active:

```bash
python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

### 2. Start the frontend

In a second terminal from `frontend/`:

```bash
npm run dev -- --hostname 127.0.0.1 --port 3001
```

Open `http://127.0.0.1:3001` in your browser. The frontend defaults to `http://localhost:8000` (override via `NEXT_PUBLIC_API_URL` in `frontend/.env.local`).

### 3. Optional distributed worker (Redis mode)

When `QUEUE_BACKEND=redis` is configured and Redis is running:

```bash
python backend/scripts/run_worker.py
```

---

## API Documentation

With the backend running on `http://127.0.0.1:8000`:

- **Swagger UI:** `http://127.0.0.1:8000/docs`
- **ReDoc:** `http://127.0.0.1:8000/redoc`
- **Liveness Probe:** `GET http://127.0.0.1:8000/health`
- **Readiness Probe:** `GET http://127.0.0.1:8000/ready`
- **Versioned REST API Prefix:** `/api/v1` (`/tasks`, `/agents`, `/approvals`, `/artifacts`, `/auth`, `/evaluations`, `/events`, `/system`, `/workspace`, `/intelligence`, `/projects`, `/voice`)
- **WebSockets:** `/api/v1/events/ws/{task_id}` (task event streaming) and `/api/v1/voice/ws` (streaming voice)

---

## Testing

### Backend

Run the full backend test suite from the repository root:

```bash
python -m pytest backend/tests/ -q --tb=short
```

Run a targeted test module:

```bash
python -m pytest backend/tests/unit/test_projects.py -v --tb=short
```

### Frontend

From `frontend/` (`npm test` runs `next build`, so Node tests are invoked directly):

```bash
npm run lint
node --test tests/*.test.cjs
npm run build
```

---

## Docker and Deployment

The repository includes [Dockerfile](Dockerfile), [Dockerfile.render](Dockerfile.render), and [docker-compose.yml](docker-compose.yml) for containerized setups with PostgreSQL and Redis.

- These files are templates for self-managed deployment; `docker-compose.yml` leaves PostgreSQL credentials, `SESSION_SECRET_KEY`, and provider keys blank, and its `frontend` service expects a prebuilt output.
- Configure secrets, database credentials, CORS origins, and `AUTH_ENABLED=true` before exposing AgentOS beyond localhost.

---

## Security and Design Principles

- **Approval-gated mutations:** Generated patches and repair attempts require human approval before application.
- **Workspace confinement:** Path canonicalization, traversal/UNC/null-byte checks, sensitive-file policies, and `@workspace_transition` idle guards protect the active root.
- **Patch integrity:** Original-file SHA-256 hashes are verified prior to patching to prevent blind overwrites.
- **Role-based access control & auditing:** `USER`, `DEVELOPER`, `ADMIN`, and `VIEWER` roles, rate limiting, and audit logs (`GET /api/v1/system/audit-logs`).
- **Scope boundary:** These are application-level controls, not an OS or VM sandbox. Run untrusted generated code in an isolated environment.

---

## Current Limitations

- Local small models vary in structured-output and coding reliability compared to larger cloud-hosted models.
- Distributed worker mode, PostgreSQL, and Redis require external services and separate validation beyond the default SQLite local setup.
- Live voice transcription requires an AssemblyAI API key and a browser supporting `MediaRecorder` / `AudioWorklet`.
- Reserved OAuth variables (`GOOGLE_OAUTH_*`, `GITHUB_OAUTH_*`) are present in `.env.example` and settings, but OAuth login routes are not yet enabled.

---

## Contributing and License

Contributions focused on reliability, test coverage, security hardening, and documentation accuracy are welcome via issues or pull requests. Please run the relevant backend and frontend checks before submitting changes.

AgentOS is licensed under the **Apache License 2.0**. See [LICENSE](LICENSE) for full terms.
