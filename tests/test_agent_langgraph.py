"""Offline tests for the LangGraph agent: a scripted fake model stands in for the LLM."""
import asyncio
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.services import agent_langgraph as lg


class ScriptedModel:
    """Returns the scripted replies in order and records what it was sent."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []
        self.bound = {}

    def bind_tools(self, tools):
        self.bound["tools"] = [t.name for t in tools]
        return self

    def bind(self, **kwargs):
        self.bound.update(kwargs)
        return self

    async def ainvoke(self, messages):
        self.seen.append(list(messages))
        return self.replies.pop(0)


def answer(text, ids=(), confidence=0.9):
    return AIMessage(content=json.dumps({
        "answer": text, "cited_chunk_ids": list(ids), "confidence": confidence, "needs_human_review": False,
    }))


def tool_call(name, args, call_id="c1"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _clean_store():
    lg.clear_work_orders()
    yield
    lg.clear_work_orders()


def test_binds_all_three_tools_and_the_shared_response_format():
    model = ScriptedModel([answer("Which pump do you mean?")])
    run(lg.run_turn("Is the pump okay?", chat_model=model))
    assert model.bound["tools"] == ["search_documents", "check_equipment_status", "create_work_order"]
    assert model.bound["extra_body"]["response_format"]["type"] == "json_schema"


def test_system_prompt_names_three_tools_and_the_approval_rule():
    model = ScriptedModel([answer("Which pump do you mean?")])
    run(lg.run_turn("Is the pump okay?", chat_model=model))
    system = model.seen[0][0]
    assert isinstance(system, SystemMessage)
    assert "three tools" in system.content and "must approve every work order" in system.content


def test_read_tool_runs_without_approval_and_is_citable():
    model = ScriptedModel([
        tool_call("check_equipment_status", {"equipment_id": "scu-400"}),
        answer("SCU-400 is in fault with FAULT-T02.", ids=["equipment:SCU-400"]),
    ])
    turn = run(lg.run_turn("What is SCU-400 doing?", chat_model=model))
    assert turn.pending is None
    assert [tc.tool for tc in turn.result.tool_calls] == ["equipment.check_equipment_status"]
    assert turn.result.structured.cited_chunk_ids == ["equipment:SCU-400"]
    assert turn.result.structured_meta.validated


def test_write_pauses_before_anything_is_saved():
    model = ScriptedModel([
        tool_call(lg.WRITE_TOOL, {"equipment_id": "PUMP-01", "description": "Replace seal", "priority": "high"}),
    ])
    turn = run(lg.run_turn("Open a high priority work order to replace the seal on PUMP-01", chat_model=model))
    assert turn.pending is not None
    assert turn.pending.tool == lg.WRITE_TOOL and turn.pending.arguments["equipment_id"] == "PUMP-01"
    assert lg.work_orders() == []  # paused: nothing written yet
    assert "Waiting for approval" in turn.result.answer


def test_approved_write_is_saved_and_cited():
    model = ScriptedModel([
        tool_call(lg.WRITE_TOOL, {"equipment_id": "pump-01", "description": "Replace seal", "priority": "High"}),
        answer("Created WO-0001 for PUMP-01.", ids=["work_order:WO-0001"]),
    ])
    first = run(lg.run_turn("Open a work order to replace the seal on PUMP-01", chat_model=model))
    done = run(lg.resume(first.thread_id, approved=True, chat_model=model))
    assert done.pending is None
    assert lg.work_orders() == [{"work_order_id": "WO-0001", "equipment_id": "PUMP-01",
                                 "description": "Replace seal", "priority": "high", "status": "open"}]
    assert done.result.structured.cited_chunk_ids == ["work_order:WO-0001"]


def test_declined_write_saves_nothing_and_tells_the_model():
    model = ScriptedModel([
        tool_call(lg.WRITE_TOOL, {"equipment_id": "HX-9000", "description": "Inspect", "priority": "low"}),
        answer("No work order was created."),
    ])
    first = run(lg.run_turn("Log a work order to inspect HX-9000", chat_model=model))
    done = run(lg.resume(first.thread_id, approved=False, reason="not needed", chat_model=model))
    assert lg.work_orders() == []
    declined = [m for m in model.seen[-1] if isinstance(m, ToolMessage)][-1]
    assert "declined" in declined.content and "not needed" in declined.content
    assert done.result.answer == "No work order was created."


def test_memory_carries_earlier_turns_into_a_follow_up():
    model = ScriptedModel([
        tool_call("check_equipment_status", {"equipment_id": "PUMP-01"}),
        answer("PUMP-01 has WARN-T01 active.", ids=["equipment:PUMP-01"]),
        answer("It was last serviced on 2024-03-01."),
    ])
    first = run(lg.run_turn("What is PUMP-01's status?", chat_model=model))
    run(lg.run_turn("And when was it last serviced?", thread_id=first.thread_id, chat_model=model))
    sent = model.seen[-1]
    humans = [m.content for m in sent if isinstance(m, HumanMessage)]
    assert humans == ["What is PUMP-01's status?", "And when was it last serviced?"]
    assert sum(isinstance(m, SystemMessage) for m in sent) == 1  # prompt is added once per thread


def test_follow_up_trace_only_holds_this_turns_tool_calls():
    model = ScriptedModel([
        tool_call("check_equipment_status", {"equipment_id": "PUMP-01"}),
        answer("PUMP-01 has WARN-T01 active.", ids=["equipment:PUMP-01"]),
        answer("Nothing else to add."),
    ])
    first = run(lg.run_turn("What is PUMP-01's status?", chat_model=model))
    second = run(lg.run_turn("Thanks, anything else?", thread_id=first.thread_id, chat_model=model))
    assert second.result.tool_calls == []


def test_separate_threads_do_not_share_memory():
    model = ScriptedModel([answer("Hello."), answer("Hi.")])
    run(lg.run_turn("first thread", chat_model=model))
    run(lg.run_turn("second thread", chat_model=model))
    humans = [m.content for m in model.seen[-1] if isinstance(m, HumanMessage)]
    assert humans == ["second thread"]


def test_invalid_json_gets_the_shared_retry_on_the_same_thread():
    model = ScriptedModel([AIMessage(content="not json"), answer("Fixed.")])
    turn = run(lg.run_turn("Explain FAULT-S04", chat_model=model))
    assert turn.result.structured_meta.validated and turn.result.structured_meta.attempts == 2
    assert turn.result.answer == "Fixed."


def test_unknown_tool_and_bad_arguments_reach_the_model_not_crash():
    model = ScriptedModel([
        tool_call("delete_everything", {}, "c1"),
        answer("I can't do that."),
    ])
    turn = run(lg.run_turn("Delete everything", chat_model=model))
    tool_msgs = [m for m in model.seen[-1] if isinstance(m, ToolMessage)]
    assert tool_msgs[0].content.startswith("Unknown tool")
    assert turn.result.answer == "I can't do that."


def test_run_agent_matches_the_other_agents_signature():
    model = ScriptedModel([answer("Which machine?")])
    result = run(lg.run_agent("Can you check the status of the machine?", chat_model=model))
    assert result.answer == "Which machine?" and result.tool_calls == []


def test_prompt_json_mode_leaves_out_response_format(monkeypatch):
    from app.core.config import settings
    from app.services import agent_langchain

    monkeypatch.setattr(settings, "AGENT_JSON_MODE", "prompt")
    model = ScriptedModel([answer("Which pump do you mean?")])
    run(lg.run_turn("Is the pump okay?", chat_model=model))
    assert "extra_body" not in model.bound

    lc_model = ScriptedModel([answer("Which pump do you mean?")])
    asyncio.run(agent_langchain.run_agent("Is the pump okay?", chat_model=lc_model))
    assert "extra_body" not in lc_model.bound
