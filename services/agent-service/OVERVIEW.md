# agent-service: overview

Port **8003**. The grower's chat assistant: a LangGraph graph whose model (Bedrock Nova Pro) is free only inside the agent ⇄ tools loop. What happens first, who gets an agronomist and what needs the grower's yes are decided by code and edges.

## Responsibilities

- Hold conversations per farm and answer each grower message.
- Send plant and equipment problems to an agronomist (logged), never to a tool.
- Pause for the grower's yes before any write: `change_emitter` (registry PATCH) and `adjust_plan` (this service's table).
- Keep conversations and adjustments across restarts (PostgreSQL).
- Tell the frontend a plot's adjustment, so the plot page shows the same numbers as the chat.

## Tech stack

Python, FastAPI, LangGraph, `langgraph-checkpoint-postgres` (sync `PostgresSaver`), psycopg 3 with a connection pool, boto3 (Bedrock Converse), `httpx`, `pydantic-settings`, `uv`.

## Code layout

| File | Role |
|---|---|
| `main.py` | Startup (settings, pool, tables, checkpointer, graph), routes, the grower's view of a conversation |
| `config.py` | `Settings`; all but the timeout required |
| `graph.py` | Prompts, tools, state, nodes and edges (the course graph) |
| `clients.py` | Registry and planner calls. API needs fail as 503; tool calls fail as `ToolError`, which becomes the tool's result |
| `store.py` | Pool, `conversations` and `plan_adjustments` tables |
| `schemas.py` | Request and response models |
| `errors.py` | Problem responses (planner-service's, plus the two 409s) |
| `docker-compose.yml` | Local PostgreSQL |
| `agent.service` | systemd unit for EC2 |

## The graph

```
START → load_farm → triage → escalate → END
                           → agent → END
                                   → tools → agent
                                   → approval (interrupt) → tools → agent
```

- `load_farm` reads the farm's plots every turn.
- `triage` is a forced `classify` tool call: `{route, urgency, reason}`.
- `escalate` is plain code with a fixed reply.
- `approval` calls `interrupt()` with the pending calls. The checkpoint holds the paused graph in PostgreSQL, and `Command(resume="yes"|"no")` continues it, even after a restart.
- `tools` refuses plots outside the farm, risky calls without a yes, and turns tool failures into `{"error": …}` for the model.
- `get_plan` asks the planner for 3 days with the page's soil state and scales `run_minutes` and `litres` by the saved adjustment. With no soil state it tells the model to ask the grower.
- Bedrock needs alternating roles. After a failed turn the next grower message follows another user message, so `merge_roles` joins them before each call.

## Request flow

The browser → a Next.js route handler (adds `X-Farm-Id`) → this service → registry, planner, Bedrock. The plot page also reads `GET /v1/plots/{id}/adjustment` on the server, and shows the unadjusted plan with a note if this service is down.

## Assumptions and open decisions

See the README. Design and decisions: [the spec](../../docs/superpowers/specs/2026-12-01-agent-service-design.md).
