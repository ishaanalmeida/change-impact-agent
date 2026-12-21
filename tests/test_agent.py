"""Fallback logic without any API key or model: the providers are faked."""
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent  # noqa: E402

REQ = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


@pytest.fixture
def fake_session(monkeypatch):
    tool = SimpleNamespace(name="find_entity", description="find", input_schema={"type": "object"})
    session = SimpleNamespace(
        list_tools=lambda: _done(SimpleNamespace(tools=[tool])),
        call_tool=lambda name, args: _done(SimpleNamespace(
            content=[SimpleNamespace(type="text", text=json.dumps([{"id": "SUP-x"}]))], is_error=False)),
    )

    @asynccontextmanager
    async def mcp_session():
        yield session

    monkeypatch.setattr(agent, "mcp_session", mcp_session)
    return session


async def _done(value):
    return value


def _claude_raises(exc):
    async def ask_claude(*_):  # same arity as agent.ask_claude is not required: *_ swallows it
        raise exc
    return ask_claude


async def _local(question, session, calls, system):
    calls.append({"name": "find_entity", "input": {}})
    return "local answer"


@pytest.mark.parametrize("exc", [
    anthropic.APIConnectionError(request=REQ),
    anthropic.InternalServerError("down", response=httpx.Response(500, request=REQ), body=None),
    anthropic.OverloadedError("overloaded", response=httpx.Response(529, request=REQ), body=None),
])
def test_outage_falls_back_to_local(monkeypatch, fake_session, exc):
    monkeypatch.setattr(agent, "ask_claude", _claude_raises(exc))
    monkeypatch.setattr(agent, "ask_local", _local)
    out = asyncio.run(agent.ask("q"))
    assert out["provider"].startswith("local:") and out["answer"] == "local answer"
    assert out["tool_calls"] == [{"name": "find_entity", "input": {}}]


def test_bad_key_fails_loudly_instead_of_falling_back(monkeypatch, fake_session):
    err = anthropic.AuthenticationError("bad key", response=httpx.Response(401, request=REQ), body=None)
    monkeypatch.setattr(agent, "ask_claude", _claude_raises(err))
    monkeypatch.setattr(agent, "ask_local", _local)
    with pytest.raises(anthropic.AuthenticationError):
        asyncio.run(agent.ask("q"))


def test_forcing_claude_disables_the_fallback(monkeypatch, fake_session):
    monkeypatch.setattr(agent, "ask_claude", _claude_raises(anthropic.APIConnectionError(request=REQ)))
    with pytest.raises(anthropic.APIConnectionError):
        asyncio.run(agent.ask("q", provider="claude"))


def test_local_loop_runs_tools_and_parses_string_arguments(monkeypatch, fake_session):
    replies = iter([
        {"message": {"role": "assistant", "content": "",
                     "tool_calls": [{"function": {"name": "find_entity", "arguments": '{"query": "vortex"}'}}]}},
        {"message": {"role": "assistant", "content": "SUP-x is affected."}},
    ])
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=next(replies))

    real = httpx.AsyncClient
    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    calls = []
    answer = asyncio.run(agent.ask_local("q", fake_session, calls, "sys"))
    assert answer == "SUP-x is affected."
    assert calls == [{"name": "find_entity", "input": {"query": "vortex"}}]
    assert sent[1]["messages"][-1] == {"role": "tool", "tool_name": "find_entity", "content": '[{"id": "SUP-x"}]'}
    assert sent[0]["tools"][0]["function"]["name"] == "find_entity"
