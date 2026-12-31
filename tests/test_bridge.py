"""End-to-end tests: real HTTP client -> bridge -> mock provider, all on loopback."""

import asyncio
import json
import logging

import httpx
import pytest
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError

from bridge import config as bridge_config
from bridge.config import Config, load_config
from bridge.server import create_app
from conftest import AUTH, CLIENT_KEY, PROVIDER_KEY, running, wait_until

TOOL_CHUNKS = [
    {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
        {"index": 0, "id": "call_abc", "type": "function", "function": {"name": "read_file", "arguments": ""}}]}}]},
    {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"tool_calls": [
        {"index": 0, "function": {"arguments": "{\"path\":\"a.py\"}"}}]}}]},
    {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
     "usage": {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}},
]
SSE = "".join(f"data: {json.dumps(c)}\n\n" for c in TOOL_CHUNKS) + "data: [DONE]\n\n"


records = []


@pytest.fixture(scope="module")
def bridge(shared_upstream):
    config = Config.model_validate({
        "max_request_bytes": 5000,
        "providers": {
            "mock": {"base_url": shared_upstream.url, "headers": {"X-Custom": "yes", "Authorization": "old"}, "timeout_seconds": 1, "max_retries": 1},
            "go": {"base_url": shared_upstream.url, "responses_api": True, "session_header": "x-opencode-session"},
            "dead": {"base_url": "http://127.0.0.1:1", "max_retries": 0},
        },
        "models": {
            "public-name": {"provider": "mock", "model": "real-name", "input_price": 2, "cached_input_price": 1,
                            "output_price": 10},
            "go-model": {"provider": "go", "model": "kimi"},
            "dead-model": {"provider": "dead", "model": "x"},
        },
    })
    app = create_app(config, CLIENT_KEY, {"mock": PROVIDER_KEY}, records.append)
    with running(app) as url, httpx.Client(base_url=url, headers=AUTH, timeout=10) as client:
        client.app = app
        yield client


@pytest.fixture(autouse=True)
def records_start_empty():
    records.clear()


def ask(bridge, **extra):
    return bridge.post("/v1/chat/completions", json={"model": "public-name", "messages": [], **extra})


@pytest.mark.parametrize("header", ["", "Bearer wrong", f"Basic {CLIENT_KEY}", f"Bearer {PROVIDER_KEY}", "Bearer \xe9"])
def test_v1_needs_the_client_key(bridge, upstream, header):
    headers = {"authorization": header.encode("latin-1")}
    for response in (
        bridge.get("/v1/models", headers=headers),
        bridge.post("/v1/chat/completions", headers=headers, json={"model": "public-name"}),
    ):
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "invalid_api_key"
    assert upstream.requests == []


def test_health_is_open_and_models_lists_public_names(bridge):
    assert httpx.get(f"{bridge.base_url}/health").json() == {"status": "ok"}
    assert [m["id"] for m in bridge.get("/v1/models").json()["data"]] == ["public-name", "go-model", "dead-model"]


def test_empty_client_key_is_refused():
    with pytest.raises(ValueError):
        create_app(Config(providers={}, models={}), "", {})


def test_request_is_mapped_and_multi_turn_tool_history_survives(bridge, upstream):
    reply = {"id": "r1", "choices": [{"index": 0, "finish_reason": "stop",
             "message": {"role": "assistant", "content": "hi", "reasoning_content": "hmm"}}],
             "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}}
    upstream.script = [JSONResponse(reply)]
    messages = [
        {"role": "user", "content": "xin chào \ud83d"},  # lone surrogate, as sent by clients that cut an emoji
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "result"},
    ]
    body = json.dumps({"model": "public-name", "messages": messages,
                       "response_format": {"type": "json_object"}, "unknown_option": 1})
    response = bridge.post("/v1/chat/completions", content=body)

    assert response.status_code == 200 and response.json() == reply
    headers, sent = upstream.requests[0]
    assert sent == {**json.loads(body), "model": "real-name"}
    assert headers["authorization"] == f"Bearer {PROVIDER_KEY}"
    assert headers["x-custom"] == "yes"
    assert CLIENT_KEY not in str(headers)


def test_stream_with_tool_calls_is_byte_identical(bridge, upstream):
    async def step(_):
        async def events():
            for i in range(0, len(SSE), 37):  # chunks that ignore event boundaries
                yield SSE[i:i + 37]
        return StreamingResponse(events(), media_type="text/event-stream")

    upstream.script = [step]
    response = ask(bridge, stream=True)
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text == SSE


