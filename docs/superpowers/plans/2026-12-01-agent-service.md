# Agent service and chat panel Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A LangGraph agent as `services/agent-service` (FastAPI, :8003) with conversations and plan adjustments in PostgreSQL, a chat panel on the plot page, and the plot page showing the adjusted plan, running locally and deployed to EC2.

**Architecture:** The course graph (load_farm → triage → escalate | agent ⇄ approval/tools) compiled with a sync `PostgresSaver` on a `psycopg_pool.ConnectionPool`; two small tables (`conversations`, `plan_adjustments`) in the same `agent` database. The frontend talks to it only from server code: Next route handlers proxy the browser's chat calls, and the plot page reads the adjustment server-side.

**Tech Stack:** Python 3.12, uv, FastAPI ~0.115, LangGraph, langgraph-checkpoint-postgres, psycopg 3, boto3 (Bedrock Converse, `eu.amazon.nova-pro-v1:0`), httpx, pydantic-settings; Next.js 16 (App Router, route handlers), TypeScript.

**Spec:** `docs/superpowers/specs/2026-12-01-agent-service-design.md`

## Global Constraints

- The user runs all `git` commands. No task commits; each task ends with a checkpoint where the user may commit.
- No automated tests in this step (the user's decision: tests come next). Each task is verified by the commands and manual checks it lists.
- Services talk over HTTP only and never import each other's code. The browser never calls a service directly.
- Every setting comes from `.env` through `config.py` (pydantic-settings, `env_file` next to the code, `extra="ignore"`). A missing required variable stops startup naming it. `.env.example` lists all variables.
- Errors are RFC 9457 `application/problem+json` `{type, title, status, detail, code}`; codes are uppercase as in planner-service: `VALIDATION`, `NOT_FOUND`, `UPSTREAM_UNAVAILABLE` (503 + `Retry-After: 5`), `INTERNAL`, plus `APPROVAL_PENDING` and `NO_PENDING_APPROVAL` (409).
- `X-Farm-Id` is required on every `/v1` route and must be a UUID.
- Model id `eu.amazon.nova-pro-v1:0`, region from `AWS_REGION`; credentials from the default boto3 chain only.
- Adjustments are limited to −30..30 percent; 0 removes the row.
- Frontend: read `services/frontend/node_modules/next/dist/docs/01-app/01-getting-started/15-route-handlers.md` and `05-server-and-client-components.md` before Task 5 and Task 6 code.

## Review Focus

1. **A message after a failed turn** (Bedrock timed out mid-turn): the next message must work, not fail on two user messages in a row. → `merge_roles` in Task 2, checked in Task 4 step "failed turn".
2. **Typing while a yes/no is pending**: the API answers 409 `APPROVAL_PENDING` and the panel disables the text box. → Task 3 and Task 6 checks.
3. **Another farm's conversation or plot** (`X-Farm-Id` of farm B on farm A's conversation or plot): 404, never the data. → Task 3 check.
4. **Restart while paused for approval**: GET returns the history and the pending call, and "yes" completes it. → Task 4 restart check.
5. **agent-service down or no soil chosen**: the plot page still shows the plan, unadjusted, with a note; the agent asks how wet the soil was instead of guessing. → Task 6 and Task 4 checks.

---

## File structure

```
services/agent-service/
  pyproject.toml, uv.lock          deps
  .env.example                     REGISTRY_URL, PLANNER_URL, DATABASE_URL, MODEL_ID, AWS_REGION, UPSTREAM_TIMEOUT_SECONDS
  docker-compose.yml               local postgres:16 with the agent database on :55433
  config.py                        Settings
  errors.py                        copy of planner-service errors.py + ConflictProblem subclasses
  store.py                         pool, tables, conversations and adjustments queries
  clients.py                       Registry/Planner HTTP calls used by graph and routes
  graph.py                         prompts, tools, state, nodes, build_graph(...)
  schemas.py                       request/response models
  main.py                          lifespan wiring, routes
  agent.service                    systemd unit
  README.md, OVERVIEW.md
services/frontend/
  .env.example                     + AGENT_URL
  src/lib/env.ts, http.ts          + "agent" service, sendJson
  src/lib/agent.ts                 server-only agent client
  src/lib/adjust.ts                applyAdjustment (pure)
  src/app/api/chat/...             route handlers (proxy)
  src/components/chat-panel.tsx    client component
  src/app/plots/[id]/page.tsx      adjustment + panel
scripts/run-all.sh, scripts/deploy.sh
```

