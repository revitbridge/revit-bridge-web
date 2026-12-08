# revit-bridge-web

Demo host for the `revit-bridge` package. Public repository: only `README.md`,
`CHANGELOG.md`, this file and `docs/api-v1.json` are documentation; design notes,
deployment details (domains, nginx, Cloudflare) and logs live in the private notes
repository.

## Build and test

```bash
uv sync
uv run pytest                            # backend tests with TestClient, no Revit needed
cd frontend && npm ci && npm run lint && npm test && npm run build   # vitest: config parsing, chat stream handling
docker compose up --build                # the smoke test: UI on http://127.0.0.1:7860 (local mode)
uv run revit-bridge-web                  # the same without Docker (frontend built first); --port to move it
# the contract is a cloud host's export (every route present):
DEPLOY_MODE=cloud ADMIN_PASSWORD=openapi-export uv run python -c "from backend.main import create_app; import json; print(json.dumps(create_app().openapi(), indent=2))" > docs/api-v1.json
```

Tests run as a cloud host by default (`tests/conftest.py` `env`: `DEPLOY_MODE=cloud` with a fixture
`ADMIN_PASSWORD`); `local_env` gives a local one, whose requests must look like a browser on this
machine (`make_client(**LOCAL)`: Host `127.0.0.1:7860`, peer `127.0.0.1`; TestClient's `testserver`
is refused, and `websocket_connect` needs a full `ws://127.0.0.1:7860/...` URL).
`tests/test_deploy_mode.py` covers what differs; `tests/test_refused.py` runs a pack's refusal
(revit-bridge 0.9.1 `refused: true`) through the package with the add-in's own reply. The suite's
chat tests use a scripted HTTP model, a fake TCP add-in and paired WebSocket devices.

## Layout

- `backend/main.py` creates the app, mounts its deployment-specific routes and serves the built SPA.
- `backend/api/chat.py` maps browser turns and approvals to harness service streams. `backend/chat_context.py` validates picks and selection provenance and resolves view strokes to raw coordinates. `backend/sse.py` formats the public stream.
- `backend/chat_service.py` owns bounded device scopes and adapts Revit, request-local model settings and the call log to harness ports. Each service owns its threads, forms and pending cards.
- `backend/api/bridge.py` supplies snapshot, query, selection, sketch, tools, workbench, gate and evidence endpoints. `backend/api/devices.py` and `backend/relay.py` pair and connect devices. `backend/localguard.py` guards local requests.
- `backend/models_file.py`, `model_settings.py`, `model_endpoint.py` and `api/settings.py` bind credentials and provider options, manage the library and expose masked settings. `authoring.py` uses the harness completion transport.
- `backend/log_store.py` writes interaction logs and model usage. `api/usage.py` reads the call table. `skill_store.py` manages installed skills. `upgrade.py` repairs older data volumes.
- `frontend/src/components/pages/TaskPage.tsx` renders a device conversation. `components/task/flow.ts` consumes turn and approval events. The workbench, evidence, connection, model settings and token pages use the corresponding host APIs.

## Hard constraints

- Model discovery sends a key only to the endpoint it is bound to, follows no redirect, and returns model names with optional creation and owner metadata only.
- No domain logic here. Revit access, model queries, capability packs, the sandbox and
  slot-token checks come from `revit_bridge`. If the site needs something the package
  does not expose, add it to the package (PR there), never reimplement it here.
- The frontend reads `/config.json` (`apiBase`, `wsBase`, `features`) at runtime. No
  `VITE_API_BASE_URL` or any other build-time address.
- Every role gets its normal target from `models_file.resolve(role, headers)`. A page selection chooses the
  entry's endpoint, model, key and provider options ahead of the deployment defaults, saved groups
  and browser headers. A file entry wins a duplicate name. Without a selection or file mapping,
  the looker inherits the planner's resolution. Chat prompts, history and approval execution belong to the harness.
- With an absent or missing selection, environment keys take precedence over the private
  `secrets.json` store for the same endpoint. Eligible browser headers fill remaining fields.
  `backend/model_settings.py` writes user-only files atomically under `REVIT_BRIDGE_WEB_HOME`
  or the per-user config directory. `backend/api/settings.py` exposes masked profiles.
  Browser credentials require `ALLOW_BROWSER_KEYS` (cloud on, local off by default).
  Browser endpoints require HTTPS on a public address unless `LLM_ALLOW_HTTP=1`.
- The host validates `models.yml` (`MODELS_FILE`, default `DATA_DIR/models.yml`) at startup.
  An invalid file or a missing explicit path refuses the start. Diagnostics name the file,
  field and problem and never include a field value. Keys never go in the file. Each entry
  names its environment variable in `api_key_env`, read on every call and bound to the entry's
  endpoint. Fields such as `api_key`, `token` and `extra_headers` are refused.
  With no valid selection or file, use `LLM_*`, saved groups and eligible headers. With the
  file, eligible `X-LLM-*` headers replace only the planner's entry for that request, including
  for other roles mapped to that entry. `/config.json` `features.models` carries model names only.
