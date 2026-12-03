"""
The same agent rebuilt as a LangGraph state graph, with two things the other
two versions do not have: memory across turns and a human approval step
before anything is written.

Graph (one ReAct loop):

    START -> agent --(no tool call)----------------------------> END
               |  --(read tools only)--> tools -----------------> agent
               |  --(any write tool)---> approval --(approved)--> run the write -> agent
                                                  --(declined)--> tell the model -> agent

  agent     the chat model, bound to all three tools, decides what to do next
  tools     runs the read-only tools (search_documents, check_equipment_status)
  approval  pauses the graph with interrupt() and waits for a person to approve
            or decline the write (create_work_order); nothing is written until
            the graph is resumed with an approval

Memory: every turn runs on a thread_id and an InMemorySaver checkpointer keeps
the thread's messages, so a follow-up such as "and when was it last
serviced?" is read against the earlier turns. A paused write also lives in the
checkpoint, so the approval can arrive in a later request.

Everything else is shared with agent_service.py and agent_langchain.py: the
two read tools, the chat model settings, the JSON answer format and the
validate-and-retry loop. The system prompt is the shared one plus one
paragraph about the write tool. bench/agent_framework_eval.py runs all three
agents on the same 21 labeled questions; bench/langgraph_hitl_eval.py checks
the approval and memory behaviour.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import Command, interrupt

from app.core.logging_config import get_logger
from app.models.schemas import StructuredMeta
from app.services import llm_service, structured_output
from app.services.agent_langchain import TOOLS as READ_TOOLS
from app.services.agent_langchain import build_chat_model
from app.services.agent_service import _AGENT_SYSTEM_PROMPT, AgentResult, ToolCallRecord, citable_ids

logger = get_logger(__name__)

# Same cap as the other two agents (5 tool rounds); each round is an agent
# step plus a tools or approval step, plus the final answer step.
MAX_TOOL_ROUNDS = 5
RECURSION_LIMIT = 2 * MAX_TOOL_ROUNDS + 3

WRITE_TOOL = "create_work_order"

_SYSTEM_PROMPT = _AGENT_SYSTEM_PROMPT.replace(
    "You are an engineering assistant with two tools available:",
    "You are an engineering assistant with three tools available:",
) + """

