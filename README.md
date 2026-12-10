# Keystone IDP — Formally Verified Self-Service Internal Developer Platform

**Keystone IDP** (formerly Academic IDP / DevHub) is a self-service Internal Developer Platform tailored for academic and multi-tenant Kubernetes environments. It pairs a React self-service portal and FastAPI orchestration backend with a multi-provider AI DevOps Mentor, 32 Model Context Protocol (MCP) tools, a **CLIV-CEGIS** formal verification & blast-radius engine, human-in-the-loop (HITL) approval gates, and isolated per-service AI chat threads.

---

## Architecture Overview

```mermaid
graph TB
    subgraph Presentation["Presentation Layer (React + Vite)"]
        UI["Dashboard & CLIV-CEGIS Showcase"]
        SP["Service Catalog & Provisioning"]
        AP["AI DevOps Mentor (/agent SSE, Per-Service Threads)"]
        AD["Approvals Dashboard (/approvals, Risk-Sorted Queue)"]
    end

    subgraph Orchestration["Orchestration & Verification Layer (FastAPI)"]
        API["FastAPI v1 Router + JWT/Argon2 & Google OAuth"]
        LLM["Multi-Provider Adapter (Gemini / Groq / Ollama)"]
        ROUTER["Deterministic Tool Router & Context Budget"]
        STAGE["Per-Session Staging Overlay (STAGING_ROOT)"]
        CLIV["CLIV-CEGIS Engine (UMIG + Z3 SMT + Diffusion Risk)"]
        HITL["HITL Approval Engine & Retained Chat Store"]
        DB["PostgreSQL (users, projects, deployments, pending_actions, agent_chat_messages)"]
    end

    subgraph MCP["MCP Tool Servers (32 Tools)"]
        MCP_TF["Terraform Server (9 tools + Dockerized CLI)"]
        MCP_CICD["Workflow CI/CD Server (5 tools)"]
        MCP_GH["GitHub Server (4 tools)"]
        MCP_K8S["Kubernetes Server (5 tools)"]
        MCP_ARGO["ArgoCD Server (4 tools)"]
        MCP_POL["Policy & Catalog Server (5 tools)"]
    end

    UI --> API
    SP --> API
    AP -- "SSE + Live Approval Polling" --> API
    AD --> API
    API --> DB
    API --> LLM
    LLM --> ROUTER
    ROUTER --> MCP
    MCP --> STAGE
    STAGE --> CLIV
    CLIV -- "UNSAT Witness (K ≤ 2)" --> LLM
    CLIV -- "SAT & Risk < 90" --> HITL
```

---

## Key Platform Capabilities

### 1. CLIV-CEGIS Formal Verification & Causal Blast-Radius Gate
Mutating infrastructure proposals (`terraform_write_file`, `terraform_patch_file`, `workflow_write`, `workflow_patch`, `k8s_apply_manifest`) are verified before entering the HITL approval queue:
- **UMIG Compiler & Graph Delta (`backend/app/verification/graph_builder.py`)**: Compiles Terraform HCL (`iac/`), GitHub Actions YAML (`.github/workflows/`), Kubernetes manifests/templates (`k8s/`, `iac/templates/`), and SQLAlchemy tenant metadata into typed multigraphs $G_{\text{base}}$ and $G_{\text{staged}}$, extracting structural delta $\Delta G$.
- **Z3 SMT Policy Verifier (`backend/app/verification/smt_verifier.py`)**: Enforces 7 cross-layer invariants (`R1` cumulative tenant replica quota, `R2` namespace pod ceiling, `R3` cross-layer namespace existence, `R4` service-to-container port parity, `R5` CI working-directory integrity, `R6` RBAC platform-tier isolation, `R7` container security hardening) via `assert_and_track()` and extracts Minimal Unsatisfiable Subset (`unsat_core()`) counterexamples.
- **Causal Blast-Radius Scorer (`backend/app/verification/blast_radius.py`)**: Runs damped personalized impact diffusion ($\gamma = 0.65$) over $G_{\text{base}} \cup G_{\text{staged}}$ to score change risk $R \in [0, 100]$ (`LOW`, `MEDIUM`, `HIGH`, `CRITICAL`) and block changes above `BLAST_RADIUS_BLOCK_THRESHOLD` (`90.0`).
- **Bounded CEGIS Repair Loop (`backend/app/verification/verifier_service.py`)**: Streams structured counterexample witnesses back to the LLM via `verification_feedback` for up to `CEGIS_MAX_REPAIRS = 2` automated self-repair iterations; invalid proposals never pollute `pending_actions`.
- **Interactive Dashboard Showcase (`frontend/src/components/VerificationArchitecture/`)**: Visualizes all pipeline stages, the 4 UMIG planes, Z3 formulas, and offline evaluation metrics from [docs/cliv_cegis_evaluation.md](docs/cliv_cegis_evaluation.md), with a **Run Adversarial Demo →** button launching `/agent` directly with a drift-catching prompt.