---

### Task 1: Service skeleton, settings, storage

**Files:**
- Create: `services/agent-service/{pyproject.toml,.env.example,docker-compose.yml,config.py,errors.py,store.py,main.py}`

**Interfaces:**
- Produces:
  - `config.Settings` fields: `registry_url: str`, `planner_url: str`, `database_url: str`, `model_id: str`, `aws_region: str` (all required, `min_length=1`; URLs stripped of trailing `/`), `upstream_timeout_seconds: float = 10` (`gt=0`).
  - `store.open_pool(database_url: str) -> ConnectionPool` with `kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}`, `open=True`.
  - `store.create_tables(pool) -> None` (both `CREATE TABLE IF NOT EXISTS`, exact columns from the spec, `CHECK (percent BETWEEN -30 AND 30)`).
  - `store.create_conversation(pool, farm_id: UUID) -> UUID`; `store.conversation_farm(pool, conversation_id: UUID) -> UUID | None`.
  - `store.get_adjustment(pool, plot_id: str) -> float` (0 when no row); `store.set_adjustment(pool, plot_id: str, farm_id: str, percent: float) -> None` (upsert; 0 deletes).
  - `errors.py`: planner-service's file verbatim, plus `class ConflictProblem(ApiProblem): status = 409` with subclasses `ApprovalPending` (`code = "APPROVAL_PENDING"`) and `NoPendingApproval` (`code = "NO_PENDING_APPROVAL"`).

- [ ] **Step 1: Create the project**

`pyproject.toml` modelled on planner-service (`package = false`, same `[tool.uv]` and dev group, no coverage gate). Then:
```bash
cd services/agent-service
uv add "fastapi~=0.115.0" "uvicorn~=0.32.0" httpx pydantic-settings boto3 langgraph langgraph-checkpoint-postgres "psycopg[binary]" psycopg-pool
```
Expected: `uv.lock` written, no resolution errors.

- [ ] **Step 2: Local PostgreSQL**

`docker-compose.yml`: `postgres:16`, `POSTGRES_USER=agent`, `POSTGRES_PASSWORD=agent`, `POSTGRES_DB=agent`, port `"55433:5432"`, named volume `agent-pgdata` (so data survives `docker compose down`), healthcheck `pg_isready -U agent -d agent`. `.env.example`:
```
REGISTRY_URL=http://127.0.0.1:8000
PLANNER_URL=http://127.0.0.1:8002
# Local: docker compose up -d --wait (this folder). Production: written by scripts/deploy.sh.
DATABASE_URL=postgresql://agent:agent@127.0.0.1:55433/agent
# In eu-north-1 Nova Pro is only callable through the EU inference profile.
MODEL_ID=eu.amazon.nova-pro-v1:0
AWS_REGION=eu-north-1
UPSTREAM_TIMEOUT_SECONDS=10
```
Run: `docker compose up -d --wait && cp .env.example .env`
Expected: container healthy.

- [ ] **Step 3: Write `config.py`, `errors.py`, `store.py`, and a `main.py` whose lifespan reads `Settings()`, opens the pool, runs `create_tables`, stores the pool on `app.state.pool`, closes it on shutdown, and serves `GET /health` → `{"status": "ok"}` (no DB or Bedrock call).**

- [ ] **Step 4: Verify**

Run: `uv run uvicorn main:app --port 8003` then `curl -s localhost:8003/health`
Expected: `{"status":"ok"}`; `docker compose exec postgres psql -U agent -d agent -c '\dt'` lists `conversations` and `plan_adjustments`.
Run with `DATABASE_URL=` (empty): startup fails naming `database_url`.

- [ ] **Step 5: Checkpoint** (user may commit)