You also have a third tool, create_work_order, which opens a maintenance work
order. Call it only when the user explicitly asks you to open, create, log or
raise a work order, and only with an equipment ID they gave. Never call it to
answer a question. A person must approve every work order before it is saved;
if they decline, say that nothing was created."""


# ── The write tool (mock store, like the equipment status lookup) ────────────

_WORK_ORDERS: list[dict[str, Any]] = []


def create_work_order(equipment_id: str, description: str, priority: str = "medium") -> str:
    """Open a maintenance work order for one piece of equipment. Use only when the
    user explicitly asks to create, open, log or raise a work order. priority is
    low, medium or high. A person approves it before it is saved."""
    order = {
        "work_order_id": f"WO-{len(_WORK_ORDERS) + 1:04d}",
        "equipment_id": equipment_id.strip().upper(),
        "description": description.strip(),
        "priority": priority.strip().lower() or "medium",
        "status": "open",
    }
    _WORK_ORDERS.append(order)
    return json.dumps({"source_id": f"work_order:{order['work_order_id']}", **order})


def work_orders() -> list[dict[str, Any]]:
    """Every work order saved so far (approved ones only)."""
    return list(_WORK_ORDERS)


def clear_work_orders() -> None:
    _WORK_ORDERS.clear()


TOOLS: dict[str, tuple[str, StructuredTool]] = {
    **READ_TOOLS,
    WRITE_TOOL: ("work_orders.create_work_order", StructuredTool.from_function(create_work_order)),
}


# ── Graph ────────────────────────────────────────────────────────────────────

def _run_tool(call: dict) -> tuple[str, str]:
    """Execute one tool call; returns (trace name, result text)."""
    name, tool = TOOLS.get(call["name"], (call["name"], None))
    if tool is None:
        return name, f"Unknown tool: {call['name']}"
    try:
        return name, str(tool.invoke(call["args"]))
    except Exception as exc:  # a bad argument should reach the model, not crash the turn
        return name, f"Tool error: {exc}"


def build_graph(model, checkpointer=None):
    """Compile the agent graph around a chat model already bound to TOOLS."""

    async def agent(state: MessagesState):
        reply: AIMessage = await model.ainvoke(state["messages"])
        return {"messages": [reply]}

    def route(state: MessagesState) -> str:
        last = state["messages"][-1]
        calls = getattr(last, "tool_calls", None) or []
        if not calls:
            return END
        if any(c["name"] == WRITE_TOOL for c in calls):
            return "approval"
        return "tools"

    def tools(state: MessagesState):
        out = []
        for call in state["messages"][-1].tool_calls:
            _, result = _run_tool(call)
            out.append(ToolMessage(content=result, tool_call_id=call["id"], name=call["name"]))
        return {"messages": out}

    def approval(state: MessagesState):
        out = []
        for call in state["messages"][-1].tool_calls:
            if call["name"] != WRITE_TOOL:
                _, result = _run_tool(call)
            else:
                # Pauses the graph here. The value passed to Command(resume=...)
                # comes back as `decision` when the thread is resumed.
                decision = interrupt({"tool": WRITE_TOOL, "args": dict(call["args"])})
                approved = bool(decision.get("approved")) if isinstance(decision, dict) else bool(decision)
                if approved:
                    _, result = _run_tool(call)
                else:
                    reason = decision.get("reason", "") if isinstance(decision, dict) else ""
                    result = "The user declined this work order, so nothing was created." + (
                        f" Reason: {reason}" if reason else ""
                    )
            out.append(ToolMessage(content=result, tool_call_id=call["id"], name=call["name"]))
        return {"messages": out}

    g = StateGraph(MessagesState)
    g.add_node("agent", agent)
    g.add_node("tools", tools)
    g.add_node("approval", approval)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", route, {"tools": "tools", "approval": "approval", END: END})
    g.add_edge("tools", "agent")
    g.add_edge("approval", "agent")
    return g.compile(checkpointer=checkpointer or InMemorySaver())


# ── Turns ────────────────────────────────────────────────────────────────────

@dataclass
class PendingApproval:
    thread_id: str
    tool: str
    arguments: dict[str, Any]


@dataclass
class LangGraphTurn:
    """An AgentResult plus the thread it ran on and any write waiting for approval."""
    result: AgentResult
    thread_id: str
    pending: Optional[PendingApproval] = None


class _Paused(Exception):
    def __init__(self, pending: PendingApproval):
        self.pending = pending


_graphs: dict[int, Any] = {}
_shared_checkpointer = InMemorySaver()


def _graph_for(model):
    """One compiled graph per bound model, all sharing one checkpointer (the memory)."""
    key = id(model)
    held = _graphs.get(key)
    if held is None or held[0] is not model:  # an id can be reused after garbage collection
        held = (model, build_graph(model, _shared_checkpointer))
        _graphs[key] = held
    return held[1]


def _bound(chat_model):
    model = chat_model.bind_tools([tool for _, tool in TOOLS.values()])
    fmt = structured_output.agent_response_format()
    return model.bind(extra_body={"response_format": fmt}) if fmt is not None else model


_default_model = None


def _model(chat_model):
    global _default_model
    if chat_model is not None:
        return _bound(chat_model)
    if _default_model is None:
        _default_model = _bound(build_chat_model(llm_service.resolve()))
    return _default_model


def _trace_since(messages: list[BaseMessage], start: int) -> list[ToolCallRecord]:
    """Tool calls made after message index `start` (this turn only), with their results."""
    results = {m.tool_call_id: m.content for m in messages[start:] if isinstance(m, ToolMessage)}
    trace = []
    for m in messages[start:]:
        if isinstance(m, AIMessage):
            for call in m.tool_calls or []:
                name = TOOLS.get(call["name"], (call["name"], None))[0]
                full = str(results.get(call["id"], ""))
                trace.append(ToolCallRecord(name, dict(call["args"]), full[:300], full))
    return trace


async def _drive(graph, payload, config, start: int, trace: list[ToolCallRecord]) -> str:
    """Run the graph until it ends or pauses; return the final model text."""
    await graph.ainvoke(payload, config)
    snapshot = await graph.aget_state(config)
    messages = snapshot.values["messages"]
    trace[:] = _trace_since(messages, start)
    for task in snapshot.tasks:
        for intr in task.interrupts:
            v = intr.value
            raise _Paused(PendingApproval(config["configurable"]["thread_id"], v["tool"], v["args"]))
    last = messages[-1]
    content = last.content if isinstance(last, AIMessage) else ""
    return content if isinstance(content, str) else json.dumps(content)


async def _finish(query, graph, config, first_payload, start, provider) -> LangGraphTurn:
    thread_id = config["configurable"]["thread_id"]
    trace: list[ToolCallRecord] = []
    allowed: set[str] = set()
    state = {"payload": first_payload}

    async def call(feedback):
        payload = state["payload"]
        state["payload"] = None
        if feedback:
            payload = {"messages": [HumanMessage(feedback)]}
        raw = await _drive(graph, payload, config, start, trace)
        allowed.clear()
        allowed.update(citable_ids(trace))
        return raw

    try:
        structured, meta = await structured_output.generate_async(call, allowed)
        result = AgentResult(query=query, answer=structured.answer, llm_used=True, llm_provider=provider,
                             tool_calls=list(trace), structured=structured, structured_meta=meta)
        return LangGraphTurn(result, thread_id)
    except _Paused as paused:
        p = paused.pending
        answer = f"Waiting for approval to run {p.tool} with {json.dumps(p.arguments)}."
        result = AgentResult(query=query, answer=answer, llm_used=True, llm_provider=provider,
                             tool_calls=list(trace),
                             structured_meta=StructuredMeta(mode="paused", validated=False, attempts=0))
        return LangGraphTurn(result, thread_id, pending=p)
    except Exception as exc:
        logger.warning("LangGraph agent call via %s failed: %s", provider, exc)
        result = AgentResult(query=query, answer=f"The agent's LLM call failed ({provider}): {exc}",
                             llm_used=False, llm_provider=provider, tool_calls=list(trace))
        return LangGraphTurn(result, thread_id)


async def run_turn(query: str, thread_id: Optional[str] = None, chat_model: Optional[Any] = None) -> LangGraphTurn:
    """One user turn on a thread (a new thread when thread_id is None)."""
    resolved = llm_service.resolve()
    if chat_model is None and resolved.provider == "none":
        result = AgentResult(
            query=query,
            answer="Agent orchestration needs a configured LLM backend; use POST /ask for retrieval-only mode.",
            llm_used=False, llm_provider="none",
            structured_meta=StructuredMeta(mode="offline", validated=False, attempts=0),
        )
        return LangGraphTurn(result, thread_id or "")

    graph = _graph_for(_model(chat_model))
    thread_id = thread_id or uuid.uuid4().hex
    config = {"configurable": {"thread_id": thread_id}, "recursion_limit": RECURSION_LIMIT}
    snapshot = await graph.aget_state(config)
    history = snapshot.values.get("messages", []) if snapshot.values else []
    payload = {"messages": ([] if history else [SystemMessage(_SYSTEM_PROMPT)]) + [HumanMessage(query)]}
    start = len(history)
    provider = resolved.provider if chat_model is None else "test"
    return await _finish(query, graph, config, payload, start, provider)


async def resume(thread_id: str, approved: bool, reason: str = "",
                 chat_model: Optional[Any] = None) -> LangGraphTurn:
    """Answer a paused write on `thread_id` and let the turn finish."""
    resolved = llm_service.resolve()
    graph = _graph_for(_model(chat_model))
    config = {"configurable": {"thread_id": thread_id}, "recursion_limit": RECURSION_LIMIT}
    snapshot = await graph.aget_state(config)
    messages = snapshot.values.get("messages", [])
    # The turn started at the last human message before the pause.
    start = max(i for i, m in enumerate(messages) if isinstance(m, HumanMessage))
    query = messages[start].content
    provider = resolved.provider if chat_model is None else "test"
    return await _finish(query, graph, config, Command(resume={"approved": approved, "reason": reason}),
                         start, provider)


async def run_agent(query: str, chat_model: Optional[Any] = None) -> AgentResult:
    """A single fresh-thread turn, the same signature as the other two agents.

    If the model tries to write, the turn stops at the approval step and the
    write is not run (the eval counts the attempted call)."""
    return (await run_turn(query, None, chat_model)).result
