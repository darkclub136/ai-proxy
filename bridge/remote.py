"""Remote access through the user's own Cloudflare Tunnel.

The bridge never starts or configures a tunnel. It refuses every request that came through one,
until the user turns remote access on, and can require proof that Cloudflare Access let it in.
"""

import asyncio
import re
import time
from collections import deque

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