---

### Task 2: The graph

**Files:**
- Create: `services/agent-service/clients.py`, `services/agent-service/graph.py`

**Interfaces:**
- Consumes: `Settings`, `store.get_adjustment`, `store.set_adjustment`, `errors.UpstreamUnavailable`.
- Produces:
  - `clients.Upstream(registry_url, planner_url, timeout_seconds)` with `farm_plots(farm_id: str) -> list[dict]` (`GET /v1/plots?farm_id=`), `farm_exists(farm_id: str) -> bool`, `plot(plot_id: str) -> dict | None`, `plan(plot_id: str, soil_state: str, days: int) -> dict`, `patch_plot(plot_id: str, body: dict) -> dict`, `close()`. `farm_plots`, `farm_exists` and `plot` raise `UpstreamUnavailable("registry-service", …)` on network errors or 5xx; `plan` and `patch_plot` raise `ToolError(message)` (defined in `clients.py`) for any failure, including 4xx with the problem `detail` in the message.
  - `graph.build_graph(upstream: Upstream, pool: ConnectionPool, bedrock, model_id: str, checkpointer) -> CompiledStateGraph`.
  - `graph.merge_roles(messages: list[dict]) -> list[dict]`: joins consecutive messages with the same `role` into one (content lists concatenated).
  - State: `messages: Annotated[list, operator.add]`, `farm_id: str`, `soil_state: str | None`, `plots: list`, `approved: bool`, `route: str`, `urgency: str`, `reason: str`.
  - Interrupt payload: `list[{"name": str, "input": dict}]`; resume value `"yes" | "no"`.

- [ ] **Step 1: Write `clients.py`** following planner-service `clients.py` (one `httpx.Client`, `_get` mapping timeouts and connection errors).

- [ ] **Step 2: Write `graph.py`** from the course code in the spec with these differences, nothing else:
  - `SYSTEM_PROMPT`, `TRIAGE_PROMPT`, `CLASSIFY`, `TOOLS`, `RISKY = {"change_emitter", "adjust_plan"}` verbatim from the course, plus one prompt line: `- If get_plan says the soil state is unknown, ask the grower how wet the soil was yesterday: dry, half or wet.` The plots in the prompt are `{id, name, crop_id, emitter_id}` only.
  - `load_farm` uses `upstream.farm_plots(state["farm_id"])`.
  - `get_plan(plot_id)`: when `state["soil_state"]` is None return `{"error": "Soil state unknown. Ask the grower how wet the soil was yesterday (dry, half or wet)."}`; else `upstream.plan(plot_id, soil_state, 3)`, scaled by `store.get_adjustment` exactly as the course code (round `run_minutes` and `litres`, add `adjustment_percent`).
  - `change_emitter` → `upstream.patch_plot(plot_id, {"emitter_id": emitter_id})`.
  - `adjust_plan`: `abs(percent) > 30` → the course error; else `store.set_adjustment(pool, plot_id, state["farm_id"], percent)` → `{"saved": True}`.
  - `tools` node: `call["input"].get("plot_id")`; a `ToolError` becomes `{"error": str(e)}`.
  - `approval` interrupts with `[{"name": c["name"], "input": c["input"]} for risky calls]`.
  - `escalate`: `logging.getLogger("agent").warning("escalation farm=%s urgency=%s reason=%s", …)`, then the course reply text.
  - `agent` and `triage` call `bedrock.converse` with `messages=merge_roles(...)`. Any `botocore` `ClientError`/`BotoCoreError` raises `UpstreamUnavailable("Bedrock", "did not answer")`.
  - Edges exactly as the course graph. `compile(checkpointer=checkpointer)`.

- [ ] **Step 3: Verify from a REPL script** (scratch, not committed): build with `PostgresSaver(pool)` after `checkpointer.setup()`, invoke `{"messages":[user "What should I water today on <plot name>?"], "farm_id": <seeded farm>, "soil_state": "half"}` with a new `thread_id`.
Expected: the reply quotes minutes from the planner; `[route] agent`. Then "the leaves are turning yellow": route `agronomist`, the fixed reply, a WARNING line.

