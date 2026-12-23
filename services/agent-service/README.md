# agent-service

The grower's chat assistant. A LangGraph agent on Amazon Bedrock (Nova Pro) that answers questions about the farm's plots, hands plant and equipment problems to an agronomist, and changes things only after the grower says yes. Conversations, including one waiting for a yes, and plan adjustments are kept in PostgreSQL, so they survive a restart.

Port **8003**. Design: [docs/superpowers/specs/2026-12-01-agent-service-design.md](../../docs/superpowers/specs/2026-12-01-agent-service-design.md).

## Run

Needs Docker (for the local database), registry-service and planner-service running, and AWS credentials that may call Bedrock (your AWS profile locally, the instance role on EC2).

```bash
cd services/agent-service
docker compose up -d --wait      # local PostgreSQL with the agent database on :55433
cp .env.example .env             # first time only
uv sync
uv run uvicorn main:app --host 127.0.0.1 --port 8003
```

The tables are created at startup: the checkpointer's own, `conversations` and `plan_adjustments`. `docker compose down` keeps the data; `docker compose down -v` wipes it.

## Settings (`.env`)

| Variable | Required | What |
| --- | --- | --- |
| `REGISTRY_URL` | yes | registry-service base URL |
| `PLANNER_URL` | yes | planner-service base URL |
| `DATABASE_URL` | yes | the `agent` database, `postgresql://user:password@host:port/agent` |
| `MODEL_ID` | yes | Bedrock model. In eu-north-1 use `eu.amazon.nova-pro-v1:0`: Nova Pro is only callable there through the EU inference profile |
| `AWS_REGION` | yes | Bedrock region |
| `UPSTREAM_TIMEOUT_SECONDS` | no (10) | timeout of each registry or planner call |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | no | Langfuse project keys. Tracing is off unless both are set |
| `LANGFUSE_BASE_URL` | no (`https://cloud.langfuse.com`) | Langfuse host: EU cloud, `https://us.cloud.langfuse.com`, or self-hosted |
| `LANGFUSE_TRACING_ENVIRONMENT` | no (`development`) | `development`, `staging` or `production`, so test traces stay out of production views |

## API

Every `/v1` route needs `X-Farm-Id: <farm uuid>` (missing or not a UUID: 422). The frontend sets it; nothing checks that the caller owns the farm.

| Method and path | Body | Answer |
| --- | --- | --- |
| `POST /v1/conversations` | | `201 {"id"}`. 404 if the farm is not in the registry |
| `GET /v1/conversations/{id}` | | `Conversation` |
| `POST /v1/conversations/{id}/messages` | `{"text": 1..2000 chars, "soil_state": "dry"\|"half"\|"wet"\|null}` | `Conversation` after the agent answered. 409 `APPROVAL_PENDING` while a yes/no is waiting, 409 `CONVERSATION_BUSY` while another request on it runs |
| `POST /v1/conversations/{id}/approval` | `{"answer": "yes"\|"no"}` | `Conversation`. 409 `NO_PENDING_APPROVAL` if nothing waits |
| `GET /v1/plots/{plot_id}/adjustment` | | `{"plot_id", "percent"}`, 0 when none |
| `GET /health` | | `{"status": "ok"}`. Touches neither the database nor Bedrock |

`Conversation` is `{"id", "messages": [{"role": "grower"|"agent", "text"}], "pending_approval": [{"name", "input"}] | null}`. Tool calls and results are not shown, and neither is the model's `<thinking>` text.

A conversation or plot of another farm is a 404. When Bedrock, or the registry for the farm's plots, does not answer: 503 `UPSTREAM_UNAVAILABLE` with `Retry-After`. The grower's message is kept, and the next message carries on.

### Errors

RFC 9457 `application/problem+json` with a stable `code`: `VALIDATION` (422), `NOT_FOUND` (404), `APPROVAL_PENDING`, `NO_PENDING_APPROVAL` and `CONVERSATION_BUSY` (409), `UPSTREAM_UNAVAILABLE` (503), `INTERNAL` (500).

## Check that conversations survive a restart

1. Start a conversation and ask "Give East block 15% more water from now on". The answer has `pending_approval` with `adjust_plan`.
2. Stop the service (Ctrl-C) and start it again.
3. `GET` the conversation: the same messages and the same `pending_approval`.
4. Answer `yes`: the adjustment is saved, and `GET /v1/plots/{id}/adjustment` shows 15.

## Assumptions to know about

- The farm id is trusted as sent. There is no authentication.
- Escalations to the agronomist are only logged (WARNING, logger `agent`). There is no case system yet.
- Adjustments are limited to ±30%. The limit is checked when the tool runs, after the grower's yes, as in the course graph; the database also enforces it.
- One request at a time per conversation, with an in-process lock: run agent-service as a single process (one uvicorn worker), as `agent.service` does.
- No automated tests yet.
