# revit-bridge-web

Demo host for the `revit-bridge` package. Public repository: only `README.md`,
`CHANGELOG.md`, this file and `docs/api-v1.json` are documentation; design notes,
deployment details (domains, nginx, Cloudflare) and logs live in the private notes
repository.

## Build and test

```bash
uv sync                                  # backend deps (revit-bridge included)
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
chat is the one model loop (`env` sets `LLM_SINGLE_MODEL=1`: the tests written before the roles
describe it, and passing them unchanged is what shows the switch keeps it); `roles_env` gives the three roles
(`ROLES_ANALYST=on`, mode `roles_analyst`; the host's default is planner + supervisor, mode `roles`),
with `tests/fake_model.py` `RoleScriptedModel` answering each role from its own script
(`tests/test_roles.py`); `tests/test_chat_modes.py` covers the modes, the switches and the cloud rule.

## Layout

- `backend/main.py` - app factory, `/health`, `/config.json`, SPA serving, the `revit-bridge-web` console entry (`[project.scripts]`).
- `backend/api/bridge.py` - `/api/v1/bridge/*` (the v1 contract: snapshot, query, `mentions` (the chat's `@` picker: the package's `mention_candidates`), packs, specs (`/spec/reconcile` and `/spec/confirm` take the chat's `session_id` for the pick check), confirmed execution, evidence, and the workbench's `check` and `dry-run` (`code` or a draft `pack` + `values` filled by the package in memory, `render_draft`), `choices`, `tools/{name}/export`, `tools/import` (`PackYamlLoader`: no aliases)), the tool name check (`require_tool_name`), the built-in read-only rule (`is_builtin`, 409 `builtin_read_only`), the listing (`list_packs`: `builtin`, `origin`, local `directory`), the device header dependency, add-in WebSocket endpoint; `relay_router` (socket + device routes) is mounted in cloud mode only, `cloud_only_router` (404 `cloud_mode_only`) in local mode; `backend/api/devices.py` pairing and the request's device; `backend/api/errors.py` the `{error, message?}` responses.
- `backend/api/chat.py` - `/api/chat`, the host loop (SSE: tokens, `spec`, `execution`, `done`, and
  what the host did: `stage`, `tool`, `usage`; the optional `X-Run-Label` header); a message's
  `mentions` (the designer's picks) are checked with the package's `resolve_mentions` before any
  model call (`event: mentions` first; the verified ones as the package's `mention_block` after the
  designer's words, kept on the session). The request's `mode` (`single`, `roles`, `roles_analyst`,
  `auto` or a harness profile name) picks how the turn runs: `WebSettings.resolve_chat_mode` (a local host honours it, a cloud
  host only with the admin token; else `chat_mode_default`: the harness default if set, otherwise `roles`, or `single` with
  `LLM_SINGLE_MODEL=1`, `roles_analyst` with `ROLES_ANALYST=on`); `Turn.mode` goes on the turn's
  first `stage` event and every `llm_calls` row. With the roles the turn runs in role segments (`Turn.loop`,
  one per role; `message_roles`: the analyst (mode `roles_analyst`), then the planner for `query` / `tool`;
  `execution_roles`: the supervisor, then the planner on `retry`), each role with the package's
  `host_instructions(role=..., code=False)` directly. The planner adds `WORKBENCH_LINE`,
  the analyst adds `roles.ANALYST_WORKBENCH_LINE`, and the supervisor uses the package text. Each role has its own tools and the model
  `models_file.resolve(role, headers)` gives it; the analyst's digest is the package's
  `snapshot_digest` (`model_digest`: one snapshot per session and device scope, again after a
  reported run; a failed read waits a minute). `ROLES_PLANNER_TOOLS` (`route` / `all`) is a
  variant of the roles for measuring, `ROLES_ANALYST` (`off` / `on`) the default mode (`WebSettings`);
  `no_model` names the role without a model; the interaction log names each role that ran.
  `LLM_SINGLE_MODEL=1` (`WebSettings.single_model`) is the one loop as before the roles - system
  prompt from the package with `code=False, mentions=True`, plus `WORKBENCH_LINE` and all planner
  tools. An active plan uses the same configured model to review the current step and prepare the next card.
  A request with `bridge: false` uses the baseline prompt and no tools.
  `backend/api/model_tools.py` provides the six read-only tools, `set_plan`, `propose_spec` (saved tools
  only) and `ask_designer`. The last tool ends the turn with an inline `questions` event. An optional
  `answers` field in the next chat request submits the active form. The host validates and labels
  these answers before handing them to the planner. Typed messages follow ordinary routing;
  `backend/llm.py` the single OpenAI-compatible client, with function calling and token usage
  (`parse_usage`: the provider shapes; a count not reported is `None`, never 0), the provider
  options a models file entry sets (`api: responses` -> `stream_responses`, not streamed, the same
  items out; `max_tokens_param`, `reasoning_effort`, `timeout_s`) and `ProviderMemory` (a tool
  call's provider keys - Gemini's `extra_content` - and a responses reply's output items, per
  session, back to the same endpoint and model only; a key two different replies share is unusable,
  so is a value over `MEMORY_VALUE_MAX`; at most `MEMORY_CALLS`, trimmed with the history by
  `Session.add` via `retain`, skipped when a trim leaves no user message); the default output limit
  `DEFAULT_MAX_TOKENS` (16384, read at call time), replaced by `LLM_MAX_TOKENS` (`WebSettings.llm_max_tokens`,
  passed as `ModelTarget.max_tokens` by `models_file.resolve` for every call whose entry sets none);
  an empty reply at the output limit is an `OutputLimitError`, which `chat.Turn.limit_notice` turns
  into the turn's `error` detail (role, model, limit, what is still there - `Turn.card`, the reported
  run, the untold planner after the supervisor's limit - and `limit_advice`, which depends on
  `ModelTarget.browser_model` / `entry_max_tokens`) - every role, no repair, no fallback. Without
  a models file or library selection the default requests and streams are byte for byte the record in
  `tests/default_path_golden.json` (`tests/test_default_path.py`). The V3 request hashes live in
  `mention_picker_16384` and `mention_picker_4096`. Streams are also compared to the frozen
  `max_tokens_4096` record from aa5556c, allowing only the 0.10 tool catalogue size and preview
  in the single-loop listing;
  `backend/session.py` (history, the session's fixed system prompt and role prompts, the turn
  counter, the verified picks per device scope, the roles' open task, digests per device scope,
  pending verdict and the spec `/spec/confirm` confirmed with the session until its run is reported,
  the `provider_memory`); `backend/mention_check.py` the `unknown_mention` check of a spec's
  `mention` evidence against the session's picks (the model's `propose_spec` and `reconcile`, the
  HTTP spec routes; `/spec/confirm` also reads the picks again, `recheck_picks` in `bridge.py`).
- `backend/harness/` - `handoffs.py` the role table, the route -> tools map (`ROUTE_TOOLS`, `SUPERVISOR_TOOLS`; a call
  outside it is `tool_not_offered`, never run), the hand-offs (`analyst_message`, `planner_message`,
  `retry_message`, `supervisor_message`), the parsing of the analyst's and the supervisor's JSON
  (`parse_routing`, `parse_verdict`, one repair call, then `FALLBACK_ROUTING` / `fallback_verdict`),
  the verdict held to the package's (`enforce` on the raw result: validator failed or no success
  is never `done`, a run that succeeded is not sent back, a refusal by nature - `refusal_kind`, read
  from the package's fields - is never `retry`, at most `MAX_RETRIES` in a row), the caps of
  everything a model or the session gets of a result (`clip`, `execution_summary`,
  `supervisor_message`: `MESSAGE_KEEP` = the one loop's `EXECUTION_KEEP`) and the session's open
  task (`RoleTask`, `next_task`: only a `tool` routing opens one);
  `backend/roles.py` re-exports the chat role names and hand-offs.
  `names.py` defines the role names and model inheritance, and `spec.py` records each role's name,
  package role, host lines, tools, output format, parser, tool-round limit, streaming, history and
  inheritance in a `RoleSpec` in `REGISTRY`. `Turn.run_role` uses the spec to call `Turn.loop` for
  each chat role and repair an invalid JSON hand-off once.
  `reviewer_message`, `parse_review` and `review_note` carry a ready planner card to the optional
  reviewer and its requested fix back. `Turn.review_card` nests its stage inside the planner's.
  `Turn.scout` runs between the analyst and planner in profiles that enable it. Its hand-offs
  are `scout_message`, `parse_scout` and `scout_line`.
  `Turn.looker` describes visible pictures before a text-only planner. Its hand-offs
  are `looker_text` and `looker_line`.
  `profiles.py` reads `harness.yml`, defines the built-in and file profiles, and publishes the
  profile catalogue in `/config.json` under `features.harness`. `backend/config_file.py` reads
  deployment YAML for both the harness and models files.
- `backend/api/usage.py` - `GET /api/usage`, `/api/usage/runs` (totals per run label, the run's chat `mode` (`mixed` for more than one), and `by_role`: the same per role and model): the `llm_calls` rows read back.
- `backend/workflow_text.py` serves `POST /api/v1/bridge/workflows/optimize-text` in `backend/api/workflows.py` by sending draft wording, step identifiers, labels and parameter names to the optimizer and returning suggestions for review.
- `backend/sketches.py` keeps plan and orthographic 3D capture frames per device for 30 minutes in the bounded `SketchStore`. The page receives the view kind and available levels. The frame stays on the host. `bridge.py` passes the strokes and optional projection level to `revit_bridge.sketch`. `chat.py` resolves them again and appends `sketch_block`. A picture validated by `checked_png` joins the session captures after the turn lock is acquired and is available to the planner on that turn. `components/task/SketchPad.tsx` and `sketch.ts` display the package's open or closed lines and snap targets.
- `backend/relay.py` - `DeviceRelay` / `WebSocketRevitClient` (same surface as `RevitClient`).
  Its optional `mention_cache_scope` identifies the live connection for the package's picker cache.
- `backend/localguard.py` - the request guard of a local host (proxy headers, Host, peer, Origin of writes).
- `backend/skill_store.py`, `backend/log_store.py` (interaction logs and the `llm_calls` table: one row per model call, no text, no key), `backend/config.py`, `backend/models_file.py` (startup validation, the file and saved model library, per-role selections, optimizer and reviewer fallback, `resolve(role, headers)` -> `ModelTarget` and the model features in `/config.json`), `backend/upgrade.py` (0.1 data-volume repair at startup).
- `frontend/src` - Vite + React; `config.ts` loads `/config.json` before render (`features.chatModes` / `chatModeDefault` feed `components/task/chatMode.ts` and the task page's `ChatModeSelect`: the pick in `localStorage`, sent as `mode` by `flow.ts`); pages in `components/pages` (`route.ts`: `/capabilities/workbench` opens the Capabilities page's workbench, every other path the tabs); `components/hostv2/trace` the tool timeline and the token panel, fed by `components/task/flow.ts` (each reply keeps its `stage` / `tool` / `usage` events); `components/hostv2/workbench` the workbench component (editor, check, dry run, save, run, the tool list; every call through the `WorkbenchApi` it is given, types in `types/hostv2.ts`), `api/workbench.ts` its one HTTP client, `components/capabilities/WorkbenchPage.tsx` the page that wires them (with `workbenchRun.ts`: Run runs the saved tool through the spec card); `components/hostv2/mention` the mention input (the `@` picker; `ElementPreview.tsx` and `shape.ts` draw the rough 3D shape of the element the picker is on, from `GET /mentions/preview`), used by `components/task/ChatPanel.tsx`, fed by `components/task/mentions.ts` (`GET /mentions`, 10 s timeout; the picks' statuses from `event: mentions`). The harness catalogue supplies profile descriptions and optional model selectors, and the reply flow keeps reviewer notes with their cards or at the send-back position. The trace nests harness stages, and the token panel splits a role row by model only where an extra role's usage is counted; built-in streams render as before.
- `frontend/src/components/connect/ModelPopover.tsx` - header model picker and the role selectors shared with Settings.
- `backend/api/settings.py` serves the masked model settings and `POST /api/v1/settings/models/discover` for the library form.
- `bench/` - the token bench (`python -m bench`; `bench/tests` run with `uv run pytest`). `--mode`
  (default `auto`) goes as the chat mode with every request; the bench records it (`chat_mode`), the
  host's default and the modes its turns ran in (`chat`), and how it fed results back
  (`feedback_policy`) and confirmed ready proposals (`confirm_policy`; `--confirm once`, the
  unattended mode: one "yes" when the host's tool events show a ready `reconcile` and no
  `propose_spec`, `runner.waits_for_confirmation`; `compare` notes a difference in either).
  `bench/tasks.yml` compares static values in `expect.params` and verified mention evidence in
  `expect.pick_params` (parameter name to zero-based mention index).
  `bench/tasks-supervisor.yml`: tasks whose fixed execution result failed (a task's own
  `execution`), to measure the report step and the supervisor's send-backs.
- `tests/` - pytest, with `tests/fake_revit.py` (a TCP stand-in for the add-in; no import from the package's tests) and `tests/fake_model.py` (a scripted OpenAI-compatible model behind `httpx.MockTransport`; it returns usage in each provider's shape, `USAGE_SHAPES`); `Dockerfile`, `docker-compose.yml`, `docker-entrypoint.sh`, `.env.example`.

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
  the optimizer, reviewer and looker inherit the planner's resolution and the scout inherits the analyst's.
- Read `HARNESS_FILE` (default `DATA_DIR/harness.yml`) once at startup. A missing default file
  leaves the built-ins in effect. A missing explicit file, aliases, duplicate keys, unknown fields,
  invalid values and enabling an unimplemented role refuse startup. Diagnostics identify the
  file, field and problem and omit values. Keep extra role names out of `ALL_ROLES` and `REGISTRY`
  until their implementations exist.
- `Turn.mode` is the profile name on the first stage event and every call row. Branch on
  `Turn.profile.base` for behavior. With the bridge disabled, use the built-in single profile.
  A planner retry after an enforced supervisor verdict, a JSON role's one repair and the next
  planner call after a reviewer send-back may use `models_file.resolve_entry`.
  A workflow step or a continuation after done uses its usual target.
  An escalated repair stays in the open stage, whose events keep the role's normal model, while
  the `usage` event and `llm_calls` row record the model used for the call.
  Output exhaustion ends the turn immediately.
- Review accepted planner cards before auto-execution in profiles that enable the reviewer. Saved
  workflow cards bypass review. Reviewer model failures release the card. An interrupted review,
  including a budget or output limit, keeps the previous proposal and records `card_withheld`.
  Send back at most once, only with another planner tool round and call budget available, closing outstanding calls.
  Reviewer prompts, replies and repairs stay outside the session history.
- For a parsed analyst route requesting facts for the planner, the scout may use only
  `get_project_snapshot` and `query`, and its transcript stays outside session history and provider memory.
- The looker has one tool-free call. Keep its pictures out of session history and provider memory.
  Store its quoted description in the planner's user message and replay that message verbatim.
- `Turn.loop` checks the profile budget immediately before dispatch. The round counter and
  monotonic time from turn creation cover all roles, repairs, and auto-run reports in one SSE
  stream. A reached limit closes the stage and emits the localized error with the retained state.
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
- The model in the chat writes no code: no `get_guidance`, no skills in the prompt, `propose_spec`
  refuses `execute_code`. Code is tried and saved as a tool by a person on the workbench.
- The designer's picks (`@level`, `@type`, `@link`, `@element`): what to offer, whether a pick exists and the
  text the model gets all come from the package (`revit_bridge.mentions`). The host only keeps the
  verified items on the session and compares a spec's `mention:` evidence strings and values with
  them (`backend/mention_check.py`: a decimal ID for elements, a label or name for links, a name
  for levels and types), per device scope; `/spec/confirm` reads the bound picks again with the package before a
  token. The page sends only `{kind, id}`.
- Every tool name from a request or from the model goes through `require_tool_name` (ASCII
  letters, digits and `_`, at most 100 characters, no Windows device name) before any `ToolStore`
  call. The package fills draft packs in memory through `ToolStore.render` on the host's
  `DraftStore`. The package handles escaping and substitution.
- The host never sets the package's data variables: without a container the user tools are the
  package's per-user directory, shared with its MCP server. Listings are read from disk on every
  call (no cache). The 0.1 repair at startup touches only `DATA_DIR/capabilities`.
- Keys and request headers never reach an SSE event or `llm_calls`; a token count the provider
  did not report stays `null` everywhere (events, table, `/api/usage` sums, the page's totals).
- Within a chat session the system prompt and the tool definitions go out byte for byte the same
  on every call and come first; anything that varies belongs in later messages. With the roles this
  holds per role (and per route for the planner): roles pass structured hand-offs, never each
  other's prompts or transcripts, and a role's messages are only ever appended to.
- The package supplies role texts, model digests, selections and validator verdicts. The host
  adapts card instructions, routes turns, validates form answers and enforces the supervisor's verdict.
  The single-loop and role-based modes share the inline card and form protocol. Keep the existing
  golden scenarios' streams identical to aa5556c and compare requests against the V3 sections.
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

Passive selection polling uses only `get_selection_state_in_revit`. A planner's
`ask_selection` starts the watch in the visible page. Validate the device,
document, selection stamp and assistant-write provenance before recording picks.
The watch and cancel endpoints continue to accept the earlier requests.

Capture bytes live in the session's bounded in-memory capture store. The
`view_image` event carries them to the page. Direct planner context frames are
anchored after existing messages. Never put image data into session history,
provider state, the ledger, usage or logs. The `capture_context` event describes
delivery. The `missing_tool` event contains navigation choices and the original
designer brief. A click opens the destination locally.

Historical selection and workflow goldens retain their original bytes. The
`trial_fixes_4096` and `trial_fixes_16384` request deltas cover the updated
`ask_selection` tool description. The single-step and multi-step SSE goldens
still apply.

`backend/api/workflows.py` exposes the package workflow store. `backend/workflow_run.py`
binds a designer invocation to a plan and resolves its cards. The `workflows_4096` and
`workflows_16384` golden deltas cover the additional planner function `use_workflow`.

Runtime attribute lookup across the host/package boundary:

- `WebSocketRevitClient.mention_cache_scope` returns (device ID, connection identity), or
  `None` when disconnected. The 0.10 picker looks up
  this exact name to keep cached inventories separate across devices and reconnects.

`pyproject.toml` requires `revit-bridge==0.14.0` from PyPI; `uv.lock` pins the exact
release (0.14.0). When the host needs something newer, bump the constraint and
`uv lock`. No test counts the built-in packs or names the first one: compare a listing with
`tests/conftest.py` `builtin_pack_names()` (read from the installed wheel), and give a user pack in
a test a name no release ships (`count_walls`, not a `create_*` or `list_*` name).

## Commits

Prefix commit subjects with `revit-bridge-web: `. Before committing run `uv run pytest`,
`npm run build` and the key-pattern `git grep` from the workspace `AGENTS.md` (it must
print nothing; the pattern is deliberately not repeated here so this file cannot match it).
