"""Remote access: what gets in through a tunnel, and what does not."""

import asyncio
import hashlib
import json
import socket
import threading
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import ValidationError

from bridge import remote, server
from bridge.config import Config, Remote
from conftest import AUTH, CLIENT_KEY, PROVIDER_KEY, running

HOST = "ai.example.com"
AUD = "a1b2c3"
TUNNEL = {"host": HOST, "cf-ray": "230b030023ae2822-SJC", "cf-connecting-ip": "203.0.113.9"}
GOOD_KEY, OTHER_KEY = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))
records = []


class Access:
    """Stands in for <team>.cloudflareaccess.com."""

    def __init__(self):
        self.app, self.fetches, self.fail = FastAPI(), 0, False

        @self.app.get("/cdn-cgi/access/certs")
        async def certs():
            self.fetches += 1
            if self.fail:
                return PlainTextResponse("down", 500)
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(GOOD_KEY.public_key()))
            return {"keys": [{**jwk, "kid": "k1", "alg": "RS256", "use": "sig"}]}


@pytest.fixture(scope="module")
def access():
    mock = Access()
    with running(mock.app) as mock.url:
        yield mock


@pytest.fixture(scope="module")
def bridge(shared_upstream):
    config = Config.model_validate({
        "providers": {"mock": {"base_url": shared_upstream.url, "max_retries": 0, "timeout_seconds": 5}},
        "models": {"m": {"provider": "mock", "model": "x"}},
    })
    app = server.create_app(config, CLIENT_KEY, {"mock": PROVIDER_KEY}, records.append)
    with running(app) as url, httpx.Client(base_url=url, headers=AUTH, timeout=10) as client:
        client.app, client.first_config = app, config
        yield client


@pytest.fixture(autouse=True)
def clean(bridge, access, monkeypatch):
    monkeypatch.setattr(remote, "team_url", lambda team: access.url)
    # A fresh verifier and fresh rate limits for each test.
    state = bridge.app.state
    state.access, state.requests, state.refusals = remote.AccessVerifier(), remote.RateLimiter(), remote.RateLimiter()
    state.config = bridge.first_config
    access.fetches, access.fail = 0, False
    records.clear()


def configure(bridge, **changes):
    bridge.app.state.config = bridge.first_config.model_copy(update=changes)


def turn_on(bridge, **access_settings):
    configure(bridge, remote=Remote(enabled=True, hostname=HOST, **access_settings))


def token(key=GOOD_KEY, kid="k1", algorithm="RS256", issuer=None, **changes):
    claims = {"aud": [AUD], "iss": issuer or remote.team_url("t"), "exp": time.time() + 300, "iat": time.time(),
              "type": "app", "sub": "", "common_name": "id.access", **changes}
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})


def through_tunnel(bridge, path="/v1/models", assertion=None, **headers):
    headers = TUNNEL | headers | ({"cf-access-jwt-assertion": assertion} if assertion else {})
    return bridge.get(path, headers=headers)


@pytest.mark.parametrize("headers", [
    TUNNEL,
    {"host": HOST},  # no Cloudflare headers
    {"cf-ray": "x"},  # the tunnel rewrote the host to localhost
    {"cdn-loop": "cloudflare"}, {"x-forwarded-for": "203.0.113.9"}, {"forwarded": "for=203.0.113.9"},  # other tunnels
    {"host": "127.0.0.1.evil.com"}, {"host": "localhost.evil.com:8787"},  # DNS rebinding
])
@pytest.mark.parametrize("path", ["/health", "/v1/models", "/nothing-here"])
@pytest.mark.parametrize("settings", [None, Remote(hostname=HOST)])
def test_remote_requests_are_refused_by_default(bridge, headers, path, settings):
    configure(bridge, remote=settings)
    response = bridge.get(path, headers=headers)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "remote_access_off"


@pytest.mark.parametrize("host", ["localhost:8787", "127.0.0.1", "LOCALHOST", "[::1]:8787"])
def test_local_requests_never_need_access(bridge, host):
    turn_on(bridge, access_team="t", access_aud=AUD)
    assert bridge.get("/v1/models", headers={"host": host}).status_code == 200