def test_stream_arrives_incrementally_and_disconnect_cancels_upstream(bridge, upstream):
    async def step(_):
        async def events():
            try:
                yield "data: first\n\n"
                await asyncio.sleep(30)
            finally:
                upstream.cancelled.set()
        return StreamingResponse(events(), media_type="text/event-stream")

    upstream.script = [step]
    with bridge.stream("POST", "/v1/chat/completions", json={"model": "public-name"}) as response:
        # The provider is still sleeping, so this only passes if nothing is buffered.
        assert next(response.iter_text()) == "data: first\n\n"
        assert not upstream.cancelled.is_set()
    # Below the 1 s read timeout, so it is the disconnect that closed the upstream call.
    assert upstream.cancelled.wait(0.8)


def test_disconnect_before_the_answer_cancels_upstream(bridge, upstream):
    async def step(request):
        while not await request.is_disconnected():
            await asyncio.sleep(0.02)
        upstream.cancelled.set()
        return Response()

    upstream.script = [step]
    with pytest.raises(httpx.ReadTimeout):
        bridge.post("/v1/chat/completions", json={"model": "public-name"}, timeout=0.2)
    assert upstream.cancelled.wait(0.6)


def test_broken_stream_ends_with_an_error_event(bridge, upstream):
    async def step(_):
        async def events():
            yield "data: {}\n\n"
            await asyncio.sleep(30)  # longer than timeout_seconds
        return StreamingResponse(events(), media_type="text/event-stream")

    upstream.script = [step]
    last = ask(bridge, stream=True).text.strip().split("\n\n")[-1]
    assert json.loads(last.removeprefix("data: "))["error"]["code"] == "upstream_error"


@pytest.mark.parametrize("status", [429, 500, 503])
def test_temporary_errors_are_retried(bridge, upstream, status):
    upstream.script = [Response(status_code=status), JSONResponse({"ok": True})]
    assert ask(bridge).json() == {"ok": True}
    assert len(upstream.requests) == 2


def test_long_retry_after_is_passed_to_the_client(bridge, upstream):
    upstream.script = [JSONResponse({"error": {"message": "slow down"}}, 429, {"retry-after": "60"})]
    response = ask(bridge)
    assert (response.status_code, response.headers["retry-after"]) == (429, "60")
    assert len(upstream.requests) == 1


def test_client_errors_pass_through_without_retry(bridge, upstream):
    upstream.script = [JSONResponse({"error": {"message": "bad tool"}}, 400)]
    response = ask(bridge)
    assert (response.status_code, response.json()) == (400, {"error": {"message": "bad tool"}})
    assert len(upstream.requests) == 1


def test_rejected_provider_key_is_not_leaked(bridge, upstream):
    upstream.script = [JSONResponse({"error": {"message": f"bad key {PROVIDER_KEY}"}}, 401)]
    response = ask(bridge)
    assert response.status_code == 502
    assert PROVIDER_KEY not in response.text


def test_timeout_and_unreachable_provider(bridge, upstream):
    async def step(_):
        await asyncio.sleep(3)

    upstream.script = [step]
    assert ask(bridge).status_code == 504
    assert len(upstream.requests) == 1  # a timed-out request may be billed, so no retry
    assert ask(bridge, model="dead-model").status_code == 502


@pytest.mark.parametrize("body, status", [
    (b"{not json", 400), (b"\xff", 400), (b"[]", 400), (b"{}", 400), (b'{"model": 1}', 400),
    (b'{"model": "nope"}', 404), (b'{"model": "\\ud83d"}', 404), (b"x" * 5001, 413),
])
def test_bad_requests_get_openai_style_errors(bridge, upstream, body, status):
    response = bridge.post("/v1/chat/completions", content=body)
    assert response.status_code == status
    assert response.json()["error"]["message"]
    assert upstream.requests == []


def test_size_limit_also_covers_chunked_bodies(bridge, upstream):
    response = bridge.post("/v1/chat/completions", content=iter([b"x" * 3000] * 2))
    assert response.status_code == 413
    assert response.json()["error"]["message"]
    assert upstream.requests == []


def test_usage_and_cost_are_recorded(bridge, upstream):
    usage = {"prompt_tokens": 1000, "completion_tokens": 100, "prompt_tokens_details": {"cached_tokens": 600}}
    upstream.script = [JSONResponse({"usage": usage})]
    ask(bridge)
    assert records[-1].usage == (1000, 100, 600)
    assert records[-1].cost == pytest.approx((400 * 2 + 600 * 1 + 100 * 10) / 1e6)

    upstream.script = [Response(SSE, media_type="text/event-stream")]
    ask(bridge, stream=True)
    wait_until(lambda: len(records) == 2)
    assert (records[-1].status, records[-1].usage) == (200, (5, 7, 0))