- [ ] **Step 4: Checkpoint**

---

### Task 3: HTTP API

**Files:**
- Create: `services/agent-service/schemas.py`
- Modify: `services/agent-service/main.py`

**Interfaces:**
- Consumes: `build_graph`, `Upstream`, `store.*`, `errors.*`.
- Produces (HTTP, used by Task 5):
  - `POST /v1/conversations` → 201 `{"id": str}`
  - `GET /v1/conversations/{id}` → `Conversation`
  - `POST /v1/conversations/{id}/messages` body `{"text": str 1..2000, "soil_state": "dry"|"half"|"wet"|null}` → `Conversation`
  - `POST /v1/conversations/{id}/approval` body `{"answer": "yes"|"no"}` → `Conversation`
  - `GET /v1/plots/{plot_id}/adjustment` → `{"plot_id": str, "percent": float}`
  - `Conversation = {"id": str, "messages": [{"role": "grower"|"agent", "text": str}], "pending_approval": [{"name": str, "input": dict}] | null}`

- [ ] **Step 1: Lifespan** builds `Upstream`, `boto3.client("bedrock-runtime", region_name=settings.aws_region, config=Config(read_timeout=60, retries={"max_attempts": 2}))`, `PostgresSaver(pool)` + `.setup()`, and `app.state.graph`.

- [ ] **Step 2: Routes.** A `farm_id` dependency reads the `X-Farm-Id` header as `UUID` (missing/invalid → 422 `VALIDATION`). A `conversation` dependency loads `store.conversation_farm` and answers 404 `NOT_FOUND` when missing or different from the header. `Conversation` is built from `graph.get_state(config)`: text blocks of `user` messages → `grower`, of `assistant` → `agent`, others skipped; `pending_approval` from `snapshot.interrupts[0].value` when present. Messages route: pending → 409 `APPROVAL_PENDING`; else `graph.invoke({"messages": [user text], "farm_id", "soil_state"}, config)`. Approval route: nothing pending → 409 `NO_PENDING_APPROVAL`; else `graph.invoke(Command(resume=answer), config)`. Adjustment route: `upstream.plot` is None or its `farm_id` differs → 404; else `store.get_adjustment`. Use sync `def` routes.

- [ ] **Step 3: Verify with curl** (registry and planner running, seeded farm `F`, another farm `G`, plot `P` of `F`):
  - no header → 422; `X-Farm-Id: nope` → 422.
  - `POST /v1/conversations` with `F` → 201; with an unknown UUID → 404.
  - message "Give <P name> 15% more from now on" with `soil_state: "half"` → `pending_approval` = `[{"name":"adjust_plan","input":{"plot_id":P,"percent":15}}]`.
  - another message now → 409 `APPROVAL_PENDING`.
  - `GET` the conversation with `X-Farm-Id: G` → 404; `GET /v1/plots/P/adjustment` with `G` → 404.
  - approval `yes` → `pending_approval: null`, agent confirms; `GET /v1/plots/P/adjustment` with `F` → `percent: 15`.
  - approval again → 409 `NO_PENDING_APPROVAL`.
  - "Give it 50% more" → the agent says it needs an agronomist (via the tool error or triage); the adjustment stays 15.

- [ ] **Step 4: Checkpoint**

---

### Task 4: Persistence and failure checks (the exercise)

**Files:** none new (fixes go to Task 2/3 files).

- [ ] **Step 1: Restart while paused.** Start a conversation that ends in a pending `adjust_plan`. Stop uvicorn (Ctrl-C). Start it again. `GET` the conversation.
Expected: same messages and the same `pending_approval`. Approval `yes` → saved; adjustment endpoint shows it.

- [ ] **Step 2: Restart the database container** (`docker compose restart`) with the service running, then send a message.
Expected: the pool reconnects; the message works (one 503 at most during the restart).

- [ ] **Step 3: Failed turn.** Set `MODEL_ID=bogus` in `.env`, restart, send a message → 503 `UPSTREAM_UNAVAILABLE`. Restore `MODEL_ID`, restart, send another message in the same conversation.
Expected: a normal reply (no Bedrock alternation error); `GET` shows both grower messages.