- `DEPLOY_MODE` is `local` (default) or `cloud` (`backend/config.py` validates it at startup).
  `local`: only loopback may reach the host (`HOST`, or in the image the published `BIND_ADDRESS`;
  otherwise it refuses to start), `ADMIN_PASSWORD` or `CORS_ORIGINS` set refuses to start too, no
  relay, pairing or device routes (404 `cloud_mode_only`), device headers are not read, and the
  admin checks pass without a password - so `backend/localguard.py` must stay in front of every
  path: no proxy forwarding header, a loopback `Host` (and peer outside a container), no
  `Sec-Fetch-Site` of `cross-site` / `same-site` (except a top-level navigation to the page shell or
  a static file - keep any new data path out of that exception, `NOT_THE_PAGE`), writes and
  WebSocket upgrades only from the host's own `Origin`, and a frame policy on every response. A new
  route on a local host - WebSocket included - needs nothing else to be guarded; do not mount
  anything outside it. `cloud`: the relay and pairing, and `ADMIN_PASSWORD` is required
  (no start without it); no request guard.
- On a cloud host, changing capability packs (`PUT`/`DELETE /api/v1/bridge/tools/{name}`,
  `POST /solidify`, `POST /tools/import`), skill writes, `/api/logs` and `/api/usage` are admin only,
  through the one `X-Admin-Token` check (`WebSettings.admin_token_ok`). On a local host they need no
  password: changing packs and skills and reading logs and usage is open to this machine. Either way
  no model tool may write a pack, and a built-in pack (the wheel's, with no user file of its name) is
  never changed, hidden or replaced (409 `builtin_read_only`).
- Import harness symbols through `revit_harness.embed`. Use `Service.has_thread` for existence checks. When all thread slots are active, `sessions_full` reaches the browser as HTTP 503. Prefer evicting an idle device scope whose threads have no pending card or open form.
- Authoring drafts and the workbench remain separate from the chat service. Only a person's approval may execute a chat write. Post `{"decision":"approve","card_id":"<id from the displayed spec>"}` to `/api/chat/{session_id}/approval`, or send `decline` with the same ID. Pass the ID as `expected`. A missing ID returns HTTP 422. On `card_changed`, read `Service.awaiting_designer(session_id)` after the refusal and include its value as `pending` in the SSE error. A stale ID leaves the current card pending. A changed omitted default clears it. The harness clears a selection-target card with `selection_changed` if its membership or document changed before approval. These refusals precede execution.
- Show the harness's full `card` text verbatim in the chat approval card. It carries parameter sources, pack defaults and selection details in the session language. The workbench has its own parameter table. Keep both approval buttons usable after `revit_unreachable` so the designer can retry the same card.
- Use `images_may_leave_host()` for both sketch images and `TurnOptions.images`. With `CAPTURE_CONTEXT=off`, chat keeps stroke coordinates, omits sketch images and offers no `look()`. The harness refuses image input with `images_disabled`.
- Every tool name from a request or from the model goes through `require_tool_name` (ASCII
  letters, digits and `_`, at most 100 characters, no Windows device name) before any `ToolStore`
  call. The package fills draft packs in memory through `ToolStore.render` on the host's
  `DraftStore`. The package handles escaping and substitution.
- The host never sets the package's data variables: without a container the user tools are the
  package's per-user directory, shared with its MCP server. Listings are read from disk on every
  call (no cache). The 0.1 repair at startup touches only `DATA_DIR/capabilities`.
- Keys and request headers never reach an SSE event or `llm_calls`; a token count the provider
  did not report stays `null` everywhere (events, table, `/api/usage` sums, the page's totals).
- Tests never touch the machine's real package data root: `tests/conftest.py` `env` points
  `REVIT_BRIDGE_DATA_DIR` at the test's own directory; a test that unsets it sets `LOCALAPPDATA` and
  `XDG_DATA_HOME` to a temporary directory first.
- Web API contract changes are a planning decision: stop and record `BLOCKED` in the notes log.
- `docs/` holds exactly one file, `docs/api-v1.json`. Deployment details stay in the notes repo.
- Scripts (`*.sh`, `*.ps1`, `*.py` tools, Dockerfile) are ASCII only.
- `.env`, `.secrets/`, `*.token` never enter the repository.

## Dependency on the package

The stateless `/mcp` endpoint enters `build_asgi_app`'s lifespan with the host.
Its verified device scope comes from a loopback request or a device-bound bearer.
The package writes the supplied channel (`remote-mcp`) to the ledger's `host` field.
The ledger's `channel` records how a spec was confirmed. Local web and HTTP MCP
share pending confirmation files, so the web gate in that configuration uses
0.11.0's `revit_bridge.mcp_app._DeviceGate` as well. Check the cross-entry-point
single-use test in `tests/test_remote_mcp.py` when updating the wheel.

Passive selection polling uses `get_selection_state_in_revit`. Verify selection identity and assistant-write provenance before attaching designer-selected elements. Chat sends raw elements, text, points in mm and images to the harness. Image bytes stay out of interaction logs, usage rows and SSE metadata.

Runtime attribute lookup across the host/package boundary:

- `WebSocketRevitClient.mention_cache_scope` returns (device ID, connection identity), or
  `None` when disconnected. The 0.10 picker looks up
  this exact name to keep cached inventories separate across devices and reconnects.

`pyproject.toml` requires `revit-bridge==0.14.0` and `revit-harness==0.1.2` from
PyPI. When the host needs a newer release, bump its constraint and
`uv lock`. No test counts the built-in packs or names the first one: compare a listing with
`tests/conftest.py` `builtin_pack_names()` (read from the installed wheel), and give a user pack in
a test a name no release ships (`count_walls`, not a `create_*` or `list_*` name).

## Commits

Prefix commit subjects with `revit-bridge-web: `. Before committing run `uv run pytest`,
`npm run build` and the key-pattern `git grep` from the workspace `AGENTS.md` (it must
print nothing; the pattern is deliberately not repeated here so this file cannot match it).