def test_responses_endpoint_streams_untouched_with_usage(bridge, upstream):
    events = (
        'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"a\u2028b"}\n\n'
        'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_1",'
        '"usage":{"input_tokens":12,"output_tokens":45,"total_tokens":57}}}\n\n'
    )
    upstream.script = [Response(events, media_type="text/event-stream")]
    response = bridge.post("/v1/responses", json={"model": "go-model", "input": "hi", "stream": True})
    assert response.content == events.encode()
    assert upstream.requests[0][1] == {"model": "kimi", "input": "hi", "stream": True}
    wait_until(lambda: records)
    assert records[-1].usage == (12, 45, 0)


def test_responses_on_an_unsupported_provider_gives_a_clear_warning(bridge, upstream):
    response = bridge.post("/v1/responses", json={"model": "public-name", "input": "hi"})
    assert response.status_code == 400
    assert "does not support /v1/responses" in response.json()["error"]["message"]
    assert upstream.requests == []


def test_session_header_is_stable_within_a_conversation_only(bridge, upstream):
    upstream.script = [JSONResponse({})]
    task, other = {"role": "user", "content": "fix the bug"}, {"role": "user", "content": "write a poem"}
    system, reply = {"role": "system", "content": "s"}, {"role": "assistant", "content": "done"}
    for messages in ([system, task], [system, task, reply, other], [system, other]):
        bridge.post("/v1/chat/completions", json={"model": "go-model", "messages": messages})
    first, later, different = (headers["x-opencode-session"] for headers, _ in upstream.requests)
    assert first == later != different
    assert upstream.requests[0][0]["user-agent"].startswith("ai-api-bridge/")


def test_non_json_answers_become_clear_errors(bridge, upstream):
    upstream.script = [Response("<html>", media_type="text/html")]
    response = ask(bridge)
    assert response.status_code == 502 and "base URL" in response.json()["error"]["message"]


def test_settings_can_be_replaced_while_running(bridge, upstream):
    state = bridge.app.state
    before = state.config
    try:
        state.config = before.model_copy(update={"models": {}})
        assert ask(bridge).status_code == 404
        state.client_key = "new-key"
        assert bridge.get("/v1/models").status_code == 401
    finally:
        state.config, state.client_key = before, CLIENT_KEY


def test_logs_hold_no_prompts_or_keys(bridge, upstream, caplog):
    caplog.set_level(logging.DEBUG, logger="bridge")
    upstream.script = [JSONResponse({"answer": "SECRET-ANSWER"})]
    ask(bridge, messages=[{"role": "user", "content": "SECRET-PROMPT"}])
    bridge.get("/v1/models", headers={"authorization": "Bearer SECRET-GUESS"})
    lines = [r.getMessage() for r in caplog.records if r.name == "bridge"]
    assert any("mock public-name 200" in line for line in lines)
    assert not any(s in str(lines) for s in ("SECRET", CLIENT_KEY, PROVIDER_KEY))


def test_example_config_loads_and_mistakes_are_reported():
    assert load_config(bridge_config.Path("config.example.json")).models["deepseek-chat"].provider == "deepseek"
    with pytest.raises(ValidationError, match="unknown provider"):
        Config.model_validate({"providers": {}, "models": {"m": {"provider": "gone", "model": "x"}}})
    with pytest.raises(ValidationError):
        Config.model_validate({"providers": {}, "models": {}, "prot": 1})


def test_presets_are_valid_and_config_survives_saving(tmp_path):
    providers = {name: settings for name, (settings, _) in bridge_config.PRESETS.items() if name != "custom"}
    config = Config.model_validate({"providers": providers, "models": {"m": {"provider": "openai", "model": "x"}}})
    bridge_config.save_config(tmp_path / "c.json", config)
    assert load_config(tmp_path / "c.json") == config
    assert [p.name for p in tmp_path.iterdir()] == ["c.json"]


@pytest.mark.parametrize("bad", [
    {"base_url": "https://"}, {"base_url": "api.example.com"}, {"base_url": "https://[::1"},
    {"base_url": "https://x", "headers": {"X-A": "\u0111"}}, {"base_url": "https://x", "headers": {"bad name": "x"}},
    {"base_url": "https://x", "type": "anthropic", "responses_api": True},
])
def test_unusable_provider_settings_are_refused(bad):
    with pytest.raises(ValidationError):
        bridge_config.Provider.model_validate(bad)


def test_keys_are_trimmed_and_unsendable_ones_refused(monkeypatch):
    saved = {}
    monkeypatch.setattr(bridge_config.keyring, "set_password", lambda _, name, value: saved.update({name: value}))
    bridge_config.set_secret("a", " sk-1\n")
    assert saved == {"a": "sk-1"}
    for bad in ("", "  ", "sk-\n1", "sk-é"):
        with pytest.raises(ValueError):
            bridge_config.set_secret("a", bad)
