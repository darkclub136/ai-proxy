"""JSON configuration, plus secrets kept in Windows Credential Manager."""

import os
import re
import secrets
from pathlib import Path
from typing import Literal

import httpx
import keyring
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

KEYRING_SERVICE = "ai-api-bridge"
APP_FOLDER = Path(os.environ.get("APPDATA", Path.home()), "AI API Bridge")
CLIENT_KEY = "client-key"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typo in config.json fails loudly


class Provider(Strict):
    type: Literal["openai", "anthropic"] = "openai"  # the protocol it speaks, see adapters.py
    base_url: str
    headers: dict[str, str] = {}
    responses_api: bool = False  # whether it documents POST /responses
    session_header: str | None = None  # header that must carry a stable id per conversation
    timeout_seconds: float = Field(600, gt=0)  # longest silence allowed, not total duration
    max_retries: int = Field(2, ge=0, le=5)

    @field_validator("base_url")
    @classmethod
    def usable_url(cls, value: str) -> str:
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL:
            url = None
        if url is None or url.scheme not in ("http", "https") or not url.host:
            raise ValueError("must be a full address such as https://api.example.com/v1")
        return value

    @field_validator("headers")
    @classmethod
    def sendable_headers(cls, value: dict[str, str]) -> dict[str, str]:
        for name, content in value.items():
            if not re.fullmatch(r"[\w!#$%&'*+.^`|~-]+", name, re.ASCII):
                raise ValueError(f"{name!r} is not a valid header name")
            if not content.isascii() or not content.isprintable():
                raise ValueError(f"the value of {name!r} has characters that cannot be sent")
        return value

    @model_validator(mode="after")
    def responses_need_openai_format(self):
        if self.responses_api and self.type != "openai":
            raise ValueError("responses_api only works with type 'openai'")
        return self


class Route(Strict):
    provider: str
    model: str
    # USD per million tokens, for the cost estimate. Cached input falls back to the input price.
    input_price: float | None = Field(None, ge=0)
    cached_input_price: float | None = Field(None, ge=0)
    output_price: float | None = Field(None, ge=0)


class Remote(Strict):
    """An existing Cloudflare Tunnel. Off until the user turns it on."""

    enabled: bool = False
    hostname: str = Field(pattern=r"^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]([a-z0-9-]*[a-z0-9])?$")
    # Cloudflare Access: both or neither. Without them only the client key protects remote access.
    access_team: str = Field("", pattern=r"^([a-z0-9]([a-z0-9-]*[a-z0-9])?)?$")  # <team>.cloudflareaccess.com
    access_aud: str = Field("", pattern=r"^[A-Za-z0-9]*$")

    @model_validator(mode="after")
    def access_is_complete(self):
        if bool(self.access_team) != bool(self.access_aud):
            raise ValueError("Cloudflare Access needs both the team name and the AUD tag")
        return self


class Config(Strict):
    port: int = Field(8787, ge=1, le=65535)
    max_request_bytes: int = Field(20_000_000, gt=0)
    requests_per_minute: int = Field(120, ge=1)
    free_tunnel: bool | None = None  # open one when the app starts the proxy; None: not asked yet
    remote: Remote | None = None
    providers: dict[str, Provider]
    models: dict[str, Route]

    @model_validator(mode="after")
    def routes_point_to_known_providers(self):
        for name, route in self.models.items():
            if route.provider not in self.providers:
                raise ValueError(f"model '{name}' uses unknown provider '{route.provider}'")
        return self


# Documented endpoints, checked December 2026: suggested name -> (settings, compatibility note).
PRESETS: dict[str, tuple[dict, str]] = {
    "deepseek": (
        {"base_url": "https://api.deepseek.com"},
        "Chat completions only: DeepSeek does not document /v1/responses.",
    ),
    "opencode-zen": (
        {"base_url": "https://opencode.ai/inference/openai/v1", "responses_api": True},
        "Pay-as-you-go. Needs a Console API key. The free chat models only work inside OpenCode (HTTP 403 elsewhere).",
    ),
    "opencode-go": (
        {
            "base_url": "https://opencode.ai/inference/go/openai/v1",
            "responses_api": True,
            "session_header": "x-opencode-session",
        },
        "Subscription. Needs a Console API key and is meant for coding agents only; OpenCode monitors other traffic.",
    ),
    "openrouter": (
        {"base_url": "https://openrouter.ai/api/v1", "responses_api": True},
        "/v1/responses is stateless: requests with previous_response_id or store=true are rejected.",
    ),
    "openai": ({"base_url": "https://api.openai.com/v1", "responses_api": True}, ""),
    "anthropic": (
        {"type": "anthropic", "base_url": "https://api.anthropic.com/v1"},
        "Translated to Claude's own API. No /v1/responses, no 'json_object' output; temperature is ignored.",
    ),
    "custom": ({"base_url": "https://"}, "Any API that offers OpenAI Chat Completions."),
}


def load_config(path: Path) -> Config:
    # utf-8-sig: Notepad and PowerShell 5.1 may save JSON with a BOM
    return Config.model_validate_json(path.read_text(encoding="utf-8-sig"))


def save_config(path: Path, config: Config) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write beside it, then swap, so a crash cannot leave half a file.
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(config.model_dump_json(indent=2, exclude_defaults=True), encoding="utf-8")
    os.replace(temporary, path)


def provider_key_name(provider: str) -> str:
    return f"provider:{provider}"


def new_client_key() -> str:
    key = "bridge-" + secrets.token_urlsafe(32)
    set_secret(CLIENT_KEY, key)
    return key


def load_provider_keys(config: Config) -> dict[str, str]:
    keys = {name: get_secret(provider_key_name(name)) for name in config.providers}
    return {name: key for name, key in keys.items() if key}


def get_secret(name: str) -> str | None:
    return keyring.get_password(KEYRING_SERVICE, name)


def set_secret(name: str, value: str) -> None:
    value = value.strip()
    if not value or not value.isascii() or not value.isprintable():
        raise ValueError("The key is empty or contains characters that cannot be sent in a header.")
    keyring.set_password(KEYRING_SERVICE, name, value)


def delete_secret(name: str) -> None:
    if get_secret(name) is not None:
        keyring.delete_password(KEYRING_SERVICE, name)
