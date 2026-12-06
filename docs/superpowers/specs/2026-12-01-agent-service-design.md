# Agent service and chat panel (design)

## Intent and why
Growers want to ask about their plots in plain words from the field: "how long do I water East block?", "give the tomatoes 15% more from now on", "the emitters were swapped". The course's LangGraph agent (Bedrock Nova Pro, triage, tools, approval interrupt) does this, but it runs as a script with an `InMemorySaver`: stop it and every conversation is gone, including one that is waiting for the grower's yes. In production the agent restarts on every deploy, and the grower may answer tomorrow.

So the agent becomes `services/agent-service`, a FastAPI service like the others, with conversations and plan adjustments kept in PostgreSQL, and the frontend gets a chat panel on the plot page.

## Goals
- A grower chats with the agent from a panel on the plot page. The conversation covers the whole farm.
- Plant or equipment problems never reach a tool: triage hands them to an agronomist (logged), as in the course graph.
- Every write waits for the grower's yes: `change_emitter` (registry PATCH) and `adjust_plan` (adjustments table).
- Conversations, including one paused for approval, and plan adjustments survive a restart of agent-service.
- The plot page shows the adjusted plan, so the sign and the chat give the same number.

## Non-goals
- Streaming replies.
- An agronomist case system. Escalations are logged only.
- Authentication. The farm comes from `X-Farm-Id`, which the frontend sets; nothing verifies the grower owns it.
- Automated tests in this step. They come in the next step; this step is verified by hand (below).
- Changes to the planner or registry.

## Anti-goals
- The model estimating or changing water amounts itself. Amounts come only from the planner, times the saved adjustment.
- A write that happens without an explicit yes, or that survives a "no".
- The agent touching a plot outside the `X-Farm-Id` farm.
- The plot page and the chat disagreeing about today's minutes.

## Constraints
- Services talk over HTTP only and never import each other's code. The browser never calls a service directly; Next.js server code does.
- URLs, model id, region and database URL come from `.env` through `config.py` (pydantic-settings). A missing required variable stops startup, naming it. A committed `.env.example` lists all variables.
- Errors are RFC 9457 `application/problem+json` with a stable `code`, like the other services.
- The planner requires `soil_state` (`dry|half|wet`) on `GET /v1/plots/{id}/plan`.
- The frontend's Next.js has a changed API: read `node_modules/next/dist/docs/` before writing route handlers or client components (services/frontend/AGENTS.md).
- Python 3.12, uv, sync FastAPI, like the other services.

## Approaches
1. **Plain request/reply, conversation id per farm in localStorage (picked).** The panel posts a message and waits for the whole reply. On open it loads the history, including a pending approval, from agent-service. Fits sync FastAPI, sync `boto3` and the sync `PostgresSaver`.
2. Streaming over server-sent events. Livelier, but needs SSE through the Next route handler and an async checkpointer, and `boto3` has no async client. Not worth it for 5-line replies.
3. Conversation id in the URL (`?c=`). Shareable, but collides with the existing `?soil=` links, and a grower has no reason to share a chat.

On where adjustments apply, the grower picked: **the page shows the adjusted plan**. The frontend reads the plot's adjustment from agent-service and scales the planner's numbers. (Rejected: the planner reading adjustments, which couples it to agent-service; chat-only, which gives two answers.)

## Design

### agent-service (port 8003)
Files follow the other services: `main.py`, `config.py`, `errors.py`, `schemas.py`, `graph.py` (state, nodes, edges, prompts, tools), `store.py` (adjustments table), `pyproject.toml`, `.env.example`, `README.md`, `OVERVIEW.md`.

