"""OpenAI-compatible proxy. Bodies and credentials are never logged."""

import asyncio
import hashlib
import hmac
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .adapters import ADAPTERS, BrokenStream, UnsupportedRequest, Usage, read_usage
from .config import Config, Provider, Route
from .remote import AccessDenied, AccessVerifier, RateLimiter, is_remote

log = logging.getLogger("bridge")

USER_AGENT = "ai-api-bridge/0.4"
RETRY_STATUSES = {429, 500, 502, 503, 504, 529}
MAX_RETRY_DELAY = 20  # seconds; a longer Retry-After is left to the client
KEEP_ALIVE = 30  # seconds of silence before a stream gets a comment; Cloudflare cuts it after 125
MAX_REPORTED_REFUSALS = 30  # per minute, so that strangers cannot flood the logs


@dataclass(frozen=True)
class Record:
    """One finished request, as shown in the logs. Holds no content and no credentials."""

    status: int
    provider: str = ""
    model: str = ""
    ms: float = 0
    usage: Usage | None = None
    cost: float | None = None  # USD, estimated
    note: str = ""
    time: datetime = field(default_factory=datetime.now)


def error_body(status: int, message: str, code: str | None = None) -> dict:
    kind = "invalid_request_error" if status < 500 else "api_error"
    return {"error": {"message": message, "type": kind, "param": None, "code": code}}


def is_sse(response: httpx.Response) -> bool:
    return response.headers.get("content-type", "").startswith("text/event-stream")


def estimate_cost(route: Route, usage: Usage | None) -> float | None:
    if usage is None or route.input_price is None or route.output_price is None:
        return None
    cached_price = route.input_price if route.cached_input_price is None else route.cached_input_price
    fresh = usage.tokens_in - usage.cached
    return (fresh * route.input_price + usage.cached * cached_price + usage.tokens_out * route.output_price) / 1e6


def conversation_id(payload: dict, secret: str) -> str:
    """The same id for every request of a conversation: a keyed hash of its first user message."""
    items = payload.get("messages") or payload.get("input")
    if isinstance(items, list):
        items = next((m for m in items if isinstance(m, dict) and m.get("role") == "user"), None)
    return hmac.new(secret.encode(), json.dumps(items).encode(), hashlib.sha256).hexdigest()[:32]


async def call_upstream(
    client: httpx.AsyncClient, provider: Provider, url: str, headers: httpx.Headers, body: bytes
) -> httpx.Response:
    """POST with retries. The result is fully read unless it is an event stream."""
    for attempt in range(provider.max_retries + 1):
        last = attempt == provider.max_retries
        delay = 0.5 * 2**attempt
        timeout = httpx.Timeout(provider.timeout_seconds, connect=10)
        request = client.build_request("POST", url, content=body, headers=headers, timeout=timeout)
        try:
            response = await client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # Other failures are not retried: the provider may already have billed the request.
            if last:
                raise
        else:
            retry_after = response.headers.get("retry-after", "")
            if retry_after.isdecimal():
                delay = max(delay, int(retry_after))
            retry = response.status_code in RETRY_STATUSES and response.headers.get("x-should-retry") != "false"
            if last or not retry or delay > MAX_RETRY_DELAY:
                if not is_sse(response):
                    await response.aread()
                return response
            await response.aclose()
        await asyncio.sleep(delay)


