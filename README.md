# revit-bridge-web

A browser host for Revit. Chat runs an embedded `revit-harness==0.1.3` service. The workbench, model queries, tool packs and evidence use `revit-bridge==0.14.0`. Both dependencies come from PyPI.

## Chat

Describe a task, attach model items with `@`, include the current selection, or draw on a captured view. The host converts strokes to millimetres. The harness reads the context and streams its answer, tool activity, questions and proposed tool cards. Confirm a ready card to execute it and see the receipt and report in the conversation. Decline discards it. Token usage is available in the transcript and on the Token page.

To activate an existing view, ask in chat, for example `switch to the L1 plumbing plan`, and confirm the card showing the view name. The assistant reads the names of the views that can be opened (a read-only dry run that leaves a `dry_run` evidence line) and asks when several fit. A name shared by several views, such as a floor plan and a ceiling plan both named `Level 1`, cannot be opened by name: the assistant says which views share it; switch in Revit or rename one. When the add-in cannot list views, the card still appears for the name you gave and Revit checks it on approval.

Each paired device has its own service and threads. A local host uses the local add-in. Services and threads are in memory. Starting a new conversation creates a thread, and inactive conversations can expire.

`CAPTURE_CONTEXT` defaults to `on`. Set it to `off` to omit sketch images from chat, disable the model's `look()` tool and prevent chat from capturing the active view. The model still receives stroke coordinates in millimetres.

## Author a tool

Open **Tools → Author tools**, describe the operation (for example, “创建三维视图”),
and choose **Generate draft**. The page names the reference pack. Automatic
selection uses `create_level` for creation and modification requests and
`query_levels` for other requests. Cloud drafting requires a verified administrator.

The first model request contains the brief, reference definition and available Revit
year. The host validates the pack and asks the connected add-in to compile a sample.
It can request two corrections, each containing the previous draft and its problems.
The page reports the repair count and remaining issues. Usage lists the calls under
a common `authoring-` run label.

Edit the name, description, parameters and C# template. The tool name determines
its saved display name. **Edit as JSON** opens the complete pack. If a pack has
fields the save endpoint cannot retain, review the list and remove them with one
click. Trial inputs start with the parameter defaults.

Choose **Compile check**. A compiler location takes you to the corresponding line
in the template. Fill any required trial values and choose **Dry run and roll back**.
**Add to tools** becomes available after a successful, confirmed rollback. Editing
the pack or its inputs requires another check and trial. After saving, open the
tool in the list or prefill a chat message with **Use it in chat**.

## Start on your machine

By default the host runs in **local mode** (`DEPLOY_MODE=local`): it is reachable from this machine only,
it talks to the Revit add-in on this machine over TCP (`127.0.0.1:18080`), and there is no pairing, no
device list and no admin password - editing packs and skills and reading the logs just work.

```bash
git clone https://github.com/revitbridge/revit-bridge-web.git
cd revit-bridge-web
docker compose up -d --build              # one command: http://127.0.0.1:7860
```