- [ ] **Step 4: No soil state.** Message "How long do I water <P name> today?" with `soil_state: null`.
Expected: the agent asks how wet the soil was yesterday; no number is invented.

- [ ] **Step 5: Write `README.md` and `OVERVIEW.md`** in the style of planner-service: API, settings, local Postgres, the restart check above, design decisions (link to the spec), known limits (no auth on `X-Farm-Id`, escalations only logged).

- [ ] **Step 6: Checkpoint**

---

### Task 5: Frontend server side: agent client and proxy

**Files:**
- Modify: `services/frontend/.env.example`, `src/lib/env.ts`, `src/lib/http.ts`
- Create: `src/lib/agent.ts`, `src/app/api/chat/conversations/route.ts`, `src/app/api/chat/conversations/[id]/route.ts`, `src/app/api/chat/conversations/[id]/messages/route.ts`, `src/app/api/chat/conversations/[id]/approval/route.ts`

**Interfaces:**
- Consumes: Task 3 HTTP API.
- Produces:
  - `ServiceName` gains `"agent"` (`AGENT_URL`, label `agent-service`).
  - `http.sendJson<T>(service, method: "GET" | "POST", path: string, timeoutMs: number, options?: { body?: unknown; headers?: Record<string, string> }) -> Promise<T>`, with the same error mapping as `getJson` (`getJson` becomes a call to it).
  - `agent.ts`: `type ChatMessage`, `type PendingCall`, `type Conversation` (shapes from Task 3); `createConversation(farmId)`, `getConversation(farmId, id)`, `sendMessage(farmId, id, text, soilState: SoilState | null)`, `answerApproval(farmId, id, answer: "yes" | "no")`, `getAdjustment(farmId, plotId): Promise<number>`. Chat calls time out at 60000 ms, the adjustment at 3000 ms.
  - Route handlers under `/api/chat/conversations…` mirror the agent API one-to-one. Each reads `x-farm-id` from the incoming request, calls `agent.ts`, and returns the JSON; a `ServiceError` becomes its status (or 503 when null) with `{detail, code}`; a `ConfigError` becomes 500 with its message.

- [ ] **Step 1:** Read the two Next docs named in Global Constraints.
- [ ] **Step 2:** Implement the files above. `.env.example` gains `AGENT_URL=http://127.0.0.1:8003`.
- [ ] **Step 3: Verify:** `npm run lint` and `npx tsc --noEmit` clean; `curl -X POST -H 'x-farm-id: F' localhost:3000/api/chat/conversations` → `{"id": …}`; with agent-service stopped → 503 with a `detail` naming agent-service.
- [ ] **Step 4: Checkpoint**

---

### Task 6: Plot page: adjusted plan and chat panel

**Files:**
- Create: `src/lib/adjust.ts`, `src/components/chat-panel.tsx`
- Modify: `src/app/plots/[id]/page.tsx`

**Interfaces:**
- Consumes: `getAdjustment`, the `/api/chat/...` routes, `Plan`, `SoilState`.
- Produces: `applyAdjustment(plan: Plan, percent: number): Plan` (scales `run_minutes` and `litres` of each day by `1 + percent / 100`; everything else unchanged; returns the same plan for 0). `<ChatPanel farmId={string} soil={SoilState | null} />` (`"use client"`).

- [ ] **Step 1: Adjusted plan.** In `PlanSection`, fetch the plan and `getAdjustment(plot.farm_id, plotId)` in parallel (pass `farmId` down from `PlotPage`). The adjustment failing must not fail the plan: catch it to `null`. Render `PlanView` with `applyAdjustment(plan, percent)` and, under the sign's numbers, `Adjusted +15% in chat` (sign shown for negatives: `−10%`) when percent ≠ 0, or `The chat adjustment could not be read; showing the plan as computed.` when null.

