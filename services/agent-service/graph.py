"""The grower's assistant: the course graph, wired to AgroPilot's services and database.

START -> load_farm -> triage -> escalate -> END
                             -> agent -> END
                                      -> tools -> agent
                                      -> approval -> tools -> agent

The model is free only inside the agent <-> tools loop. Triage, escalation and approval
are decided by code and edges.
"""

import logging
import math
import operator
from typing import Annotated, Any, TypedDict

from botocore.exceptions import BotoCoreError, ClientError
from langfuse import Langfuse
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from psycopg_pool import ConnectionPool

import store
from clients import ToolError, Upstream
from errors import UpstreamUnavailable

logger = logging.getLogger("agent")

PLAN_DAYS = 3
SOIL_STATES = ("dry", "half", "wet")
MAX_ADJUSTMENT_PERCENT = 30


# ============================ Prompts ============================

SYSTEM_PROMPT = """You are the AgroPilot field assistant. Growers read you on a phone, in the field.
- How much to water comes only from get_plan. Never estimate or change it yourself.
- If get_plan says the soil state is unknown, ask the grower how wet the soil was yesterday: dry, half or wet.
  Then call get_plan again with their answer as soil_state.
- Call change_emitter only when the grower says the hardware in the field changed.
- When the grower wants a plot to get more or less water from now on (not just today),
  save it with adjust_plan. get_plan already includes saved adjustments.
- At most 5 short lines.

The farm's plots:
{plots}"""

TRIAGE_PROMPT = """Classify the grower's message.
- agronomist: the grower describes the plants (colour, wilting, spots, pests),
  or equipment failed (burst line, pump down, clogged emitters),
  or wants to water far from the plan (double, or skip more than one day).
- agent: anything else, including watering up to 30% more or less than the plan.
urgent: plants are wilting, or a block has had no water for more than a day."""

CLASSIFY = {"toolSpec": {
    "name": "classify",
    "description": "Classify the grower's message.",
    "inputSchema": {"json": {
        "type": "object",
        "properties": {
            "route": {"type": "string", "enum": ["agent", "agronomist"]},
            "urgency": {"type": "string", "enum": ["urgent", "normal"]},
            "reason": {"type": "string"},
        },
        "required": ["route", "urgency", "reason"],
    }},
}}

TOOLS = [
    {"toolSpec": {
        "name": "get_plan",
        "description": "The irrigation plan of a plot for the next 3 days: run_minutes and litres per day.",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "plot_id": {"type": "string"},
                "soil_state": {"type": "string", "enum": ["dry", "half", "wet"],
                               "description": "How wet the soil was yesterday, as the grower said. Only when asked."},
            },
            "required": ["plot_id"],
        }},
    }},
    {"toolSpec": {
        "name": "change_emitter",
        "description": "Change the emitter of a plot in the registry. This changes every future plan.",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"plot_id": {"type": "string"}, "emitter_id": {"type": "string"}},
            "required": ["plot_id", "emitter_id"],
        }},
    }},
    {"toolSpec": {
        "name": "adjust_plan",
        "description": "Water a plot more or less than the plan, from now on. 0 removes the adjustment.",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "plot_id": {"type": "string"},
                "percent": {"type": "number", "description": "15 for 15% more, -10 for 10% less"},
            },
            "required": ["plot_id", "percent"],
        }},
    }},
]

RISKY = {"change_emitter", "adjust_plan"}  # needs the grower's yes


# ============================ State ============================

class State(TypedDict):
    messages: Annotated[list, operator.add]  # the conversation, in Bedrock Converse format
    farm_id: str                             # from X-Farm-Id
    soil_state: str | None                   # dry, half or wet, from the plot page; None if not chosen
    plots: list                              # the farm's plots, from load_farm
    approved: bool                           # did the grower confirm? from approval
    route: str                               # "agent" or "agronomist", from triage
    urgency: str                             # "urgent" or "normal", from triage
    reason: str                              # why, from triage


# ============================ Helpers ============================

