"""Shared helpers: real servers on loopback, and a scripted mock provider."""

import socket
import threading
import time
from contextlib import contextmanager

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import Response

CLIENT_KEY = "bridge-test-client"
PROVIDER_KEY = "sk-test-provider"
AUTH = {"authorization": f"Bearer {CLIENT_KEY}"}


@contextmanager
def running(app):
    sock = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run, args=([sock],), daemon=True)
    thread.start()
    wait_until(lambda: server.started)
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(5)


def wait_until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.02)


class Upstream:
    """Mock provider. `script` holds one handler per expected call; the last one repeats."""

    def __init__(self):
        self.requests, self.script, self.cancelled = [], [], threading.Event()
        self.app = FastAPI()

        @self.app.post("/chat/completions")
        @self.app.post("/responses")
        @self.app.post("/messages")
        async def chat(request: Request):
            self.requests.append((dict(request.headers), await request.json()))
            step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
            return step if isinstance(step, Response) else await step(request)


@pytest.fixture(scope="module")
def shared_upstream():
    mock = Upstream()
    with running(mock.app) as mock.url:
        yield mock


@pytest.fixture
def upstream(shared_upstream):
    shared_upstream.requests, shared_upstream.script = [], []
    shared_upstream.cancelled = threading.Event()
    return shared_upstream
