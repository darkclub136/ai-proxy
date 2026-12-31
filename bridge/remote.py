"""Remote access through the user's own Cloudflare Tunnel.

The bridge refuses every request that came through a tunnel until the user turns remote access on, and
can require proof that Cloudflare Access let it in. It opens a tunnel itself only when asked: a free,
temporary one, with Cloudflare's own program.
"""

import asyncio
import hashlib
import os
import re
import socket
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

import httpx
import jwt
from starlette.requests import Request

from .config import Remote

LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
# Cloudflare or another forwarder adds these; a visitor cannot remove them.
FORWARDED_HEADERS = {
    "cf-ray", "cf-connecting-ip", "cf-visitor", "cf-access-jwt-assertion", "cdn-loop", "forwarded",
    "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip",
}
# shortcut: a fixed version, so that its checksum can be fixed too; raise both when releasing this app
CLOUDFLARED_URL = "https://github.com/cloudflare/cloudflared/releases/download/2026.12.2/cloudflared-windows-amd64.exe"
CLOUDFLARED_SHA256 = "6957105acaf646bd45a85f651057bde93738a7124dc41d6324f8abfe530a7264"
NAME_SERVER = ("kevin.ns.cloudflare.com", 53)  # one of those in charge of trycloudflare.com
METRICS_PORTS = range(20241, 20246)  # where cloudflared puts its metrics by default


class AccessDenied(Exception):
    pass


def is_remote(request: Request) -> bool:
    """Tunnel traffic also arrives from 127.0.0.1, so the address says nothing; when in doubt it is remote."""
    host = re.sub(r":\d+$", "", request.headers.get("host", "")).lower()
    return host not in LOCAL_HOSTS or any(name in FORWARDED_HEADERS for name in request.headers)


class RateLimiter:
    """Sliding window of one minute."""

    def __init__(self):
        self.hits: deque[float] = deque()

    def wait(self, limit: int) -> int:
        """Seconds to wait, or 0 if the request may go ahead (which counts it)."""
        now = time.monotonic()
        while self.hits and self.hits[0] <= now - 60:
            self.hits.popleft()
        if len(self.hits) >= limit:
            return int(self.hits[0] + 60 - now) + 1
        self.hits.append(now)
        return 0


def team_url(team: str) -> str:
    return f"https://{team}.cloudflareaccess.com"


class AccessVerifier:
    """Checks the signed token that Cloudflare Access adds to every request it lets through."""

    MAX_AGE = 3600  # Cloudflare keeps replaced keys valid for 7 days
    MIN_AGE = 60  # invented key ids must not make us call Cloudflare each time

    def __init__(self):
        self.team = ""
        self.keys: dict[str, jwt.PyJWK] = {}
        self.fetched = 0.0
        self.lock = asyncio.Lock()

    async def _key(self, client: httpx.AsyncClient, team: str, key_id: str | None) -> jwt.PyJWK | None:
        async with self.lock:
            age = time.monotonic() - self.fetched
            if team != self.team or age > self.MAX_AGE or (key_id not in self.keys and age > self.MIN_AGE):
                if team != self.team:
                    self.keys = {}
                # Noted before the attempt, so that a failing one is not repeated for every request.
                self.team, self.fetched = team, time.monotonic()
                response = await client.get(f"{team_url(team)}/cdn-cgi/access/certs", timeout=10)
                response.raise_for_status()
                try:
                    keys = jwt.PyJWKSet.from_dict(response.json()).keys
                except (jwt.PyJWTError, AttributeError):
                    raise ValueError("not a key set") from None
                self.keys = {key.key_id: key for key in keys}
            return self.keys.get(key_id)

    async def check(self, client: httpx.AsyncClient, remote: Remote, token: str | None) -> None:
        """Raise AccessDenied for a bad token, httpx.HTTPError or ValueError if the keys cannot be fetched."""
        if not token:
            raise AccessDenied("This request did not come through Cloudflare Access.")
        try:
            key = await self._key(client, remote.access_team, jwt.get_unverified_header(token).get("kid"))
            if key is None:
                raise AccessDenied("The Cloudflare Access token has an unknown signing key.")
            jwt.decode(
                token, key, algorithms=["RS256"], audience=remote.access_aud, issuer=team_url(remote.access_team),
                leeway=30, options={"require": ["exp", "iss", "aud"]},
            )
        except jwt.PyJWTError as exc:
            # Only the class name (such as ExpiredSignatureError): messages may quote the token.
            raise AccessDenied(f"The Cloudflare Access token is not valid ({type(exc).__name__}).") from None


