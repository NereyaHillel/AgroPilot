import logging
import re
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Any
from uuid import UUID

import boto3
from botocore.config import Config
from fastapi import Depends, FastAPI, Header, Request
from langfuse import Langfuse, propagate_attributes
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command

import store
from clients import Upstream
from config import Settings
from errors import (
    ApprovalPending,
    ConversationBusy,
    NoPendingApproval,
    NotFoundProblem,
    register_error_handlers,
)
from graph import build_graph
from schemas import (
    Adjustment,
    ApprovalIn,
    ChatMessage,
    Conversation,
    ConversationCreated,
    MessageIn,
    PendingCall,
)

logging.basicConfig(level=logging.INFO)

# Nova writes its reasoning in <thinking> tags. The checkpoint keeps it; the grower never sees it.
THINKING = re.compile(r"<thinking>.*?</thinking>", re.DOTALL)
# Nova sometimes wraps its answer in <response> tags. The grower sees the answer, not the tags.
RESPONSE_TAGS = re.compile(r"</?response>")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Read settings once, so a missing variable stops startup instead of failing every request.
    settings = Settings()
    pool = store.open_pool(settings.database_url)
    store.create_tables(pool)
    checkpointer = PostgresSaver(pool)
    checkpointer.setup()
    upstream = Upstream(settings.registry_url, settings.planner_url, settings.upstream_timeout_seconds)
    bedrock = boto3.client(
        "bedrock-runtime",
        region_name=settings.aws_region,
        config=Config(read_timeout=60, retries={"max_attempts": 2}),
    )
    langfuse = Langfuse(
        public_key=settings.langfuse_public_key,
        secret_key=settings.langfuse_secret_key,
        base_url=settings.langfuse_base_url,
        environment=settings.langfuse_tracing_environment,
        tracing_enabled=bool(settings.langfuse_public_key and settings.langfuse_secret_key),
    )
    app.state.pool = pool
    app.state.upstream = upstream
    app.state.langfuse = langfuse
    app.state.graph = build_graph(upstream, pool, bedrock, settings.model_id, checkpointer, langfuse)
    yield
    langfuse.shutdown()  # sends the traces still buffered
    upstream.close()
    pool.close()


app = FastAPI(title="AgroPilot agent-service", version="0.1.0", lifespan=lifespan)
register_error_handlers(app)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


# ============================ Dependencies ============================

def farm_id(x_farm_id: Annotated[UUID, Header()]) -> UUID:
    """The grower's farm. Missing or not a UUID is a 422."""
    return x_farm_id


FarmId = Annotated[UUID, Depends(farm_id)]


def conversation_id(request: Request, conversation_id: UUID, farm: FarmId) -> UUID:
    """The conversation, only if it belongs to the farm in the header."""
    if store.conversation_farm(request.app.state.pool, conversation_id) != farm:
        raise NotFoundProblem(f"Conversation {conversation_id} not found")
    return conversation_id


ConversationId = Annotated[UUID, Depends(conversation_id)]


# One run at a time per conversation: two tabs answering the same Yes/No, or two messages at
# once, would both resume the same checkpoint. One uvicorn process serves the service, so an
# in-process lock is enough. Locks are tiny and kept for the life of the process.
_locks: dict[UUID, threading.Lock] = {}
_locks_guard = threading.Lock()


@contextmanager
def _one_at_a_time(conversation: UUID) -> Iterator[None]:
    with _locks_guard:
        lock = _locks.setdefault(conversation, threading.Lock())
    if not lock.acquire(blocking=False):
        raise ConversationBusy("The assistant is still answering in this conversation")
    try:
        yield
    finally:
        lock.release()


@contextmanager
def _trace_turn(langfuse: Langfuse, name: str, conversation: UUID, farm: UUID, input: Any) -> Iterator[Any]:
    """One Langfuse trace per turn; the conversation is the session, the farm is the user."""
    with langfuse.start_as_current_observation(as_type="agent", name=name, input=input) as turn:
        with propagate_attributes(session_id=str(conversation), user_id=str(farm)):
            yield turn


