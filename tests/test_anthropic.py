"""The Claude adapter: request and response translation, then end to end through the bridge."""

import json

import httpx
import pytest
from fastapi.responses import JSONResponse, Response

from bridge.adapters import ADAPTERS, UnsupportedRequest
from bridge.config import Config
from bridge.server import create_app
from conftest import AUTH, CLIENT_KEY, PROVIDER_KEY, running

adapter = ADAPTERS["anthropic"]
TOOL = {"type": "function", "function": {
    "name": "read_file", "description": "Reads", "strict": True, "parameters": {"type": "object", "properties": {}}}}
MESSAGE_START = {"type": "message_start", "message": {
    "id": "msg_1", "model": "claude-x", "usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 1}}}


def convert(messages=(), **extra):
    return adapter.request({"model": "claude-x", "messages": list(messages), **extra})


def call(call_id, arguments):
    return {"id": call_id, "type": "function", "function": {"name": "read_file", "arguments": arguments}}


def sse(*events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events)


@pytest.fixture(scope="module")
def bridge(shared_upstream):
    config = Config.model_validate({
        "providers": {"anthropic": {"type": "anthropic", "base_url": shared_upstream.url, "max_retries": 0}},
        "models": {"claude-model": {"provider": "anthropic", "model": "claude-x"}},
    })
    with running(create_app(config, CLIENT_KEY, {"anthropic": PROVIDER_KEY})) as url:
        with httpx.Client(base_url=url, headers=AUTH, timeout=10) as client:
            yield client


def ask(bridge, **extra):
    body = {"model": "claude-model", "messages": [{"role": "user", "content": "hi"}], **extra}
    return bridge.post("/v1/chat/completions", json=body)


def test_a_multi_turn_tool_conversation_is_translated():
    body = convert([
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
        ]},
        {"role": "assistant", "content": "", "tool_calls": [call("a.1", '{"p": 1}'), call("b", "{broken")]},
        {"role": "tool", "tool_call_id": "a.1", "content": "one"},
        {"role": "tool", "tool_call_id": "b", "content": ""},
        {"role": "user", "content": "continue"},
    ], tools=[TOOL], temperature=0, top_p=0.5)
    assert body["system"] == [{"type": "text", "text": "be brief"}]
    assert body["messages"] == [
        {"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
            {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}},
        ]},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "a_1", "name": "read_file", "input": {"p": 1}},
            {"type": "tool_use", "id": "b", "name": "read_file", "input": {"invalid_arguments": "{broken"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "a_1", "content": [{"type": "text", "text": "one"}]},
            {"type": "tool_result", "tool_use_id": "b", "content": []},
            {"type": "text", "text": "continue"},
        ]},
    ]
    assert body["tools"] == [
        {"name": "read_file", "description": "Reads", "input_schema": {"type": "object", "properties": {}}}]
    assert body["tool_choice"] == {"type": "auto"}
    assert "temperature" not in body and "top_p" not in body


@pytest.mark.parametrize("options, expected", [
    ({"tool_choice": "required"}, {"type": "any"}),
    ({"tool_choice": "none", "parallel_tool_calls": False}, {"type": "none"}),
    ({"parallel_tool_calls": False}, {"type": "auto", "disable_parallel_tool_use": True}),
    ({"tool_choice": {"type": "function", "function": {"name": "f"}}}, {"type": "tool", "name": "f"}),
])
def test_tool_choice(options, expected):
    assert convert(tools=[TOOL], **options)["tool_choice"] == expected


def test_limits_stop_schema_and_effort():
    schema = {"type": "object"}
    body = convert(max_completion_tokens=5, stop="END", reasoning_effort="minimal",
                   response_format={"type": "json_schema", "json_schema": {"name": "n", "schema": schema}})
    assert (body["max_tokens"], body["stop_sequences"]) == (5, ["END"])
    assert body["output_config"] == {"format": {"type": "json_schema", "schema": schema}, "effort": "low"}
    assert convert()["max_tokens"] == adapter.DEFAULT_MAX_TOKENS
    assert "output_config" not in convert(response_format={"type": "text"})


@pytest.mark.parametrize("options", [
    {"n": 2}, {"response_format": {"type": "json_object"}}, {"tools": [{"type": "web_search"}]},
    {"messages": [{"role": "user", "content": [{"type": "input_audio"}]}]},
])
def test_what_claude_cannot_do_is_refused(options):
    with pytest.raises(UnsupportedRequest):
        adapter.request({"model": "m", "messages": [], **options})