def test_without_access_the_client_key_is_still_needed(bridge):
    turn_on(bridge)
    assert through_tunnel(bridge).status_code == 200
    assert through_tunnel(bridge, authorization="Bearer wrong").status_code == 401


def test_access_needs_a_valid_token_and_the_client_key(bridge, access):
    turn_on(bridge, access_team="t", access_aud=AUD)
    assert through_tunnel(bridge, assertion=token()).status_code == 200
    assert through_tunnel(bridge, assertion=token(aud=AUD)).status_code == 200
    assert through_tunnel(bridge, assertion=token(), authorization="Bearer wrong").status_code == 401
    assert access.fetches == 1  # the keys are cached


@pytest.mark.parametrize("make", [
    lambda: None,
    lambda: "junk", lambda: "a.b.c",
    lambda: token(aud=["another-app"]), lambda: token(aud=None),
    lambda: token(issuer="https://evil.cloudflareaccess.com"), lambda: token(iss=None),
    lambda: token(exp=time.time() - 60), lambda: token(exp=None), lambda: token(nbf=time.time() + 300),
    lambda: token(key=OTHER_KEY), lambda: token(kid="k2"),
    lambda: token(key=None, algorithm="none"),
    lambda: token(key="k" * 32, algorithm="HS256"),
], ids=["missing", "junk", "dots", "other-aud", "no-aud", "other-issuer", "no-issuer", "expired", "no-expiry",
        "not-yet", "forged", "unknown-key", "alg-none", "alg-hs256"])
def test_bad_access_tokens_are_refused(bridge, make):
    turn_on(bridge, access_team="t", access_aud=AUD)
    for path in ("/v1/models", "/health"):
        response = through_tunnel(bridge, path, assertion=make())
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "access_required"


def test_unknown_keys_and_failures_do_not_hammer_cloudflare(bridge, access):
    turn_on(bridge, access_team="t", access_aud=AUD)
    access.fail = True
    assert through_tunnel(bridge, assertion=token()).status_code == 503
    assert [through_tunnel(bridge, assertion=token()).status_code for _ in range(5)] == [403] * 5
    assert access.fetches == 1


def test_rate_limit_counts_only_requests_with_the_key(bridge):
    configure(bridge, requests_per_minute=3)
    for _ in range(10):
        assert bridge.get("/v1/models", headers={"authorization": "Bearer wrong"}).status_code == 401
    assert [bridge.get("/v1/models").status_code for _ in range(4)] == [200, 200, 200, 429]
    limited = bridge.get("/v1/models")
    assert 0 < int(limited.headers["retry-after"]) <= 61
    assert limited.json()["error"]["code"] == "rate_limit_exceeded"