**Settings** (`config.py`): `REGISTRY_URL`, `PLANNER_URL`, `DATABASE_URL` (the `agent` database, `postgresql://…/agent`), `MODEL_ID` (required; `.env.example` has `eu.amazon.nova-pro-v1:0`: in eu-north-1 Nova Pro is only callable through the EU inference profile, and the course's `amazon.nova-pro-v1:0` is rejected there), `AWS_REGION`, `UPSTREAM_TIMEOUT_SECONDS` (default 10). AWS credentials come from the standard boto3 chain (instance role on EC2, profile locally), never from `.env` in code.

**Storage**, all in the `agent` database:
- LangGraph `PostgresSaver` on a `psycopg_pool.ConnectionPool` (`autocommit=True`, `row_factory=dict_row`, as the library requires). `setup()` runs at startup and is idempotent.
- `conversations(id uuid primary key, farm_id uuid not null, created_at timestamptz not null default now())`: ties a conversation (the checkpointer's `thread_id`) to its farm before its first message.
- `plan_adjustments(plot_id uuid primary key, farm_id uuid not null, percent double precision not null check (percent between -30 and 30), updated_at timestamptz not null default now())`, created with `CREATE TABLE IF NOT EXISTS` at startup (both tables). Percent 0 deletes the row.
- The `agent` database itself is created once by hand locally (`CREATE DATABASE agent`) and by `scripts/deploy.sh` in production.

**Graph**: the course graph, unchanged in shape: `START → load_farm → triage → (escalate → END | agent)`, `agent → (approval → tools | tools | END)`, `tools → agent`. Differences from the script:
- `load_farm` reads `GET {REGISTRY}/v1/plots?farm_id=<X-Farm-Id>`.
- State gains `farm_id` and `soil_state` (from the request; may be null).
- `get_plan(plot_id)` calls the planner with `days=3` and the conversation's `soil_state`. If `soil_state` is null, the tool returns an error telling the model to ask the grower how wet the soil was yesterday (dry, half or wet); the tool takes an optional `soil_state` argument, so the model passes the grower's answer (the page's choice wins when there is one). Revised 2026-12-01 after review: without it the answer could never be used. It applies the saved adjustment as in the script (`run_minutes` and `litres` scaled and rounded, `adjustment_percent` added).
- `adjust_plan` writes the table instead of a dict; over ±30% still returns the "needs an agronomist" error.
- RISKY = `{change_emitter, adjust_plan}`. `approval` interrupts with the pending calls; the resume value is `"yes"` or `"no"`.
- `escalate` logs `farm_id`, plot names if mentioned, urgency and reason at WARNING, and answers with the fixed text from the script.
- Messages are kept in Bedrock Converse format in the state.

**API** (`X-Farm-Id` required on all `/v1` routes, must be a UUID, else 422 `VALIDATION`):
- `POST /v1/conversations` → `201 {"id": "<uuid>"}`. Checks the farm exists in the registry (404 `NOT_FOUND` if not) and inserts the `conversations` row.
- `GET /v1/conversations/{id}` → `{"id", "messages": [{"role": "grower"|"agent", "text"}], "pending_approval": [{"name", "input"}] | null}`. Only text blocks are returned; tool calls and results are hidden. Unknown id or another farm's conversation → 404 `NOT_FOUND`.
- `POST /v1/conversations/{id}/messages` body `{"text": str (1..2000), "soil_state": "dry"|"half"|"wet"|null}` → the same shape as GET, after the graph ran. While an approval is pending → 409 `APPROVAL_PENDING`. While another request on the same conversation is running → 409 `CONVERSATION_BUSY` (added after review: two tabs must not resume the same approval twice).
- `POST /v1/conversations/{id}/approval` body `{"answer": "yes"|"no"}` → the same shape. With nothing pending → 409 `NO_PENDING_APPROVAL`.
- `GET /v1/plots/{plot_id}/adjustment` → `{"plot_id", "percent"}` (0 when none). A plot not on the farm → 404 `NOT_FOUND`.
- `GET /health`.
- Bedrock failure, or the registry failing in `load_farm` or the farm/plot checks → 503 `UPSTREAM_UNAVAILABLE` with `Retry-After`, as in planner-service. The checkpoint keeps the conversation as it was before the failed step; the grower's message is kept, and the next message continues (consecutive same-role messages are merged before calling Bedrock, which requires alternating roles).
- A tool whose HTTP call fails (registry or planner down, or a 4xx such as an unknown emitter) returns `{"error": …}` to the model instead of failing the request, so every `toolUse` gets its `toolResult`.

### Frontend
- `.env.example` gains `AGENT_URL=http://127.0.0.1:8003`.
- `src/lib/agent.ts`: server-only client for the endpoints above, sending `X-Farm-Id`.
- Route handlers under `src/app/api/chat/…` proxy the browser's calls to agent-service. The browser sends the farm id it got from the page; the handler forwards it as `X-Farm-Id`.
- Plot page:
  - Reads the adjustment for the plot along with the plan. When it is not 0, `run_minutes` and `litres` of every day are scaled by `1 + percent/100` before display, and a note "Adjusted +15% in chat" shows by the sign. `need_mm`, the bucket and the gauge stay as the planner computed them.
  - If agent-service is down, the plan still shows, unadjusted, with a note that the adjustment could not be read. The plan never waits on or fails because of the agent.
  - A chat panel (client component): below the plan on narrow screens, a side column on wide ones. It keeps the conversation id in `localStorage` under `agropilot.chat.<farm_id>`, creates one if missing, and loads its history on open. It sends the page's current `soil` with each message. A pending approval shows as a short description of each call with **Yes** and **No** buttons, and the text box is disabled until answered. "New conversation" clears the stored id. A reply in progress shows "Thinking…".

### Running and deploying
- `scripts/run-all.sh` starts agent-service on `AGENT_PORT` (default 8003) and passes `AGENT_URL` to the frontend. It does not start PostgreSQL.
- Local PostgreSQL: `services/agent-service/docker-compose.yml` runs `postgres:16` on a local port with an `agent` database, for development.
- `scripts/deploy.sh`, after the PostgreSQL step:
  - creates the `agent` database in the existing `agropilot-postgres` container if it is missing (same user `agropilot`, same password);
  - writes agent-service's `.env` (`REGISTRY_URL`, `PLANNER_URL`, `DATABASE_URL=…/agent`, `MODEL_ID=eu.amazon.nova-pro-v1:0`, `AWS_REGION`), installs `services/agent-service/agent.service` (systemd, 127.0.0.1:8003) and waits for `/health`, between planner and frontend;
  - adds `AGENT_URL=http://127.0.0.1:8003` to the frontend's `.env.local`.
  - The header comment's port list gains agent-service.
- **Prerequisite done by hand, not by the deploy (done 2026-12-01 as inline policy `agropilot-agent-bedrock`):** the instance role `agropilot-registry-s3` today allows only S3 on the photos bucket. It needs `bedrock:InvokeModel` on `arn:aws:bedrock:eu-north-1:<account>:inference-profile/eu.amazon.nova-pro-v1:0` and on `arn:aws:bedrock:*::foundation-model/amazon.nova-pro-v1:0` (the profile routes to other EU regions). Without it the service starts and is healthy, and the chat answers with a 503 problem. `/health` does not call Bedrock.

### Verification (by hand, this step)
Locally first; after the role change and a deploy, the same steps on the live site.
1. Start a conversation, ask for a plot's plan, ask to adjust it +15%. The approval shows.
2. Stop agent-service. Start it again. Reload the plot page: the history and the pending Yes/No are there. Answer yes: the adjustment saves, and the sign shows the adjusted minutes.
3. "The leaves on East block are turning yellow" → the agronomist reply, no tool call, a WARNING log line.

## Left to the builder
Exact panel styling within the existing design, wording of approval descriptions, log format, pool sizes, and how the panel shows a 503.