Without Docker (Python 3.11+, [uv](https://docs.astral.sh/uv/), Node 20 to build the UI):

```bash
git clone https://github.com/revitbridge/revit-bridge-web.git
cd revit-bridge-web
cd frontend && npm ci && npm run build && cd ..   # the UI; again after each pull
uv run revit-bridge-web                           # http://127.0.0.1:7860; --port 7871 for another port
```

`uv run revit-bridge-web` runs from this checkout: it serves the API and the built UI
(`frontend/dist`, next to `backend/`) on `127.0.0.1`; without a build it serves the API only and says
so. The wheel the project builds contains only the backend, so installing it with `pip` or `uvx` is
not a supported way to run the host (there would be no UI). Open it as `http://127.0.0.1:7860` or
`http://localhost:7860` - typed, from a bookmark, or from a link in a README or a chat tool: a link
opens the page itself, while everything else another site's page asks for is refused (see below).

**Your tools.** The capability packs you save (your tools) live in the `revit_bridge` package's user
capabilities directory. Started with `uv run revit-bridge-web`, the host sets nothing: that is the
package's per-user directory (`%LOCALAPPDATA%\revit-bridge\capabilities` on Windows,
`~/.local/share/revit-bridge/capabilities` elsewhere), the same one the package's MCP server uses when
Claude Code or another coding framework runs it on this machine - a tool saved there shows up here on
the next request, and one saved here is a file the MCP server reads, no restart on either side.
`docker compose` keeps them in `./data/capabilities` instead; to share them with the MCP server,
uncomment the two lines in `docker-compose.yml` that mount the machine's directory
(`SHARED_CAPABILITIES_DIR` in `.env`) at `/shared/capabilities` and point
`REVIT_BRIDGE_CAPABILITIES_DIR` there.

The image on its own, without compose - publish on loopback and pass the same address in:

```bash
docker build -t revit-bridge-web .
docker run -d --name revit-bridge-web -p 127.0.0.1:7860:7860 -e BIND_ADDRESS=127.0.0.1 \
  --add-host host.docker.internal:host-gateway -v "$(pwd)/data:/app/data" revit-bridge-web
```

A local host has no password, so it is strict about who it answers:

- It refuses to start, and prints why, when other machines could reach it (`HOST=0.0.0.0`, or with
  Docker a `BIND_ADDRESS` other than loopback), when `ADMIN_PASSWORD` is set (that is a cloud host
  missing `DEPLOY_MODE=cloud`) and when `CORS_ORIGINS` is set.
- It refuses requests that do not look like a browser on this machine talking to it directly. One
  carrying a proxy forwarding header (`Forwarded`, `X-Forwarded-For`, `X-Forwarded-Host`,
  `X-Forwarded-Proto`, `X-Real-IP`, `CF-Connecting-IP`) is 403 `local_mode_no_proxy`; one addressed
  to any name other than `127.0.0.1`, `localhost` or `[::1]` (any port), or - outside Docker - from
  another machine, is 403 `local_mode_host`; one that another site's page started
  (`Sec-Fetch-Site: cross-site` or `same-site`, any method), and a change (POST, PUT, PATCH, DELETE)
  or a WebSocket from a page on another origin, are 403 `local_mode_origin`. The one exception is a
  link: a top-level navigation (GET or HEAD, `Sec-Fetch-Mode: navigate`, `Sec-Fetch-Dest: document`)
  to the page or a static file - not to `/api/...`, `/config.json`, `/openapi.json`, `/docs`,
  `/redoc` or `/health` - opens it. That holds for every path, `/health` and the static files
  included, and keeps web pages elsewhere (DNS rebinding, cross-site forms and requests) away from a
  host without a password.
- No other page may frame it: every response carries `Content-Security-Policy: frame-ancestors
  'self'` and `X-Frame-Options: SAMEORIGIN` (a frame from another site is refused anyway), so the UI
  without a password cannot be used for clickjacking.

What the checks cannot see:

- A reverse proxy that adds no forwarding header and sends `Host` with the loopback address - nginx's
  default `location / { proxy_pass http://127.0.0.1:7860; }` - passes every check. A host behind a
  proxy or a tunnel must run as a cloud host (below); local mode does not detect it.
- A forward proxy running on the same machine (a system or browser proxy) looks like a direct
  browser: the peer is loopback, the proxy rewrites `Host` and sends no forwarding header. So a local
  proxy that accepts connections from other machines (an "allow LAN" setting) exposes the host to
  them. Keep such a proxy bound to loopback, or do not run the host beside it.
- In Docker the peer-address check is off (connections arrive from Docker's network), so the
  loopback rule rests on the port being published on the same loopback address as `BIND_ADDRESS`.
  `docker run -p 7860:7860 -e BIND_ADDRESS=127.0.0.1`, a compose override that publishes the port on
  another address, or `network_mode: host` publish a host without a password to the network while
  the startup check passes. Use exactly the `-p 127.0.0.1:7860:7860 -e BIND_ADDRESS=127.0.0.1` form
  above (or compose as shipped).

To serve other machines, deploy it as a cloud host.

## Deploy as a cloud host

Cloud mode disables remote MCP by default. With `REMOTE_MCP=on`, the host stores
tool packs and evidence for each paired device. Per-device disk quotas are not enforced yet.

A cloud host (`DEPLOY_MODE=cloud`) is one other machines reach: designers pair their Revit with it over
the WebSocket relay, and the admin password guards changing packs and skills, the logs and the device
list. It refuses to start without `ADMIN_PASSWORD`.

```bash
cp .env.example .env        # set DEPLOY_MODE=cloud and ADMIN_PASSWORD; optional: server-side model, device limit
docker compose up -d --build
```

The UI is on `http://127.0.0.1:7860`. Put a reverse proxy with TLS in front of it for anything
beyond localhost; WebSocket upgrades on `/api/v1/bridge/ws/` must be forwarded. A host behind a
reverse proxy or a tunnel is a cloud host even though its port is published on loopback, and must
run with `DEPLOY_MODE=cloud`. Local mode does not detect every proxy: one that adds no forwarding
header and sends `Host` with the loopback address (nginx's default `proxy_pass
http://127.0.0.1:7860;`) passes its checks, and the host would then serve pack edits, skill edits and
the logs without a password to anyone the proxy lets in. The only protections are setting
`DEPLOY_MODE=cloud` and the startup refusal of a local host that finds `ADMIN_PASSWORD` set.

Split deployment (SPA on a static host, API on another machine): build `frontend/` and upload
`dist/`, then place a static `config.json` next to its `index.html` - copy
[`frontend/public/config.example.json`](frontend/public/config.example.json) and set `apiBase` to the
API origin (and `wsBase` if the relay differs). The SPA reads that file at startup; the backend's own
`/config.json` only describes a same-origin setup. Set `CORS_ORIGINS` on the API side to the static
host's origin. Either way the SPA must be served at the root of its origin: a path-prefix deployment
(`https://example.com/revit/`) is not supported, because the built assets (`/assets/...`),
`/config.json` and the API calls (`/api/...` after `apiBase`) are absolute paths.

Connect a designer's Revit to the host in three steps: press **Pair a Revit** in Settings → Connection,
run the install command it shows on the designer's machine with Revit closed (it carries the pairing
code, which is good for ten minutes), and watch the device come up as *online*. An add-in that is
already installed can be paired by typing the same code into its settings window. A Revit running on
the Docker host itself is reached over TCP (`host.docker.internal:18080`) without any of that.

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/revitbridge/revit-bridge-addin/main/installer/install.ps1))) -Mode remote -Server https://<your-host> -Pair XXXX-XXXX
```

The add-in supports Revit 2020, 2021 and 2023-2026, and each Revit year is its own installation. A
pairing code pairs one of them: on a machine with several Revit years the installer asks which year
to pair (add `-RevitVersion <year>` to name it), and a second year needs a second code.

A **device** is one add-in installation. The add-in holds its own token, the browser that paired it
holds a key; neither can stand in for the other, and revoking the device invalidates both and closes
its connection.

## Connect an MCP client

The local Streamable HTTP address is `http://127.0.0.1:7860/mcp` by default.
**Settings → Remote MCP** shows your host's address, connection status, device
tokens and recent calls. Start with the `mcpServers` JSON configuration below.
Replace the example URL with your host's address. For direct loopback without a
token, omit `headers`. Clients differ in how they read an environment variable:
`${VAR}` in Claude Code, `${env:VAR}` in Cursor and VS Code.