def merge_roles(messages: list[dict]) -> list[dict]:
    """Join consecutive messages of the same role. Bedrock requires alternating roles, and a
    turn that failed half-way leaves the grower's next message right after another user one."""
    merged: list[dict] = []
    for message in messages:
        if merged and merged[-1]["role"] == message["role"]:
            merged[-1] = {"role": message["role"],
                          "content": merged[-1]["content"] + message["content"]}
        else:
            merged.append(message)
    return merged


def round_half_up(value: float) -> int:
    """As the plot page rounds (JavaScript's Math.round), so the chat and the sign agree.
    Python's round() rounds halves to even: 10.5 would be 10 here and 11 on the sign."""
    return math.floor(value + 0.5)


def tool_calls(message: dict) -> list[dict]:
    return [block["toolUse"] for block in message["content"] if "toolUse" in block]


# ============================ Graph ============================

def build_graph(
    upstream: Upstream, pool: ConnectionPool, bedrock: Any, model_id: str, checkpointer: Any, langfuse: Langfuse
):
    def converse(name: str, system: list[dict], messages: list[dict], **kwargs: Any) -> dict:
        # One generation per model call, so each step of the agent loop shows its own input,
        # thinking, tool calls and tokens.
        with langfuse.start_as_current_observation(
            as_type="generation",
            name=name,
            model=model_id,
            input=[{"role": "system", "content": system}, *messages],
            metadata={"toolConfig": kwargs.get("toolConfig")},
        ) as generation:
            try:
                response = bedrock.converse(modelId=model_id, system=system, messages=messages, **kwargs)
            except (BotoCoreError, ClientError) as error:
                logger.error("bedrock call failed: %s", error)
                generation.update(level="ERROR", status_message=str(error))
                raise UpstreamUnavailable("Bedrock", "did not answer") from None
            usage = response["usage"]
            generation.update(
                output=response["output"]["message"],
                usage_details={"input": usage["inputTokens"], "output": usage["outputTokens"]},
                metadata={"stopReason": response["stopReason"], "latencyMs": response["metrics"]["latencyMs"]},
            )
            return response

    # ---- tools ----

    def get_plan(state: State, plot_id: str, soil_state: str | None = None) -> dict:
        # The page's choice wins; the grower's answer in chat is used when the page has none.
        soil = state.get("soil_state") or soil_state
        if soil not in SOIL_STATES:
            return {"error": "Soil state unknown. Ask the grower how wet the soil was yesterday (dry, half or wet)."}
        plan = upstream.plan(plot_id, soil, PLAN_DAYS)
        percent = store.get_adjustment(pool, plot_id)
        factor = 1 + percent / 100
        for day in plan["days"]:
            day["run_minutes"] = round_half_up(day["run_minutes"] * factor)
            day["litres"] = round_half_up(day["litres"] * factor)
        plan["adjustment_percent"] = percent
        # Say which soil state the plan used: without it the model sometimes assumes it is
        # unknown and asks the grower again.
        plan["soil_state"] = soil
        return plan

    def change_emitter(state: State, plot_id: str, emitter_id: str) -> dict:
        return upstream.patch_plot(plot_id, {"emitter_id": emitter_id})

    def adjust_plan(state: State, plot_id: str, percent: float) -> dict:
        if isinstance(percent, bool) or not isinstance(percent, (int, float)):
            return {"error": "percent must be a number."}
        if abs(percent) > MAX_ADJUSTMENT_PERCENT:
            return {"error": "More than 30% needs an agronomist."}
        store.set_adjustment(pool, plot_id, state["farm_id"], percent)
        return {"saved": True}

    functions = {"get_plan": get_plan, "change_emitter": change_emitter, "adjust_plan": adjust_plan}

    # ---- nodes ----

    def load_farm(state: State) -> dict:
        return {"plots": upstream.farm_plots(state["farm_id"])}

    def triage(state: State) -> dict:
        response = converse(
            "classify-message",
            system=[{"text": TRIAGE_PROMPT}],
            messages=[state["messages"][-1]],  # only the new message
            toolConfig={"tools": [CLASSIFY], "toolChoice": {"tool": {"name": "classify"}}},
        )
        return tool_calls(response["output"]["message"])[0]["input"]  # {route, urgency, reason}

    def escalate(state: State) -> dict:
        logger.warning("escalation farm=%s urgency=%s reason=%s",
                       state["farm_id"], state["urgency"], state["reason"])
        when = "within 2 hours" if state["urgency"] == "urgent" else "on the next working day"
        reply = f"I've passed this to our agronomist. They will call you {when}."
        return {"messages": [{"role": "assistant", "content": [{"text": reply}]}]}

    def agent(state: State) -> dict:
        plots = [{key: p[key] for key in ("id", "name", "crop_id", "emitter_id")} for p in state["plots"]]
        response = converse(
            "generate-response",
            system=[{"text": SYSTEM_PROMPT.format(plots=plots)}],
            messages=merge_roles(state["messages"]),
            toolConfig={"tools": TOOLS},
        )
        return {"messages": [response["output"]["message"]]}

    def approval(state: State) -> dict:
        risky = [{"name": c["name"], "input": c["input"]}
                 for c in tool_calls(state["messages"][-1]) if c["name"] in RISKY]
        answer = interrupt(risky)  # pause until the grower answers
        return {"approved": answer == "yes"}

    def tools(state: State) -> dict:
        farm_plots = {p["id"] for p in state["plots"]}
        results = []
        for call in tool_calls(state["messages"][-1]):
            logger.info("tool %s %s", call["name"], call["input"])
            with langfuse.start_as_current_observation(
                as_type="tool",
                name=call["name"],
                input=call["input"],
                metadata={"toolUseId": call["toolUseId"], "approved": bool(state.get("approved"))},
            ) as observation:
                if call["input"].get("plot_id") not in farm_plots:
                    output = {"error": "This plot is not on the grower's farm."}
                elif call["name"] in RISKY and not state.get("approved"):
                    output = {"error": "The grower did not confirm. Do not try again."}
                elif call["name"] not in functions:
                    output = {"error": f"Unknown tool {call['name']}."}
                else:
                    try:
                        output = functions[call["name"]](state, **call["input"])
                    except ToolError as error:
                        output = {"error": str(error)}
                    except TypeError:  # the model sent arguments the tool does not take
                        output = {"error": "Wrong arguments for this tool."}
                    except Exception:
                        # Every toolUse must get a toolResult, or Bedrock rejects the conversation
                        # from then on.
                        logger.exception("tool %s failed", call["name"])
                        output = {"error": "This did not work because of a system error, so it may not have been saved. Tell the grower to try again later."}
                observation.update(
                    output=output,
                    level="WARNING" if "error" in output else None,
                    status_message=output.get("error"),
                )
            results.append({"toolResult": {"toolUseId": call["toolUseId"], "content": [{"json": output}]}})
        # approved is per approval: reset so it never carries into a later turn.
        return {"messages": [{"role": "user", "content": results}], "approved": False}

    # ---- edges ----

    def after_triage(state: State) -> str:
        return "escalate" if state["route"] == "agronomist" else "agent"

    def after_agent(state: State) -> str:
        calls = tool_calls(state["messages"][-1])
        if not calls:
            return END
        if any(c["name"] in RISKY for c in calls):
            return "approval"
        return "tools"

    builder = StateGraph(State)
    builder.add_node(load_farm)
    builder.add_node(triage)
    builder.add_node(escalate)
    builder.add_node(agent)
    builder.add_node(approval)
    builder.add_node(tools)

    builder.add_edge(START, "load_farm")
    builder.add_edge("load_farm", "triage")
    builder.add_conditional_edges("triage", after_triage, ["escalate", "agent"])
    builder.add_edge("escalate", END)
    builder.add_conditional_edges("agent", after_agent, ["approval", "tools", END])
    builder.add_edge("approval", "tools")
    builder.add_edge("tools", "agent")

    return builder.compile(checkpointer=checkpointer)
