"""Provider adapters: translate between the OpenAI API and what each provider speaks.

Most providers speak OpenAI's own format, so OpenAIAdapter passes bytes through untouched.
AnthropicAdapter translates Chat Completions to and from the Claude Messages API.
"""

import json
import re
import time
from collections.abc import AsyncIterator, Callable
from typing import NamedTuple


class UnsupportedRequest(Exception):
    """The provider has no equivalent for something in the request."""


class BrokenStream(Exception):
    """The provider reported an error, or stopped, in the middle of a stream."""


class Usage(NamedTuple):
    tokens_in: int  # includes cached tokens
    tokens_out: int
    cached: int


def read_usage(data: dict) -> Usage | None:
    """Usage from a chat completion, a chat chunk, a response object or a response.* event."""
    raw = data.get("usage")
    if raw is None and isinstance(data.get("response"), dict):
        raw = data["response"].get("usage")
    if not isinstance(raw, dict):
        return None
    details = raw.get("prompt_tokens_details") or raw.get("input_tokens_details") or {}
    return Usage(
        raw.get("prompt_tokens") or raw.get("input_tokens") or 0,
        raw.get("completion_tokens") or raw.get("output_tokens") or 0,
        details.get("cached_tokens") or 0,
    )


async def sse_events(chunks: AsyncIterator[bytes]) -> AsyncIterator[tuple[bytes, list[dict]]]:
    """Yield every raw chunk with the JSON events that it completes."""
    # Split on \n only: httpx's aiter_lines also splits on U+2028, which is legal inside JSON strings.
    rest = b""
    async for chunk in chunks:
        *lines, rest = (rest + chunk).split(b"\n")
        events = []
        for line in lines:
            if line.startswith(b"data:"):
                try:
                    event = json.loads(line[5:])
                except ValueError:  # "[DONE]"
                    continue
                if isinstance(event, dict):
                    events.append(event)
        yield chunk, events


class OpenAIAdapter:
    def url(self, base_url: str, endpoint: str) -> str:
        return f"{base_url.rstrip('/')}/{endpoint}"

    def headers(self, key: str | None) -> dict[str, str]:
        return {"authorization": f"Bearer {key}"} if key else {}

    def request(self, payload: dict) -> dict:
        return payload

    def response(self, data: dict) -> dict:
        return data

    def error(self, data: dict) -> dict:
        return data

    async def stream(
        self, chunks: AsyncIterator[bytes], payload: dict, on_usage: Callable[[Usage], None]
    ) -> AsyncIterator[bytes]:
        async for chunk, events in sse_events(chunks):
            for event in events:
                if usage := read_usage(event):
                    on_usage(usage)
            yield chunk