async def keep_alive(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Pass chunks on, adding an SSE comment during long silences between events."""
    chunks, last, reading = aiter(chunks), b"\n\n", None
    try:
        while True:
            reading = reading or asyncio.ensure_future(anext(chunks))
            done, _ = await asyncio.wait({reading}, timeout=KEEP_ALIVE)
            if done:
                try:
                    last = reading.result()
                except StopAsyncIteration:
                    return
                reading = None
                yield last
            elif last.endswith((b"\n\n", b"\r\n\r\n")):  # never inside a half-sent event
                yield b": keep-alive\n\n"
    finally:
        if reading:
            reading.cancel()


class RemoteGate:
    """Outermost layer: runs before routing, so nothing at all answers a refused remote request."""

    def __init__(self, app, refuse):
        self.app, self.refuse = app, refuse

    async def __call__(self, scope, receive, send):
        refusal = await self.refuse(Request(scope)) if scope["type"] == "http" else None
        await (refusal or self.app)(scope, receive, send)


async def unless_disconnected(request: Request, coro):
    """Await coro, but cancel it and return None if the client goes away first."""

    async def disconnected():
        while (await request.receive())["type"] != "http.disconnect":
            pass

    work, gone = asyncio.create_task(coro), asyncio.create_task(disconnected())
    try:
        await asyncio.wait({work, gone}, return_when=asyncio.FIRST_COMPLETED)
        return work.result() if work.done() else None
    finally:
        work.cancel()
        gone.cancel()


def create_app(
    config: Config,
    client_key: str,
    provider_keys: dict[str, str],
    on_request: Callable[[Record], None] = lambda record: None,
) -> FastAPI:
    """The settings live in app.state and may be replaced while running; each request reads them once."""
    if not client_key:
        raise ValueError("A client key is required.")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient(headers={"user-agent": USER_AGENT}) as client:
            app.state.client = client
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    state = app.state
    state.config, state.client_key, state.provider_keys = config, client_key, provider_keys
    state.access, state.requests, state.refusals = AccessVerifier(), RateLimiter(), RateLimiter()

    def report(record: Record):
        tokens = f" {record.usage.tokens_in}+{record.usage.tokens_out} tokens" if record.usage else ""
        cost = f" ~${record.cost:.4f}" if record.cost is not None else ""
        log.info("%s %s %d %.0fms%s%s %s", record.provider or "-", record.model or "-",
                 record.status, record.ms, tokens, cost, record.note)
        on_request(record)

    def report_refusal(status: int, note: str):
        if not state.refusals.wait(MAX_REPORTED_REFUSALS):
            report(Record(status, note=note))

    async def refuse_remote(request: Request) -> Response | None:
        if not is_remote(request):
            return None
        remote = state.config.remote
        status, code = 403, "access_required"
        if remote is None or not remote.enabled:
            message, code = "Remote access is off in AI API Bridge.", "remote_access_off"
        elif not remote.access_team:
            return None  # the user chose to rely on the client key alone
        else:
            try:
                await state.access.check(state.client, remote, request.headers.get("cf-access-jwt-assertion"))
                return None
            except AccessDenied as exc:
                message = str(exc)
            except (httpx.HTTPError, ValueError):
                status, message = 503, "The signing keys of Cloudflare Access could not be fetched."
        report_refusal(status, message)
        return JSONResponse(error_body(status, message, code), status)

    app.add_middleware(RemoteGate, refuse=refuse_remote)

    @app.exception_handler(StarletteHTTPException)
    async def openai_style_error(_: Request, exc: StarletteHTTPException):
        report_refusal(exc.status_code, exc.detail)
        code = {401: "invalid_api_key", 404: "not_found", 429: "rate_limit_exceeded"}.get(exc.status_code)
        return JSONResponse(
            error_body(exc.status_code, exc.detail, code), exc.status_code, headers=exc.headers
        )

    async def require_client_key(request: Request):
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        valid = hmac.compare_digest(token.strip().encode(), state.client_key.encode())
        if scheme.lower() != "bearer" or not valid:
            raise HTTPException(401, "Missing or invalid bridge client key.")
        # Counted after the key check, so strangers cannot use up the owner's allowance.
        if seconds := state.requests.wait(state.config.requests_per_minute):
            raise HTTPException(
                429, f"More than {state.config.requests_per_minute} requests per minute. Try again in {seconds} s.",
                {"retry-after": str(seconds)},
            )

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/v1/models", dependencies=[Depends(require_client_key)])
    async def models():
        data = [
            {"id": name, "object": "model", "created": 0, "owned_by": route.provider}
            for name, route in state.config.models.items()
        ]
        return {"object": "list", "data": data}

    @app.post("/v1/chat/completions", dependencies=[Depends(require_client_key)])
    async def chat_completions(request: Request):
        return await forward(request, "chat/completions")

    @app.post("/v1/responses", dependencies=[Depends(require_client_key)])
    async def responses(request: Request):
        return await forward(request, "responses")

    async def read_payload(request: Request, limit: int) -> dict:
        # Not FastAPI's max_body_size: that answers in plain text, which OpenAI clients cannot parse.
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > limit:
                raise HTTPException(413, f"Request exceeds {limit} bytes.")
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            raise HTTPException(400, "Request body is not valid JSON.") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("model"), str):
            raise HTTPException(400, "Request body must be an object with a 'model' string.")
        return payload

    async def forward(request: Request, endpoint: str):
        config, provider_keys = state.config, state.provider_keys
        payload = await read_payload(request, config.max_request_bytes)

        name = payload["model"]
        route = config.models.get(name)
        if route is None:
            raise HTTPException(404, f"Model {name[:100]!r} is not configured in the bridge.")
        provider, who = config.providers[route.provider], f"Provider '{route.provider}'"
        if endpoint == "responses" and not provider.responses_api:
            raise HTTPException(400, f"{who} does not support /v1/responses. Use /v1/chat/completions.")

        adapter = ADAPTERS[provider.type]
        try:
            # json.dumps keeps ASCII escapes, so a lone surrogate from a client cannot crash us
            body = json.dumps(adapter.request({**payload, "model": route.model})).encode()
        except UnsupportedRequest as exc:
            raise HTTPException(400, str(exc)) from None
        except (KeyError, TypeError, AttributeError):
            raise HTTPException(400, "The request does not follow the Chat Completions format.") from None

        headers = httpx.Headers(provider.headers)  # case-insensitive, so nothing below is sent twice
        headers["content-type"] = "application/json"
        headers.update(adapter.headers(provider_keys.get(route.provider)))
        if provider.session_header:
            headers[provider.session_header] = conversation_id(payload, state.client_key)

        started = time.perf_counter()

        def record(status: int, note: str = "", usage: Usage | None = None):
            ms = (time.perf_counter() - started) * 1000
            report(Record(status, route.provider, name, ms, usage, estimate_cost(route, usage), note))

        def fail(status: int, message: str, headers: dict | None = None):
            record(status, message)
            return JSONResponse(error_body(status, message, "upstream_error"), status, headers=headers)

        try:
            upstream = await unless_disconnected(
                request, call_upstream(state.client, provider, adapter.url(provider.base_url, endpoint), headers, body)
            )
        except httpx.TimeoutException:
            return fail(504, f"{who} timed out.")
        except httpx.HTTPError as exc:
            # Only the class name: httpx messages can quote header values, including the key.
            return fail(502, f"Could not reach provider '{route.provider}' ({type(exc).__name__}).")

        if upstream is None:
            record(499, "client disconnected")
            return Response(status_code=499)

        status = upstream.status_code
        if status in (401, 403) or 300 <= status < 400:
            # Not forwarded: a 401 would look like a bad bridge key, and the body may quote the real one.
            await upstream.aclose()
            return fail(502, f"{who} refused the request (HTTP {status}). Check its API key and base URL, "
                             "and that the key may use this model.")

        if is_sse(upstream):
            return StreamingResponse(
                relay(upstream, adapter, payload, endpoint, who, record),
                status,
                headers={"content-type": "text/event-stream", "cache-control": "no-cache"},
            )

        passed = {"retry-after": upstream.headers["retry-after"]} if "retry-after" in upstream.headers else {}
        try:
            data = upstream.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return fail(status if status >= 400 else 502,
                        f"{who} did not answer with JSON (HTTP {status}). Check its base URL.", passed)
        if status >= 400:
            record(status)
            answer = adapter.error(data)
        else:
            answer = adapter.response(data)
            record(status, usage=read_usage(answer))
        # Untouched answers keep their exact bytes.
        content = upstream.content if answer is data else json.dumps(answer).encode()
        return Response(content, status, headers=passed, media_type="application/json")

    async def relay(upstream: httpx.Response, adapter, payload: dict, endpoint: str, who: str, record):
        status, note, usage = 200, "stream cancelled", None

        def keep(seen: Usage):
            nonlocal usage
            usage = seen

        try:
            async for chunk in keep_alive(adapter.stream(upstream.aiter_bytes(), payload, keep)):
                yield chunk
            note = "stream"
        except (httpx.HTTPError, BrokenStream) as exc:
            status, note = 502, f"stream broken ({type(exc).__name__})"
            reason = f": {exc}" if isinstance(exc, BrokenStream) else "."
            error = error_body(502, f"{who} dropped the stream{reason}", "upstream_error")
            if endpoint == "responses":  # its events are flat and typed
                error = {**error["error"], "type": "error"}
            yield f"\n\ndata: {json.dumps(error)}\n\n".encode()
        finally:
            record(status, note, usage)
            await upstream.aclose()

    return app