```json
{
  "mcpServers": {
    "revit": {
      "type": "http",
      "url": "https://bridge.example/mcp",
      "headers": { "Authorization": "Bearer ${REVIT_MCP_TOKEN}" }
    }
  }
}
```

**Client setup**

- **Claude Code** also accepts the JSON above in the project's `.mcp.json`.

  - For loopback, run `claude mcp add --transport http revit http://127.0.0.1:7860/mcp`.
  - With a token, run `claude mcp add --transport http revit https://bridge.example/mcp --header 'Authorization: Bearer ${REVIT_MCP_TOKEN}'`. The single quotes keep `${...}` as text in bash, zsh and PowerShell (in `cmd.exe` use double quotes): Claude Code reads the variable each time it loads the entry.

- **Codex CLI**

  - For loopback, run `codex mcp add revit --url http://127.0.0.1:7860/mcp`.
  - With a token, run `codex mcp add revit --url https://bridge.example/mcp --bearer-token-env-var REVIT_MCP_TOKEN`.

- **Cursor**: the JSON above in `.cursor/mcp.json` without the `type` field, and the header as `"Bearer ${env:REVIT_MCP_TOKEN}"`.
- **VS Code**: the JSON above in `.vscode/mcp.json` with `servers` as the top-level key, and the header as `"Bearer ${env:REVIT_MCP_TOKEN}"`.

A local host enables `/mcp` by default. A direct loopback connection uses the same
Host, Origin and forwarding-header checks as the web app. The local Docker image
uses its loopback-published port.