def get_cloudflared(folder: Path, cancelled: Callable[[], bool]) -> Path:
    """Download Cloudflare's tunnel program once. Only the exact file named above is ever run."""
    program = folder / "cloudflared.exe"
    if program.exists():
        with program.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() == CLOUDFLARED_SHA256:
                return program
    folder.mkdir(parents=True, exist_ok=True)
    partial, digest = program.with_suffix(".part"), hashlib.sha256()
    try:
        with httpx.stream("GET", CLOUDFLARED_URL, follow_redirects=True, timeout=30) as response:
            response.raise_for_status()
            with partial.open("wb") as file:
                for chunk in response.iter_bytes():
                    if cancelled():
                        raise InterruptedError
                    digest.update(chunk)
                    file.write(chunk)
        if digest.hexdigest() != CLOUDFLARED_SHA256:
            raise ValueError("The downloaded cloudflared is not the expected file, so it was deleted.")
        os.replace(partial, program)
    finally:
        partial.unlink(missing_ok=True)
    return program


def wait_for_name(hostname: str, cancelled: Callable[[], bool], patience: float = 60) -> None:
    """Wait until a new tunnel address exists, which takes 5 to 25 seconds.

    Cloudflare's own name server is asked, because any other one remembers a "does not exist" for a minute.
    If it cannot be asked, this gives up quietly after `patience` seconds; by then the address should work.
    """
    name = b"".join(bytes([len(part)]) + part.encode() for part in hostname.split("."))
    query = b"\x12\x34" + bytes(3) + b"\1" + bytes(6) + name + b"\0" + b"\0\1" + b"\0\1"  # one question: type A
    end = time.monotonic() + patience
    while time.monotonic() < end and not cancelled():
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(2)
                sock.sendto(query, NAME_SERVER)
                if int.from_bytes(sock.recv(4096)[6:8]) > 0:  # the number of answers
                    return
        except OSError:
            pass
        time.sleep(0.5)


async def tunnel_status() -> str:
    """Ask a cloudflared on this computer, through its metrics page, whether it is connected."""

    async def connections(client: httpx.AsyncClient, port: int) -> int | None:
        try:
            text = (await client.get(f"http://127.0.0.1:{port}/metrics")).text
        except httpx.HTTPError:
            return None
        match = re.search(r"^cloudflared_tunnel_ha_connections (\d+)", text, re.MULTILINE)
        return int(match[1]) if match else None

    async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
        found = await asyncio.gather(*(connections(client, port) for port in METRICS_PORTS))
    found = [count for count in found if count is not None]
    if not found:
        return "Tunnel: cloudflared was not found on this computer."
    if not any(found):
        return "Tunnel: cloudflared is running but not connected to Cloudflare."
    return f"Tunnel: cloudflared is connected ({sum(found)} connections)."


async def check_tunnel(hostname: str = "") -> str:
    async with httpx.AsyncClient() as client:
        checks = [tunnel_status()] + ([public_status(hostname, client)] if hostname else [])
        return "\n".join(await asyncio.gather(*checks))


async def public_status(hostname: str, client: httpx.AsyncClient) -> str:
    """See what a stranger without any credentials gets at the public address."""
    try:
        response = await client.get(f"https://{hostname}/health", timeout=15)
    except httpx.HTTPError as exc:
        return f"Address: {hostname} cannot be reached ({type(exc).__name__})."
    status = response.status_code
    try:
        data = response.json()
        code = data["error"]["code"] if "error" in data else data["status"]
    except (ValueError, KeyError, TypeError):
        code = None
    if code == "ok":
        return "Address: reachable by anyone. Only the client key protects it; Cloudflare Access is not in front."
    if code == "remote_access_off":
        return "Address: the tunnel works. Cloudflare Access is not in front. Remote access is off, so all is refused."
    if code == "access_required":
        return "Address: Cloudflare Access is NOT protecting it. The bridge refuses these requests; check your Access app."
    if status in (301, 302, 303, 307, 401, 403):
        return f"Address: strangers are stopped before they reach the bridge (HTTP {status}), as they should be."
    return f"Address: Cloudflare answers with HTTP {status}, not the bridge. Check that the tunnel and the proxy run."