def _trace_output(turn: Any, view: Conversation) -> None:
    """The trace's output is what the grower sees: the approval asked for, or the agent's last reply."""
    if view.pending_approval:
        turn.update(output={"pending_approval": [call.model_dump() for call in view.pending_approval]})
    elif view.messages and view.messages[-1].role == "agent":
        turn.update(output=view.messages[-1].text)


def _config(conversation: UUID) -> dict[str, Any]:
    return {"configurable": {"thread_id": str(conversation)}}


def _pending(graph: Any, conversation: UUID) -> list[dict] | None:
    snapshot = graph.get_state(_config(conversation))
    return snapshot.interrupts[0].value if snapshot.interrupts else None


def _view(graph: Any, conversation: UUID) -> Conversation:
    """What the grower sees: the text of each message, and a pending approval if any."""
    snapshot = graph.get_state(_config(conversation))
    messages = []
    for message in snapshot.values.get("messages", []):
        role = "grower" if message["role"] == "user" else "agent"
        for block in message["content"]:
            text = RESPONSE_TAGS.sub("", THINKING.sub("", block.get("text", ""))).strip()
            if text:
                messages.append(ChatMessage(role=role, text=text))
    pending = snapshot.interrupts[0].value if snapshot.interrupts else None
    return Conversation(
        id=str(conversation),
        messages=messages,
        pending_approval=[PendingCall(**call) for call in pending] if pending else None,
    )


# ============================ Routes ============================

@app.post("/v1/conversations", status_code=201, response_model=ConversationCreated)
def create_conversation(request: Request, farm: FarmId) -> ConversationCreated:
    if not request.app.state.upstream.farm_exists(str(farm)):
        raise NotFoundProblem(f"Farm {farm} not found")
    return ConversationCreated(id=str(store.create_conversation(request.app.state.pool, farm)))


@app.get("/v1/conversations/{conversation_id}", response_model=Conversation)
def get_conversation(request: Request, conversation: ConversationId) -> Conversation:
    return _view(request.app.state.graph, conversation)


@app.post("/v1/conversations/{conversation_id}/messages", response_model=Conversation)
def send_message(
    request: Request, conversation: ConversationId, farm: FarmId, body: MessageIn
) -> Conversation:
    graph = request.app.state.graph
    with _one_at_a_time(conversation):
        if _pending(graph, conversation):
            raise ApprovalPending("Answer the pending approval first")
        with _trace_turn(request.app.state.langfuse, "chat-message", conversation, farm, body.text) as turn:
            turn.update(metadata={"soil_state": body.soil_state})
            graph.invoke(
                {
                    "messages": [{"role": "user", "content": [{"text": body.text}]}],
                    "farm_id": str(farm),
                    "soil_state": body.soil_state,
                },
                _config(conversation),
            )
            view = _view(graph, conversation)
            _trace_output(turn, view)
        return view


@app.post("/v1/conversations/{conversation_id}/approval", response_model=Conversation)
def answer_approval(
    request: Request, conversation: ConversationId, farm: FarmId, body: ApprovalIn
) -> Conversation:
    graph = request.app.state.graph
    with _one_at_a_time(conversation):
        pending = _pending(graph, conversation)
        if not pending:
            raise NoPendingApproval("Nothing is waiting for approval")
        with _trace_turn(
            request.app.state.langfuse, "chat-approval", conversation, farm, {"answer": body.answer}
        ) as turn:
            turn.update(metadata={"approval_for": pending})
            graph.invoke(Command(resume=body.answer), _config(conversation))
            view = _view(graph, conversation)
            _trace_output(turn, view)
        return view


@app.get("/v1/plots/{plot_id}/adjustment", response_model=Adjustment)
def get_adjustment(request: Request, plot_id: UUID, farm: FarmId) -> Adjustment:
    plot = request.app.state.upstream.plot(str(plot_id))
    if plot is None or plot["farm_id"] != str(farm):
        raise NotFoundProblem(f"Plot {plot_id} not found")
    return Adjustment(plot_id=str(plot_id), percent=store.get_adjustment(request.app.state.pool, str(plot_id)))
