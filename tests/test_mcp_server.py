"""The MCP server, exercised through a real MCP client session (in-memory transport)."""
import asyncio
import json
from pathlib import Path

from mcp.shared.memory import create_connected_server_and_client_session

from app.mcp_server import mcp
from app.services import ingest_service

SAMPLE = Path(__file__).resolve().parent.parent / "data" / "sample_docs" / "manual.txt"


def test_mcp_client_can_list_and_call_both_tools():
    ingest_service.ingest_file(str(SAMPLE), original_filename="manual.txt")

    async def run():
        async with create_connected_server_and_client_session(mcp) as session:
            tools = await session.list_tools()
            status = await session.call_tool("check_equipment_status", {"equipment_id": "SCU-400"})
            search = await session.call_tool("search_documents", {"query": "maximum operating pressure", "top_k": 2})
            return tools, status, search

    tools, status, search = asyncio.run(run())

    assert {t.name for t in tools.tools} == {"search_documents", "check_equipment_status"}

    record = json.loads(status.content[0].text)
    assert record["status"] == "fault" and record["current_fault_codes"] == ["FAULT-T02"]

    assert not search.isError
    assert search.content[0].text.count("[chunk_id: manual") == 2


# --- auth: tokens and per-tool permissions --------------------------------

import pytest

from app import mcp_auth, mcp_server

READER, ADMIN = "reader-token", "admin-token"
TABLE = json.dumps({mcp_auth.digest(READER): ["search_documents"], mcp_auth.digest(ADMIN): ["*"]})


def with_token(monkeypatch, token=None, table=TABLE):
    env = {"MCP_AUTH_TOKENS": table}
    if token is not None:
        env["MCP_CLIENT_TOKEN"] = token
    monkeypatch.setattr(mcp_server, "policy", mcp_auth.load_policy(env))


def session_run(steps):
    async def run():
        async with create_connected_server_and_client_session(mcp) as session:
            return [await step(session) for step in steps]
    return asyncio.run(run())


def list_names(s):
    async def go():
        return {t.name for t in (await s.list_tools()).tools}
    return go()


def call_status(s):
    return s.call_tool("check_equipment_status", {"equipment_id": "PUMP-01"})


def test_scoped_token_sees_and_calls_only_its_tools(monkeypatch):
    with_token(monkeypatch, READER)
    names, denied = session_run([list_names, call_status])
    assert names == {"search_documents"}
    assert denied.isError and "may not call 'check_equipment_status'" in denied.content[0].text


def test_wildcard_token_gets_every_tool(monkeypatch):
    with_token(monkeypatch, ADMIN)
    names, ok = session_run([list_names, call_status])
    assert names == {"search_documents", "check_equipment_status"}
    assert not ok.isError and json.loads(ok.content[0].text)["equipment_id"] == "PUMP-01"


@pytest.mark.parametrize("token,reason", [(None, "no token was provided"), ("wrong", "not recognised")])
def test_missing_or_unknown_token_gets_nothing(monkeypatch, token, reason):
    with_token(monkeypatch, token)
    names, denied = session_run([list_names, call_status])
    assert names == set()
    assert denied.isError and reason in denied.content[0].text


def test_broken_config_fails_closed(monkeypatch):
    with_token(monkeypatch, ADMIN, table="{not json")
    names, denied = session_run([list_names, call_status])
    assert names == set() and denied.isError and "config is invalid" in denied.content[0].text


def test_no_config_means_auth_off():
    policy = mcp_auth.load_policy({})
    assert not policy.enabled and policy.allows("anything")


def test_only_digests_are_stored():
    assert READER not in TABLE and len(mcp_auth.digest(READER)) == 64