### 2. Multi-Provider LLM Adapter, Quota Resilience & Token Efficiency
- **OpenAI-Compatible & Gemini Support (`backend/app/services/llm_adapter.py`)**: Switch seamlessly via `LLM_PROVIDER` (`gemini`, `groq`, `ollama`, or `openai_compatible`).
- **Exact 60-Second Quota Cooldown & Message Rollback**: Non-daily `429` rate limits trigger a `60s` (`RATE_LIMIT_COOLDOWN_SECONDS`) cooldown and automatic retry both mid-loop on the backend (with message-history rollback so retries do not duplicate turns) and via a live `60s` countdown banner fallback on `/agent`.
- **Token-Efficiency Stack**: Deterministic `select_tool_categories` routing (`tool_router.py`), `PRELOAD_READ_CONTEXT`, per-tool head/tail compaction (`context_budget.py`), duplicate tool-call loop guards, and older tool-turn summarization (`docs/token_efficiency.md` records a **57.1%** reduction in cumulative prompt tokens from `24,104` to `10,333` in offline benchmarks).

### 3. Live HITL Approval Auto-Continuation & Per-Service Retained Chats
- **Live Post-Approval Auto-Continuation**: `/agent` polls unresolved `approval_required` actions via `GET /api/v1/approvals/{action_id}`, updates cards live (`Approved & Executed`, `Approved — Execution Failed` with exact error output, or `Approval Rejected`), and automatically resumes multi-step workflows once a guide/admin approves in `/approvals`.
- **Unique Retained Chat per Service (`agent_chat_messages`)**: Conversations are persisted in PostgreSQL and partitioned strictly by `(user_id, project_id)`. Opening **Manage with AI Mentor** on any service card (or switching the **Chat Thread** dropdown in `/agent`) loads that service's isolated thread, feeds a compact prior-context summary back to the AI, supports per-thread **Clear Chat** (`DELETE /api/v1/agent/history`), and cleans up automatically when a service is deleted (`DELETE /api/v1/projects/{id}`).

### 4. Security, Staging & Multi-Tab Auth
- **Per-Session Staging Overlay (`staging_service.py`)**: Mutating Terraform/Workflow proposals stage changes into `STAGING_ROOT/{session_id}` first so read, format, init, validate, and plan tools inspect staged changes without touching real workspace files until approved.
- **Server-Side Identity Injection (`registry.py`, `approval_service.py`)**: `user_id` and `approver_id` are stripped from model tool declarations and injected exclusively from verified JWT context.
- **Auth & Multi-Account Sessions**: Supports JWT + Argon2 (`admin` / `admin` seeded automatically on startup for `ADMIN` testing) alongside Google OAuth (`clock_skew_in_seconds=60`). Frontend stores tokens per tab in `sessionStorage`, allowing Student and Admin accounts to stay logged in simultaneously across separate browser tabs.