On a cloud deployment, set `REMOTE_MCP=on` and configure the public HTTPS origin in
`CORS_ORIGINS` or the relay's public URL in `PUBLIC_WS_BASE`. Use exact origins,
including any non-default port. A wildcard CORS entry grants no public MCP host.
`REMOTE_MCP=off` returns HTTP 404 and is the cloud default.

In **Settings → Connection**, select a redeemed pairing. Its browser key authorizes
token management for that device. An administrator can also manage a selected
device's tokens. Create a labeled token in **Remote MCP**, copy it once and set
`REVIT_MCP_TOKEN` in the client environment.

Each device can have five active tokens with labels up to 64 characters. Token
creation uses its own per-address `CHAT_RATE_LIMIT` counter. Revoking a pairing
removes its tokens. The private `mcp-tokens.json` file under `REVIT_BRIDGE_WEB_HOME`
holds salted hashes and metadata, has its own 128 KiB limit, and records each
token's last use at most once a minute.
Local MCP and the web tool library share the package's default data layout under
`REVIT_BRIDGE_DATA_DIR` or its per-user default. Cloud MCP tools, evidence and
confirmations use the package's separate directory for each device. Writes require
the package's normal spec confirmation, including when the host environment sets
`REVIT_BRIDGE_ALLOW_UNCONFIRMED`.

After a successful remote `dry_run_code`, open **Tools → Author tools → Recent trials**
and choose **Turn into a tool**. Add a name and description, compile the draft,
run it with rollback, then save through the authoring form. Cloud authoring uses its
existing administrator permission. The running host holds up to 20 drafts per
device, each up to 64 KiB, for 24 hours. Restarting clears this memory. The package
ledger retains its usual evidence, including the code hash and up to 200 initial
source characters. Settings shows only time, tool, outcome and evidence ID.


## Model configuration

Use Settings to save a shared default, configure the planner and optional vision looker, discover model names, or select a named library entry for a role. A selection uses the whole entry, including its endpoint and bound credential. Deployment file entries win name collisions. Without a selection, the host combines role mappings in `models.yml`, server settings, saved groups and eligible browser headers. The looker inherits the planner's configuration when it has no mapping or override.

Set `MODELS_FILE` to the deployment file, or place it at `DATA_DIR/models.yml`. Entries name an environment variable for their API key. The host reads that variable at call time. The environment defaults are `LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY`. Browser credentials require `ALLOW_BROWSER_KEYS` (on by default in cloud mode, off in local mode). See [models.example.yml](models.example.yml).

## Web API

- `POST /api/chat` takes `message` and optional `session_id`, `answers`, `mentions`, `sketch` and `current_selection`. The response supplies `X-Session-Id`. On a cloud host send the selected device ID and browser key, or its ID and a valid admin token.
- A `spec` event carries the rendered `card` and its `card_id`. The nested spec stores the task on one line of up to 300 characters and includes `omitted_defaults` and `card_hint`. Cards that target the current Revit selection also carry `selection_count`. Send `{"decision":"approve","card_id":"<id from the displayed spec>"}` to `POST /api/chat/{session_id}/approval`, or use `decline` with the same ID. A missing ID returns HTTP 422 (`invalid_args`). Approval uses the same credentials and rate limit as chat.
- A stale ID yields an SSE `error` with `code: "card_changed"` and `pending: true`. Review the latest card. If an omitted pack default changed before approval, the harness clears the card and returns `card_changed` with `pending: false`. Ask again for a new card. A change to the selection membership or document clears the card with `selection_changed`. These refusals leave Revit untouched. An accepted approval streams the execution receipt and report. Both chat endpoints end the stream with `done`.
- When the current selection matches one the assistant set, the card shows `Matches the selection the assistant set with <tool> in this conversation` beside the count. If approval returns `revit_unreachable`, reconnect Revit and retry the same card.
- Starting a thread when all its service's session slots are active returns HTTP 503 (`sessions_full`). Try again after a turn finishes. With image input disabled, the harness refuses image attachments with `images_disabled`.
- `/api/v1/bridge` serves the picker, snapshots, sketch resolution, tools, workbench, confirmation, execution and evidence. Settings also manages models, device connections and remote MCP. The skills, logs and usage APIs retain their deployment access controls.

See the [cloud API contract](docs/api-v1.json) for schemas and responses.

## License

MIT - see [LICENSE](LICENSE).