class AnthropicAdapter(OpenAIAdapter):
    VERSION = "2026-10-21"
    DEFAULT_MAX_TOKENS = 32_000  # the API requires a limit; every current model allows this one
    FINISH = {
        "max_tokens": "length",
        "model_context_window_exceeded": "length",
        "schema_enforcement_failed": "length",  # same choice as Anthropic's own OpenAI layer
        "tool_use": "tool_calls",
        "refusal": "content_filter",
    }

    def url(self, base_url: str, endpoint: str) -> str:
        return f"{base_url.rstrip('/')}/messages"

    def headers(self, key: str | None) -> dict[str, str]:
        return {"anthropic-version": self.VERSION} | ({"x-api-key": key} if key else {})

    # --- request ---------------------------------------------------------------------------

    def request(self, payload: dict) -> dict:
        # temperature and top_p are left out on purpose: this API version rejects them.
        # shortcut: Claude's thinking blocks are not returned to the client, so they cannot come back
        # with tool results and Claude reasons afresh each step; keep them per tool id if quality suffers.
        if payload.get("n") not in (None, 1):
            raise UnsupportedRequest("Claude models return one choice only; remove 'n'.")
        system, messages = [], []
        for message in payload.get("messages") or []:
            role = message["role"]
            if role in ("system", "developer"):
                system += self._blocks(message.get("content"))
                continue
            if role == "tool":
                blocks = [{
                    "type": "tool_result",
                    "tool_use_id": self._tool_id(message["tool_call_id"]),
                    "content": self._blocks(message.get("content")),
                }]
            elif role in ("user", "assistant"):
                blocks = self._blocks(message.get("content"))
                blocks += [self._tool_use(call) for call in message.get("tool_calls") or []]
            else:
                raise UnsupportedRequest(f"Message role {str(role)[:40]!r} is not supported for Claude models.")
            if not blocks:
                continue
            role = "assistant" if role == "assistant" else "user"
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"] += blocks  # parallel tool results must share one message
            else:
                messages.append({"role": role, "content": blocks})

        body = {
            "model": payload["model"],
            "max_tokens": payload.get("max_completion_tokens") or payload.get("max_tokens") or self.DEFAULT_MAX_TOKENS,
            "messages": messages,
            "stream": bool(payload.get("stream")),
            "cache_control": {"type": "ephemeral"},  # agents resend the whole history every step
        }
        if system:
            body["system"] = system
        if stop := payload.get("stop"):
            body["stop_sequences"] = [stop] if isinstance(stop, str) else stop
        if tools := payload.get("tools"):
            body["tools"] = [self._tool(tool) for tool in tools]
            body["tool_choice"] = self._tool_choice(payload)
        if output_config := self._output_config(payload):
            body["output_config"] = output_config
        return body

    @staticmethod
    def _tool_id(tool_id: str) -> str:
        # Other providers use characters Claude rejects; matters when switching mid-conversation.
        return re.sub(r"[^a-zA-Z0-9_-]", "_", tool_id)

    @staticmethod
    def _blocks(content) -> list[dict]:
        blocks = []
        for part in [{"type": "text", "text": content}] if isinstance(content, str) else content or []:
            kind = part["type"]
            if kind in ("text", "refusal"):
                if part[kind].strip():  # Claude rejects blank text blocks
                    blocks.append({"type": "text", "text": part[kind]})
            elif kind == "image_url":
                url = part["image_url"]["url"]
                if match := re.match(r"data:([\w/+.-]+);base64,", url):
                    source = {"type": "base64", "media_type": match[1], "data": url[match.end():]}
                else:
                    source = {"type": "url", "url": url}
                blocks.append({"type": "image", "source": source})
            else:
                raise UnsupportedRequest(f"Content type {str(kind)[:40]!r} is not supported for Claude models.")
        return blocks

    def _tool_use(self, call: dict) -> dict:
        arguments = call["function"].get("arguments") or "{}"
        try:
            parsed = json.loads(arguments)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):  # a model's old mistake must not block the conversation
            parsed = {"invalid_arguments": arguments}
        return {"type": "tool_use", "id": self._tool_id(call["id"]), "name": call["function"]["name"], "input": parsed}

    @staticmethod
    def _tool(tool: dict) -> dict:
        if tool.get("type") != "function":
            raise UnsupportedRequest("Only function tools are supported for Claude models.")
        function = tool["function"]
        # 'strict' is dropped, as in Anthropic's OpenAI layer: its schema rules differ from OpenAI's.
        converted = {
            "name": function["name"],
            "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
        }
        if function.get("description"):
            converted["description"] = function["description"]
        return converted

    @staticmethod
    def _tool_choice(payload: dict) -> dict:
        choice = payload.get("tool_choice") or "auto"
        if isinstance(choice, dict):
            converted = {"type": "tool", "name": choice["function"]["name"]}
        elif choice in ("auto", "none", "required"):
            converted = {"type": "any" if choice == "required" else choice}
        else:
            raise UnsupportedRequest("Unknown 'tool_choice'.")
        if payload.get("parallel_tool_calls") is False and choice != "none":
            converted["disable_parallel_tool_use"] = True
        return converted

    @staticmethod
    def _output_config(payload: dict) -> dict:
        config = {}
        response_format = payload.get("response_format") or {"type": "text"}
        if response_format["type"] == "json_schema":
            config["format"] = {"type": "json_schema", "schema": response_format["json_schema"]["schema"]}
        elif response_format["type"] != "text":
            raise UnsupportedRequest("Claude models support response_format 'json_schema', not 'json_object'.")
        if effort := payload.get("reasoning_effort"):
            config["effort"] = "low" if effort in ("none", "minimal") else effort
        return config

    # --- response --------------------------------------------------------------------------

    @staticmethod
    def _usage(raw: dict) -> dict:
        cached = raw.get("cache_read_input_tokens") or 0
        tokens_in = (raw.get("input_tokens") or 0) + (raw.get("cache_creation_input_tokens") or 0) + cached
        tokens_out = raw.get("output_tokens") or 0
        return {
            "prompt_tokens": tokens_in,
            "completion_tokens": tokens_out,
            "total_tokens": tokens_in + tokens_out,
            "prompt_tokens_details": {"cached_tokens": cached},
        }

    def response(self, data: dict) -> dict:
        blocks = data.get("content") or []
        message = {
            "role": "assistant",
            "content": "".join(b["text"] for b in blocks if b.get("type") == "text") or None,
        }
        calls = [
            {"id": b["id"], "type": "function", "function": {"name": b["name"], "arguments": json.dumps(b["input"])}}
            for b in blocks if b.get("type") == "tool_use"
        ]
        if calls:
            message["tool_calls"] = calls
        return {
            "id": data.get("id"),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": data.get("model"),
            "choices": [{
                "index": 0,
                "message": message,
                "finish_reason": self.FINISH.get(data.get("stop_reason"), "stop"),
            }],
            "usage": self._usage(data.get("usage") or {}),
        }

    def error(self, data: dict) -> dict:
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        return {"error": {
            "message": error.get("message") or "Unknown error from Anthropic.",
            "type": error.get("type") or "api_error",
            "param": None,
            "code": error.get("type"),
        }}

    async def stream(self, chunks, payload, on_usage):
        head = {"id": None, "object": "chat.completion.chunk", "created": int(time.time()), "model": None}
        usage: dict = {}
        calls = -1  # index of the current tool call
        arguments_seen = in_tool = False

        def chunk(delta: dict, finish: str | None = None) -> bytes:
            choice = {"index": 0, "delta": delta, "finish_reason": finish}
            return f"data: {json.dumps(head | {'choices': [choice]})}\n\n".encode()

        def tool_delta(**fields) -> bytes:
            return chunk({"tool_calls": [{"index": calls, **fields}]})

        async for _, events in sse_events(chunks):
            for event in events:
                kind = event.get("type")
                if kind == "message_start":
                    message = event["message"]
                    head |= {"id": message.get("id"), "model": message.get("model")}
                    usage |= message.get("usage") or {}
                    yield chunk({"role": "assistant", "content": ""})
                elif kind == "content_block_start":
                    block = event["content_block"]
                    in_tool = block["type"] == "tool_use"
                    if in_tool:
                        calls += 1
                        arguments_seen = False
                        yield tool_delta(
                            id=block["id"], type="function", function={"name": block["name"], "arguments": ""}
                        )
                elif kind == "content_block_delta":
                    delta = event["delta"]
                    if delta["type"] == "text_delta":
                        yield chunk({"content": delta["text"]})
                    elif delta["type"] == "input_json_delta" and in_tool and delta["partial_json"]:
                        arguments_seen = True
                        yield tool_delta(function={"arguments": delta["partial_json"]})
                elif kind == "content_block_stop":
                    if in_tool and not arguments_seen:  # a call without arguments sends no JSON at all
                        yield tool_delta(function={"arguments": "{}"})
                    in_tool = False
                elif kind == "message_delta":
                    # Counts are cumulative, so later values replace earlier ones.
                    usage |= {k: v for k, v in (event.get("usage") or {}).items() if v is not None}
                    if reason := event["delta"].get("stop_reason"):
                        yield chunk({}, self.FINISH.get(reason, "stop"))
                elif kind == "message_stop":
                    converted = self._usage(usage)
                    on_usage(read_usage({"usage": converted}))
                    if (payload.get("stream_options") or {}).get("include_usage"):
                        yield f"data: {json.dumps(head | {'choices': [], 'usage': converted})}\n\n".encode()
                    yield b"data: [DONE]\n\n"
                    return
                elif kind == "error":
                    raise BrokenStream(self.error(event)["error"]["message"])
                elif kind == "ping":
                    yield b": ping\n\n"  # an SSE comment; keeps idle connections open while Claude thinks
        raise BrokenStream("The stream ended early.")


ADAPTERS = {"openai": OpenAIAdapter(), "anthropic": AnthropicAdapter()}