---

## Project Structure

```
├── frontend/                  # React + Vite — Portal, Dashboard, Agent Chat, Approvals
│   └── src/
│       ├── components/        # Layout, MultiStepForm, VerificationArchitecture, VerificationFeedback
│       ├── context/           # Tab-isolated AuthContext (sessionStorage)
│       ├── pages/             # Dashboard, NewProject, AgentPage, ApprovalsDashboard, LoginPage
│       └── utils/             # Architecture showcase data & benchmark metrics
├── backend/                   # FastAPI — Agent loop, CLIV-CEGIS verification, HITL, MCP
│   ├── app/
│   │   ├── api/v1/endpoints/  # agent, approvals, auth, projects, health
│   │   ├── mcp_servers/       # github, kubernetes, argocd, policy, terraform, workflow
│   │   ├── models/            # User, Project, Deployment, PendingAction, AgentChatMessage
│   │   ├── services/          # ai_service, llm_adapter, approval_service, chat_history_service,
│   │   │                      # context_budget, project_service, staging_service, tool_router
│   │   └── verification/      # graph_builder, smt_verifier, blast_radius, verifier_service
│   ├── scripts/               # verify_bench.py (CLIV-CEGIS offline benchmark)
│   └── tests/                 # Offline pytest suite (auth, RBAC, chat history, CEGIS, phases)
├── iac/                       # Terraform — environments/dev, modules/k8s-namespace, templates/*.tpl
├── k8s/                       # Kustomize / Kubernetes manifests — ArgoCD target
├── docs/                      # token_efficiency.md, cliv_cegis_evaluation.md, database_migrations.md
└── docker-compose.yml         # PostgreSQL 16 + FastAPI backend (Terraform 1.9.8) + Vite frontend
```

---

## MCP Capabilities & Tools (32 Total)

| MCP Server | Category | Tool | Type | Description |
|------------|----------|------|------|-------------|
| **Terraform** | `terraform` | `terraform_list_files` | Read-only | List files and directories under `iac/` (reads staging if active) |
| | | `terraform_get_file` | Read-only | Paginated read (`start_line` / `end_line`) under `iac/` |
| | | `terraform_write_file` | **Mutating (CEGIS + HITL)** | Stage/create/update file under `iac/` |
| | | `terraform_patch_file` | **Mutating (CEGIS + HITL)** | Targeted `old_string` -> `new_string` edit under `iac/` |
| | | `render_template` | Read-only | Render Jinja2 template from `iac/templates/*.tpl` |
| | | `terraform_fmt` | Read-only / Exec | Format or check HCL formatting with Terraform CLI |
| | | `terraform_init` | Read-only / Exec | Run `terraform init -backend=false` |
| | | `terraform_validate` | Read-only / Exec | Validate Terraform configuration syntax |
| | | `terraform_plan` | Read-only / Exec | Generate speculative `terraform plan -no-color` |
| **CI/CD** | `cicd` | `workflow_list` | Read-only | List files in `.github/workflows/` |
| | | `workflow_get` | Read-only | Read workflow YAML file |
| | | `workflow_write` | **Mutating (CEGIS + HITL)** | Stage/write workflow YAML with internal YAML validation |
| | | `workflow_patch` | **Mutating (CEGIS + HITL)** | Targeted string patch on `.github/workflows/*.yml` |
| | | `workflow_validate` | Read-only | Validate GitHub Actions YAML structure |
| **GitHub** | `github` | `github_create_repo` | **Mutating (HITL)** | Create repository under configured `GITHUB_ORG` |
| | | `github_push_file` | **Mutating (HITL)** | Commit/update file in a GitHub repository (`Contents API`) |
| | | `github_list_repos` | Read-only | List organization repositories |
| | | `github_get_file_content` | Read-only | Read file contents from a GitHub repository |
| **Kubernetes** | `kubernetes` | `k8s_list_pods` | Read-only | List pods with status, restarts, and age |
| | | `k8s_get_pod_logs` | Read-only | Fetch pod logs (default `tail_lines=50`, deduplicated) |
| | | `k8s_get_namespace_resources` | Read-only | Inspect namespace resource quotas & usage |
| | | `k8s_get_events` | Read-only | Fetch recent cluster events in a namespace |
| | | `k8s_apply_manifest` | **Mutating (CEGIS + HITL)** | Apply a Kubernetes YAML manifest |
| **ArgoCD** | `argocd` | `argocd_get_app_status` | Read-only | Get sync and health status for an ArgoCD app |
| | | `argocd_list_apps` | Read-only | List ArgoCD applications |
| | | `argocd_sync_app` | **Mutating (HITL)** | Trigger ArgoCD application sync |
| | | `argocd_get_sync_diff` | Read-only | Preview pending GitOps diff |
| **Policy** | `policy` | `policy_check_quota` | Read-only | Validate requested replicas/DB against RBAC limits |
| | | `policy_estimate_cost` | Read-only | Estimate monthly USD infrastructure cost |
| | | `policy_get_user_role` | Read-only | Query authenticated user's role and quota usage |
| | | `catalog_list_projects` | Read-only | List the user's catalog services and deployments |
| | | `policy_approve_escalation` | **Mutating (HITL)** | Approve over-quota replica request (Guide/Admin only) |

