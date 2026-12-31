# Remote access with Cloudflare Tunnel

This lets an AI client on another computer use the bridge on your PC. It is optional and off by default. There are two ways:

| | Free tunnel | Your own tunnel |
|---|---|---|
| Needs | nothing | a Cloudflare account and a domain in it |
| Address | changes each time | fixed |
| Protection | the client key only | Cloudflare Access and the client key |
| Meant for | testing, no guarantee | lasting use |

## The free tunnel

Choose **Start Proxy** on the Dashboard. The first time, the app asks whether to open a free tunnel too, and remembers your answer; the box on the Dashboard changes it. The app downloads Cloudflare's program `cloudflared` the first time (54 MB, checked against a fixed checksum), and shows the address. **Copy Remote Configuration** then gives you the values for the other computer. This takes up to half a minute, because a new address must first become known on the internet.

The tunnel closes when you choose **Close Free Tunnel**, stop the proxy or close the app. **Open Free Tunnel…** on the Connections tab opens it again.

Cloudflare documents that these tunnels do not support streamed answers (SSE). In our test in December 2026 streaming did work, but that may change. If answers hang, use your own tunnel.

## Your own tunnel

The bridge does not set this one up; you do that in your Cloudflare account, as follows.

```
AI client → HTTPS → Cloudflare Access → Cloudflare Tunnel → cloudflared on your PC → bridge (127.0.0.1)
```

You need a domain that is already in your Cloudflare account. If the PC or network belongs to an employer or school, check first that its rules allow this.

Steps follow Cloudflare's documentation as of December 2026. Menu names may change.

### 1. Create the tunnel

1. In the Cloudflare dashboard, open **Networking → Tunnels** and choose **Create a tunnel**.
2. Give it a name, choose Windows, and run the install command it shows on the PC where the bridge runs. The command contains a secret token, so do not share it.
3. On the tunnel's **Routes** tab, choose **Add route → Published application**.
4. Enter a hostname, such as `ai.your-domain.com`, and the service URL `http://localhost:8787` (your port from **Settings**).

The hostname is now public, but the bridge still refuses every request that comes through it.

### 2. Protect it with Cloudflare Access

Strongly recommended: strangers are then stopped at Cloudflare, before they reach your PC.

1. In Cloudflare's Zero Trust settings, create a **service token**. Copy its Client ID and Client Secret; the secret is shown only once. Note when it expires.
2. Create a **self-hosted** Access application for the same hostname.
3. Add one policy with the action **Service Auth** that includes your service token. With another action, Cloudflare shows a login page, which AI clients cannot use.
4. Copy the application's **Application Audience (AUD) tag**.
5. Keep the default token signing algorithm (RS256). The bridge does not accept ML-DSA-44.

### 3. Turn it on in the bridge

On the **Connections** tab:

1. Enter the public hostname, your Access team name (the first part of `your-team.cloudflareaccess.com`) and the AUD tag.
2. Choose **Turn On Remote Access…** and confirm.
3. Start the proxy, then choose **Check Tunnel**.

**Check Tunnel** shows whether `cloudflared` is connected, and what a stranger without credentials gets at your address. With Access set up correctly it says that strangers are stopped before they reach the bridge.

You can leave both Access fields empty. The client key is then the only protection, and the app warns you before turning that on.

### 4. Set up the AI client

**Copy Remote Configuration** gives you these values:

| Setting | Value |
|---|---|
| API Provider | OpenAI Compatible |
| Base URL | `https://ai.your-domain.com/v1` |
| API Key | the bridge's client key |
| Model | a name from the Models tab |
| Custom header `CF-Access-Client-Id` | the Client ID of the service token |
| Custom header `CF-Access-Client-Secret` | the Client Secret of the service token |

The two headers are needed only with Access. Cline has a **Custom Headers** field for them. A client without such a field cannot pass Access.

## What the bridge checks

- **Which requests are remote:** any request with a Cloudflare or forwarding header, or with a host other than `localhost` or `127.0.0.1`.
- **While remote access is off:** every remote request gets a 403, on every path.
- **With Access set up:** each remote request must carry a token signed by your Access team for your application, and not expired. If the bridge cannot check it, it refuses the request.
- **Always:** the client key is required, and the limit of requests per minute (**Settings**, 120 by default) applies.

## Turning it off

**Turn Off Remote Access** refuses new remote requests at once. Answers already in progress finish; **Stop Proxy** cuts those too. To remove the address itself, delete the route in Cloudflare.

## Problems

| What you see | Likely cause |
|---|---|
| 403 `remote_access_off` | Remote access is off on the Connections tab. |
| 403 `access_required` | The Access application does not cover this hostname, or the team name or AUD tag in the bridge is wrong. The Logs tab names the reason. |
| Any other 401 or 403, with nothing in the Logs tab | Cloudflare Access refused the client: check both custom headers, the Service Auth policy and the token's expiry date. |
| A redirect or a login page | The Access policy is not a **Service Auth** policy. |
| 401 `invalid_api_key` | The client key is wrong. |
| 429 `rate_limit_exceeded` | Too many requests in a minute; raise the limit in **Settings**. |
| 502 or 530 | The proxy or `cloudflared` is not running, or the route points to the wrong port. |
| 524 | No answer began within 125 seconds. Use streaming; the bridge keeps quiet streams open. |
| "cloudflared was not found" although it runs | It uses a metrics address other than the default ports 20241 to 20245. The tunnel itself can still work. |