- [ ] **Step 2: Chat panel.** Layout: the page's main column keeps the plan; the panel goes below it on narrow screens and in a right column (`lg:`) on wide ones, inside the existing visual language (sign-plate, existing `Button`). Behaviour:
  - id in `localStorage["agropilot.chat." + farmId]`; missing → `POST /api/chat/conversations` and store it; a 404 on load → create a new one.
  - On mount, `GET` the conversation and render messages (grower right, agent left).
  - Send: `POST …/messages` with `{text, soil_state: soil}`, the text box and button disabled, "Thinking…" shown until the answer.
  - `pending_approval` → each call described in one line (`adjust_plan` → "Change the plan of <plot id or name if known> by +15% from now on"; `change_emitter` → "Change the emitter of … to <emitter_id>"), Yes and No buttons; the text box disabled until answered. After a "yes" that included `adjust_plan`, call `router.refresh()` so the sign shows the new numbers.
  - An error shows the `detail` under the box with the text kept; nothing is lost.
  - "New conversation" removes the key and creates a new one.

- [ ] **Step 3: Verify in the browser** (run-all running):
  - Ask to give the plot +15%, answer Yes: the sign's minutes grow by 15% and the note appears.
  - While Yes/No shows, the text box is disabled.
  - Restart agent-service only; reload: history and any pending Yes/No are back.
  - Stop agent-service; reload: the plan shows with the "could not be read" note; sending shows an error, the text stays.
  - No soil chosen (`/plots/<id>` without `?soil=`): ask for the plan; the agent asks how wet the soil was.
  - `npm run lint`, `npx tsc --noEmit`, `npm run build` clean; existing Playwright tests (`npx playwright test`) still pass.
- [ ] **Step 4: Checkpoint**

---

### Task 7: run-all and deploy

**Files:**
- Modify: `scripts/run-all.sh`, `scripts/deploy.sh`
- Create: `services/agent-service/agent.service`

- [ ] **Step 1: `run-all.sh`:** `AGENT_PORT` (default 8003) and `AGENT_URL`, in the port check, `ensure_env agent-service .env .env.example`, `start agent agent-service env REGISTRY_URL=… PLANNER_URL=… uv run --no-active uvicorn main:app --host 127.0.0.1 --port "$AGENT_PORT"`, `AGENT_URL` passed to the frontend, `wait_until_up agent "$AGENT_URL/health"`, listed in the final banner and header comment. If the local agent Postgres is not up, agent-service fails at startup and run-all says so through its existing "stopped while starting" message; the README tells the user to run `docker compose up -d --wait` in agent-service first.
Verify: `bash scripts/run-all.sh` starts five services; Ctrl-C stops them.

- [ ] **Step 2: `agent.service`:** copy of `planner.service` with agent-service paths and port 8003.

- [ ] **Step 3: `deploy.sh`:** header lists `agent-service :8003 127.0.0.1`. After the PostgreSQL readiness loop: if `psql -U agropilot -d registry -tAc "SELECT 1 FROM pg_database WHERE datname='agent'"` is empty, run `docker exec … createdb -U agropilot agent`. New step "agent-service" between planner and frontend: `uv sync --locked`; `write_env .env` with `REGISTRY_URL=http://127.0.0.1:8000`, `PLANNER_URL=http://127.0.0.1:8002`, `DATABASE_URL=postgresql://agropilot:$POSTGRES_PASSWORD@127.0.0.1:5432/agent`, `MODEL_ID=eu.amazon.nova-pro-v1:0`, `AWS_REGION=$AWS_REGION`, `UPSTREAM_TIMEOUT_SECONDS=10`; `restart_unit agent.service agent.service`; `wait_healthy agent.service http://127.0.0.1:8003/health`. Frontend `.env.local` gains `AGENT_URL=http://127.0.0.1:8003`.
Verify: `bash -n scripts/deploy.sh` passes; read the diff once against the spec. The live run happens when the user merges to main with the instance started.

- [ ] **Step 4: Update the root `README.md`** services table, mermaid diagram (frontend → agent → registry/planner, agent → Bedrock and its PostgreSQL) and quick start (local agent Postgres).

- [ ] **Step 5: Checkpoint**