> [!NOTE]
> `terraform_apply` is intentionally excluded from MCP tools; infrastructure applies run through protected GitHub Actions CI/CD workflows (`.github/workflows/terraform.yml`).

---

## Quick Start (Dockerized)

Terraform CLI (`1.9.8`) is pre-installed inside the backend Docker container.

### 1. Start Services

```powershell
# Build and start PostgreSQL, backend, and frontend
docker compose build
docker compose up -d

# Check container status
docker compose ps

# Frontend:          http://localhost:5173
# Backend OpenAPI:   http://localhost:8000/docs
```

- **Default Seeded Admin Account**: email `admin`, password `admin` (role: `admin`) for reviewing `/approvals`.
- **Two-Account Testing**: Open two browser tabs (Student + Admin); auth uses per-tab `sessionStorage` so both stay signed in independently.
- **Note after backend Python edits**: `docker compose restart backend` reloads Uvicorn; Vite hot-reloads frontend edits automatically.

### 2. Run Offline Verification & Tests

```powershell
# Full backend pytest suite (includes auth, RBAC, chat history, and CLIV-CEGIS)
docker compose exec backend pytest /app/tests -v

# CLIV-CEGIS offline benchmark (30 scenarios)
python backend/scripts/verify_bench.py --fake

# Frontend tests and lint
cd frontend
npm test
npm run lint
```

---

## Environment Variables & Configuration

