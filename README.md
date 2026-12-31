# AI API Bridge

A Windows app that gives AI clients (Roo Code, Cline, Continue) one local OpenAI-compatible endpoint in front of several AI providers. It only forwards API calls and never touches source code.

Tiếng Việt: [hướng dẫn sử dụng, gồm cả Cline](docs/huong-dan-su-dung.md).

## Setup

**With the `.exe`:** run `AI API Bridge.exe`. It needs Windows 10 or 11 and nothing else. See [Build the .exe](#build-the-exe).

**From source:** needs Python 3.12 or newer. Run in PowerShell from this folder:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m bridge ui
```

In the app:

1. **Providers → Add:** choose a provider and paste its API key.
2. **Models → Add:** choose the name your client will use, the provider, and the provider's own model ID.
3. **Dashboard → Start Proxy**, then **Test Provider** to check the key. The test sends one very short request, which the provider may bill.

Changes apply at once, even while the proxy runs. Only a new port needs a stop and start.

## Roo Code

**Copy Client Configuration** on the Dashboard copies these values:

| Setting | Value |
|---|---|
| API Provider | OpenAI Compatible |
| Base URL | `http://127.0.0.1:8787/v1` |
| API Key | your client key (also on the Connections tab) |
| Model | a name from the Models tab |

These values work on the same computer. For a client on another computer, see the next section.

## Remote access

Off by default. To let clients on other computers in, answer Yes when **Start Proxy** first asks about a free tunnel with a temporary address, or use your own Cloudflare Tunnel, protected by Cloudflare Access: see [docs/cloudflare-tunnel.md](docs/cloudflare-tunnel.md). Until you turn one of them on and confirm, the bridge refuses everything that arrives through a tunnel.

## Providers

Settings come from each provider's documentation, checked in December 2026.

| Provider | `/v1/chat/completions` | `/v1/responses` | Good to know |
|---|---|---|---|
| DeepSeek | yes | no | The documented models are now `deepseek-flash` and `deepseek-v4-pro`. |
| OpenCode Zen | yes | yes | Pay-as-you-go. The free chat models only work inside OpenCode. |
| OpenCode Go | yes | yes | Subscription, for coding agents only. The bridge identifies itself and sends the session ID that Go requires. |
| OpenRouter | yes | yes | `/v1/responses` is stateless there. |
| OpenAI | yes | yes | |
| Anthropic | translated | no | See below. |
| Custom | yes | if you tick it | Any API with OpenAI Chat Completions. |

OpenCode access uses its documented API keys only. Asking for `/v1/responses` on a provider without it returns a clear 400 error.

**Anthropic** speaks a different protocol, so the bridge translates messages, images, tools, streaming and usage. Some things differ:

- `temperature` and `top_p` are ignored, because the current API version rejects them.
- `response_format` works with `json_schema` but not `json_object`.
- Tool schemas are not enforced (`strict` is ignored).
- Claude's reasoning is not shown to the client or sent back between tool steps.
- Prompt caching is switched on, which makes long agent conversations cheaper.

## Endpoints

| Endpoint | Client key needed |
|---|---|
| `GET /health` | no |
| `GET /v1/models` | yes |
| `POST /v1/chat/completions` | yes |
| `POST /v1/responses` | yes |

## Settings file

The `.exe` stores its settings in `%APPDATA%\AI API Bridge\config.json`; a path given as its first argument picks another file. From source, the app uses `config.json` in the folder you start it from; `--config <path>` before `ui` picks another file. [config.example.json](config.example.json) shows the format. Keys are never in this file: they are in Windows Credential Manager.

- `port`: the proxy always listens on `127.0.0.1`; only the port can change.
- `max_request_bytes`: larger requests get a 413 error.
- `requests_per_minute` (default 120): more than this gets a 429 error. Requests with a wrong key do not count.
- `free_tunnel`: whether **Start Proxy** in the app also opens a free tunnel. `serve` ignores it.
- `remote`: the settings from the Connections tab (`enabled`, `hostname`, `access_team`, `access_aud`).
- `providers.<name>`
  - `type`: `openai` (default) or `anthropic`, the protocol the provider speaks.
  - `base_url`: everything before `/chat/completions`. Most providers include `/v1`; DeepSeek does not.
  - `responses_api`: whether the provider supports `/v1/responses`.
  - `headers`: extra headers to send. This file is plain text, so do not put secrets here.
  - `session_header`: a header that must carry a stable ID per conversation (OpenCode Go).
  - `timeout_seconds` (default 600): the longest silence allowed from the provider.
  - `max_retries` (default 2): used for connection failures and HTTP 429, 500, 502, 503, 504 and 529, with exponential backoff. Timeouts are not retried, because the provider may already have billed the request.
- `models.<name>`: the `provider` and its `model` ID. Optional `input_price`, `cached_input_price` and `output_price` (USD per million tokens) turn on the cost estimate.

## Without the window

```powershell
.venv\Scripts\python -m bridge set-key deepseek
.venv\Scripts\python -m bridge new-client-key
.venv\Scripts\python -m bridge serve
```

From source only. These need a `config.json`. Restart `serve` after changing it or a key.

## Errors and logs

A 401 from the bridge always means the *client* key is wrong, and a 403 that a remote request was refused. If a provider rejects *its* key (401 or 403), the bridge answers 502. If a stream breaks midway, the last event is an `error` object. Other provider errors keep their status and message.

The Logs tab shows time, provider, model, status, latency, tokens and estimated cost. Token counts for streams appear only if the client asks for them (`stream_options.include_usage`) or the provider always sends them. The estimate ignores surcharges such as Anthropic's price for writing to the cache. Prompts, answers and keys are never logged. At most 30 refused requests per minute are listed.

## Tests

```powershell
.venv\Scripts\python -m pytest
```

They run against a mock provider on your computer and need no API key.

## Build the .exe

After the setup from source:

```powershell
.\build.cmd
```

This takes about two minutes and writes `dist\AI API Bridge.exe`, one file of about 54 MB that you can copy anywhere. It unpacks itself on each start, so the window takes a few seconds to appear.

The file is not signed. On another computer, Windows SmartScreen or an antivirus may warn about it.

The `.exe` and the source version share the keys in Windows Credential Manager, but not the settings file. To uninstall, delete the `.exe`, the folder `%APPDATA%\AI API Bridge` and the `ai-api-bridge` entries in Credential Manager.