def test_answer_with_tool_call(bridge, upstream):
    upstream.script = [JSONResponse({
        "id": "msg_1", "model": "claude-x", "stop_reason": "tool_use",
        "content": [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": "ok"},
                    {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"p": "đ"}}],
        "usage": {"input_tokens": 1, "cache_creation_input_tokens": 2, "cache_read_input_tokens": 3, "output_tokens": 4},
    })]
    answer = ask(bridge).json()
    choice = answer["choices"][0]
    assert choice["finish_reason"] == "tool_calls" and choice["message"]["content"] == "ok"
    tool_call = choice["message"]["tool_calls"][0]
    assert tool_call["id"] == "toolu_1" and json.loads(tool_call["function"]["arguments"]) == {"p": "đ"}
    assert (answer["usage"]["prompt_tokens"], answer["usage"]["completion_tokens"]) == (6, 4)

    headers, _ = upstream.requests[0]
    assert headers["x-api-key"] == PROVIDER_KEY and headers["anthropic-version"] == "2026-10-21"
    assert "authorization" not in headers


def test_stream_is_translated(bridge, upstream):
    def delta(index, **fields):
        return {"type": "content_block_delta", "index": index, "delta": fields}

    def start(index, **block):
        return {"type": "content_block_start", "index": index, "content_block": block}

    def stop(index):
        return {"type": "content_block_stop", "index": index}

    upstream.script = [Response(sse(
        MESSAGE_START,
        start(0, type="thinking", thinking="", signature=""), delta(0, type="thinking_delta", thinking="hidden"), stop(0),
        start(1, type="text", text=""), {"type": "ping"}, delta(1, type="text_delta", text="a\u2028b"), stop(1),
        start(2, type="tool_use", id="toolu_1", name="read_file", input={}),
        delta(2, type="input_json_delta", partial_json=""), delta(2, type="input_json_delta", partial_json='{"p":'),
        delta(2, type="input_json_delta", partial_json="1}"), stop(2),
        start(3, type="tool_use", id="toolu_2", name="list", input={}), stop(3),
        {"type": "some_future_event"},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 20}},
        {"type": "message_stop"},
    ), media_type="text/event-stream")]
    text = ask(bridge, stream=True, stream_options={"include_usage": True}).text
    assert text.endswith("data: [DONE]\n\n") and "hidden" not in text
    chunks = [json.loads(line[6:]) for line in text.split("\n") if line.startswith("data: {")]
    assert {c["id"] for c in chunks} == {"msg_1"}

    calls, content, finish = {}, "", []
    for choice in (c["choices"][0] for c in chunks if c["choices"]):  # what an OpenAI client does
        content += choice["delta"].get("content") or ""
        finish += [choice["finish_reason"]] if choice["finish_reason"] else []
        for part in choice["delta"].get("tool_calls", []):
            entry = calls.setdefault(part["index"], {"arguments": ""})
            entry |= {"id": part["id"], "name": part["function"]["name"]} if "id" in part else {}
            entry["arguments"] += part["function"]["arguments"]
    assert content == "a\u2028b" and finish == ["tool_calls"]
    assert calls == {0: {"id": "toolu_1", "name": "read_file", "arguments": '{"p":1}'},
                     1: {"id": "toolu_2", "name": "list", "arguments": "{}"}}
    assert chunks[-1]["choices"] == [] and chunks[-1]["usage"]["total_tokens"] == 120


@pytest.mark.parametrize("ending, expected", [
    ([{"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}], "Overloaded"),
    ([], "ended early"),
])
def test_a_failed_stream_never_looks_complete(bridge, upstream, ending, expected):
    upstream.script = [Response(sse(MESSAGE_START, *ending), media_type="text/event-stream")]
    text = ask(bridge, stream=True).text
    assert "[DONE]" not in text
    assert expected in json.loads(text.strip().split("\n\n")[-1][6:])["error"]["message"]


def test_errors_use_the_openai_shape(bridge, upstream):
    upstream.script = [JSONResponse(
        {"type": "error", "error": {"type": "invalid_request_error", "message": "too long"}, "request_id": "r"}, 400)]
    response = ask(bridge)
    assert response.status_code == 400
    assert response.json()["error"] == {
        "message": "too long", "type": "invalid_request_error", "param": None, "code": "invalid_request_error"}


def test_malformed_messages_are_a_client_error(bridge, upstream):
    assert ask(bridge, messages=[{"content": "no role"}]).status_code == 400
    assert ask(bridge, messages="text").status_code == 400
    assert upstream.requests == []