Configure in `.env` (`Settings` in [config.py](file:///D:/EDI_IDP/backend/app/core/config.py)):

| Variable | Description | Default |
|----------|-------------|---------|
| `DATABASE_URL` | Async database URL | `sqlite+aiosqlite:///./idp_dev.db` *(PostgreSQL in Docker Compose)* |
| `LLM_PROVIDER` | Active LLM backend (`gemini`, `groq`, `ollama`, `openai_compatible`) | `gemini` |
| `GEMINI_API_KEY` / `GEMINI_MODEL` | Google Gemini credentials & model | `""` / `gemini-flash-latest` |
| `GROQ_API_KEY` / `GROQ_MODEL` | Groq API key & model | `""` / `openai/gpt-oss-120b` |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | Generic OpenAI-compatible / Ollama endpoint overrides | `""` |
| `PRELOAD_READ_CONTEXT` | Preload policy/workspace snapshot before LLM Call #1 | `True` |
| `RATE_LIMIT_COOLDOWN_SECONDS` | Exact automatic retry wait on transient rate limits | `60.0` |
| `GITHUB_TOKEN` / `GITHUB_ORG` | GitHub PAT and target owner/organization | `""` / `academic-idp` |
| `GOOGLE_CLIENT_ID` | Google OAuth Client ID for ID token verification | `""` *(disabled when empty)* |
| `IAC_DIR` / `WORKFLOWS_DIR` / `K8S_DIR` | Workspace directories for MCP + UMIG | `/app/iac`, `/app/.github/workflows`, `/app/k8s` |
| `STAGING_ROOT` / `STAGING_TTL_MINUTES` | Per-session staging overlay path & cleanup TTL | `./staging` / `60` |
| `CEGIS_MAX_REPAIRS` | Max bounded self-repair iterations | `2` |
| `BLAST_RADIUS_GAMMA` / `BLAST_RADIUS_BLOCK_THRESHOLD` | Diffusion damping factor & fail-closed risk score limit | `0.65` / `90.0` |

---

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/v1/agent/run` | Stream agent reasoning, CEGIS feedback, and HITL prompts (SSE); optional `project_id` scopes and persists service chat |
| `GET` | `/api/v1/agent/history` | Fetch retained AI chat history scoped by `(user, project_id)` |
| `DELETE` | `/api/v1/agent/history` | Clear retained AI chat for a single `project_id` (or general workspace) |
| `GET` | `/api/v1/approvals/pending` | List pending mutating actions (ordered by risk score / recency) |
| `GET` | `/api/v1/approvals/all` | List all approval decisions (newest first) |
| `GET` | `/api/v1/approvals/{action_id}` | Poll status, execution `result`, and `rejection_reason` of an action |
| `POST` | `/api/v1/approvals/{action_id}/approve` | Approve and execute a pending action (Guide/Admin only) |
| `POST` | `/api/v1/approvals/{action_id}/reject` | Reject a pending action with optional reason (Guide/Admin only) |
| `POST` | `/api/v1/auth/google` | Google ID token verification & exchange (60s clock skew tolerance) |
| `POST` | `/api/v1/auth/register` | Email/password sign-up (`STUDENT` role) |
| `POST` | `/api/v1/auth/login` | Identifier/password sign-in (`admin` supported) |
| `GET` | `/api/v1/auth/me` | Return current authenticated user |
| `POST` | `/api/v1/projects/create` | Create a new service catalog entry and initial deployment |
| `GET` | `/api/v1/projects` | List the current user's services and deployment metadata |
| `GET` | `/api/v1/projects/{project_id}/status` | Get project deployment status |
| `DELETE` | `/api/v1/projects/{project_id}` | Delete a service, its deployments, and its retained AI chat |
| `GET` | `/api/v1/health` | Service and database health check |

---

## Deployment, State & Security Considerations

1. **Output Sanitization**: Outputs from Terraform tools automatically redact RSA/EC/OpenSSH private keys (`[REDACTED_PRIVATE_KEY]`), JWTs (`[REDACTED_JWT_TOKEN]`), AWS keys (`[REDACTED_AWS_KEY]`), and inline secrets/URLs (`[REDACTED_SECRET]`).
2. **GitHub Personal Accounts vs Organizations**: `github_push_file` commits to existing repositories under `GITHUB_ORG`; `github_create_repo` and `github_list_repos` use `/orgs/{GITHUB_ORG}/repos`, so when `GITHUB_ORG` points to a personal GitHub username rather than a GitHub Organization, create the target repository with an initialized `main` branch beforehand.
3. **PostgreSQL Schema Upgrades**: `init_db()` runs `Base.metadata.create_all` plus column backfills on startup (creating new tables such as `agent_chat_messages` automatically). For older `pending_actions` tables missing `risk_score`, `verification_report`, or `proposal_id`, see [docs/database_migrations.md](docs/database_migrations.md).

## License

MIT