def test_rate_limit_window_slides(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(remote.time, "monotonic", lambda: now[0])
    limiter = remote.RateLimiter()
    assert (limiter.wait(2), limiter.wait(2), limiter.wait(2)) == (0, 0, 61)
    now[0] += 60
    assert limiter.wait(2) == 0


def test_a_flood_of_strangers_does_not_flood_the_logs(bridge):
    for _ in range(server.MAX_REPORTED_REFUSALS + 10):
        through_tunnel(bridge)
    assert len(records) == server.MAX_REPORTED_REFUSALS


def test_silent_streams_get_keep_alives_but_events_stay_whole(bridge, upstream, monkeypatch):
    monkeypatch.setattr(server, "KEEP_ALIVE", 0.1)

    async def step(_):
        async def events():
            yield 'data: {"a":'
            await asyncio.sleep(0.35)  # silent in the middle of an event
            yield "1}\n\n"
            await asyncio.sleep(0.35)  # silent between events
            yield "data: [DONE]\n\n"
        return StreamingResponse(events(), media_type="text/event-stream")

    upstream.script = [step]
    text = bridge.post("/v1/chat/completions", json={"model": "m", "stream": True}).text
    assert 'data: {"a":1}\n\n: keep-alive\n\n' in text
    assert text.replace(": keep-alive\n\n", "") == 'data: {"a":1}\n\ndata: [DONE]\n\n'


@pytest.mark.parametrize("settings", [
    {"hostname": "https://ai.example.com"}, {"hostname": "ai.example.com/v1"}, {"hostname": "localhost"},
    {"hostname": "127.0.0.1"}, {"hostname": HOST, "access_team": "t"}, {"hostname": HOST, "access_aud": AUD},
    {"hostname": HOST, "access_team": "evil.com/x", "access_aud": AUD},
])
def test_unusable_remote_settings_are_refused(settings):
    with pytest.raises(ValidationError):
        Remote.model_validate(settings)


@pytest.mark.parametrize("metrics, expected", [
    ("cloudflared_tunnel_ha_connections 4\n", "connected (4"), ("cloudflared_tunnel_ha_connections 0\n", "not connected"),
    ("something_else 1\n", "not found"),
])
def test_tunnel_status(monkeypatch, metrics, expected):
    app = FastAPI()
    app.get("/metrics")(lambda: PlainTextResponse("# HELP x\n" + metrics))
    with running(app) as url:
        monkeypatch.setattr(remote, "METRICS_PORTS", [int(url.rsplit(":", 1)[1])])
        assert expected in asyncio.run(remote.tunnel_status())


@pytest.mark.parametrize("answer, expected", [
    (httpx.Response(200, json={"status": "ok"}), "Only the client key"),
    (httpx.Response(403, json={"error": {"code": "access_required"}}), "NOT protecting"),
    (httpx.Response(403, json={"error": {"code": "remote_access_off"}}), "Remote access is off"),
    (httpx.Response(302, headers={"location": "https://t.cloudflareaccess.com"}), "strangers are stopped"),
    (httpx.Response(403, text="<html>"), "strangers are stopped"), (httpx.Response(401, json=[]), "strangers are stopped"),
    (httpx.Response(530, text="error 1033"), "HTTP 530"),
])
def test_public_status(answer, expected):
    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: answer)) as client:
            return await remote.public_status(HOST, client)
    assert expected in asyncio.run(check())


def test_cloudflared_is_downloaded_once_and_only_run_if_genuine(monkeypatch, tmp_path):
    app, calls = FastAPI(), []

    @app.get("/file")
    def file():
        calls.append(1)
        return PlainTextResponse("genuine" if len(calls) > 1 else "tampered")

    with running(app) as url:
        monkeypatch.setattr(remote, "CLOUDFLARED_URL", f"{url}/file")
        monkeypatch.setattr(remote, "CLOUDFLARED_SHA256", hashlib.sha256(b"genuine").hexdigest())
        folder = tmp_path / "new"
        with pytest.raises(ValueError, match="not the expected file"):
            remote.get_cloudflared(folder, lambda: False)
        assert not list(folder.iterdir())
        with pytest.raises(InterruptedError):
            remote.get_cloudflared(folder, lambda: True)
        assert not list(folder.iterdir())
        program = remote.get_cloudflared(folder, lambda: False)
        assert program.read_bytes() == b"genuine" and len(calls) == 3
        assert remote.get_cloudflared(folder, lambda: False) == program and len(calls) == 3
        program.write_bytes(b"replaced by something else")
        remote.get_cloudflared(folder, lambda: False)
        assert program.read_bytes() == b"genuine" and len(calls) == 4


def test_waits_until_the_name_server_knows_the_address(monkeypatch):
    questions = []

    def name_server():
        while len(questions) < 3:
            question, sender = sock.recvfrom(512)
            questions.append(question)
            answers = b"\0\1" if len(questions) == 3 else b"\0\0"
            sock.sendto(question[:6] + answers + question[8:], sender)

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        monkeypatch.setattr(remote, "NAME_SERVER", sock.getsockname())
        threading.Thread(target=name_server, daemon=True).start()
        remote.wait_for_name("a-b.trycloudflare.com", lambda: False, patience=20)
    assert len(questions) == 3 and b"\x03a-b\x0dtrycloudflare\x03com\0" in questions[0]

    started = time.monotonic()
    remote.wait_for_name("a.example", lambda: True)
    assert time.monotonic() - started < 1
