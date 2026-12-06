from typing import Any, Literal

from pydantic import BaseModel, Field

SoilState = Literal["dry", "half", "wet"]


class _Request(BaseModel):
    model_config = {"extra": "forbid"}


class MessageIn(_Request):
    text: str = Field(min_length=1, max_length=2000)
    soil_state: SoilState | None = None


class ApprovalIn(_Request):
    answer: Literal["yes", "no"]


class ConversationCreated(BaseModel):
    id: str


class ChatMessage(BaseModel):
    role: Literal["grower", "agent"]
    text: str


class PendingCall(BaseModel):
    name: str
    input: dict[str, Any]


class Conversation(BaseModel):
    id: str
    messages: list[ChatMessage]
    pending_approval: list[PendingCall] | None


class Adjustment(BaseModel):
    plot_id: str
    percent: float
