# llm-motherboard

This project was born out of a frustration of juggling multiple different LLM subscriptions across multiple projects. This containerised application allows managing several different LLM subscriptions and their routing from one location, exposed as an API on the local network.

## Using the motherboard from a project

The motherboard exposes OpenAI (`/v1/chat/completions`, `/v1/responses`), Anthropic (`/v1/messages`) and Gemini (`/v1beta`) compatible APIs on its dashboard port (`8319`, e.g. `http://localhost:8319/v1`). Point every client there: requests are relayed to the internal gateway with skills and other motherboard features applied. The gateway port (`8317`) is internal and should not be used by clients. The motherboard never reaches into projects; a project opts in by connecting to it.

### Components

Projects plug into the motherboard as components, which the motherboard and anything using its API can then control. The motherboard never connects to a project; a project connects out to it and stays plugged in until it disconnects.

Enable the component hub in the config:

```yaml
components:
  port: 8319
  file: /data/components/components.yaml  # optional; see below
```

Every component lives in one YAML file that you can mount, back up, or keep in
version control: connected projects, HTTP/MCP/web app integrations (with their
header secrets), the browsers web apps use, summaries, and the chosen summary
model.

For the FRD deployment, this is visible on the host at
[`examples/frd/data/components.yaml`](examples/frd/data/components.yaml), mounted
into the container at `/data/components.yaml`. The SQLite database is at
`examples/frd/data/chat-history.sqlite`, mounted at `/data/chat-history.sqlite`.
This is the persistent folder for the app: chats, integrations, auth state,
component definitions and backups all live under `examples/frd/data/`. The default is
`components.yaml` next to `history.path`; with no history file, components are
in memory only. The hub saves the file on every change and validates it at
startup (an invalid file stops the hub). Edits take effect on restart. It is
replaced atomically, so in Docker mount its directory, not the file. Data that
earlier versions kept in the history database moves into it on first start.

```yaml
projects:
  frd-tool: {root: /home/workspace, allow: [exec, read], connected_at: 1765000000.0, disconnected_at: null}
integrations:
  datadog:
    type: http
    base_url: https://api.datadoghq.com/api/v1/
    headers: {DD-API-KEY: "..."}
  datadog-ui:
    type: webapp
    url: https://example.datadoghq.com/
    browser: chrome
browsers:
  chrome: {url: "http://127.0.0.1:9222", timeout: 30}
summaries:
  frd-tool: {summary: "...", model: claude-sonnet, ...}
settings:
  summary-model: claude-sonnet
```

The file contains secrets and is written owner-only (`0600`).

Open `http://localhost:8319/` for the Motherboard dashboard and sign in with a
client API key. Its shared navigation currently includes **Overview**
(`/#/overview`) and **Components** (`/#/components`). Overview summarizes live
connections; Components shows project names, roots, permissions, and connection
times, plus a copyable install command using the signed-in API key and dashboard
address. The key is masked by default; **Show API key** reveals it temporarily,
and **Copy** always copies the real command. Navigating away, hiding the tab, or
signing out hides the key again. The copied command contains the key; treat clipboard contents
and shell history as sensitive. Both pages refresh every five seconds and share
one sign-in session. The key
stays in memory only and is cleared on sign-out or page reload. Publish the
component port when running in Docker. Use a trusted network or HTTPS reverse
proxy when accessing the dashboard remotely, since its built-in server uses HTTP.

The **Integrations** page (`/#/integrations`, with old `/#/setup` links redirected)
connects the bundled VS Code Chat extension to the motherboard. Download the
VSIX and connect once. The extension sends every request to the motherboard's
`/v1` proxy on the dashboard address (the component port), never to the gateway
port, so skills and other motherboard features always apply.
Integrations are client-level, not project-level: no component, project path,
workspace URI, or permissions are needed.

Components also lets you choose a component name and read-only permissions
before copying its connection command.

### Component types

There are four kinds of component; they share one name namespace (creating
one with a name another kind already uses returns `409`) and all appear in
`GET /components` with a `type` field:

| Type | What it is | How it is added | Model tools |
| --- | --- | --- | --- |
| `shell` | A project directory | Connects out with `connect.sh`; listed as disconnected when it goes away, until forgotten | `list_files`, `read_file`, `component_exec` |
| `http` | An HTTP/REST API | Defined on the hub | `http_request` |
| `mcp` | A remote MCP server (Streamable HTTP) | Defined on the hub | `mcp_call`, `mcp_list_tools` |
| `webapp` | One web app (e.g. Datadog), read-only, through a browser signed in to it | Defined on the hub | `webapp_tabs`, `webapp_read`, `webapp_open` |

A web app owns its configuration: URL, description, named browser and
`keep_open`. Models see only that app's tabs (same origin as its URL), read
their text, and open pages by path relative to the URL. With `keep_open: true`
the hub checks every minute and opens the app's URL if no tab is on the app;
closing its last tab reopens it, so turn the option off to close it for good.

To stay signed in, set `sign_in_path` (e.g. `/account/login`): a tab on that
path counts as signed out. With `sign_in_button` (its exact label, e.g.
`Log in with SAML`) the hub clicks that one button so company single sign-on
can finish. It clicks once per sign-out and never types; if sign-in stalls at
a password or MFA prompt, or the button is missing, it posts once to the
`web-apps` board channel and shows the status on the dashboard until you sign
in. Clicking is the only action the hub takes in the browser, and models
cannot trigger it.

A `curl` block turns on a proxy at `/webapps/<name>/<path>`: any method,
headers and body sent there go to the app's URL as the signed-in user, and the
response comes back unchanged. The block says which browser request to copy the
session from: `page` (a path to load), `path` (an API path the page calls),
`headers` (names to copy, e.g. `cookie`), and optional `cacert`. The hub opens
the page, copies those headers from the first matching request, keeps them in
memory, replaces any sent with the same names, and copies them again once when
the app answers 401 or 403. `Set-Cookie` is not relayed, so callers never see
the session. Copying from a live request, not the browser's cookie store, is
needed because some apps (e.g. Splunk) also check headers and cookies only that
request carries.

The proxy takes a client API key or a connected component's token; component
shell commands get these as `MOTHERBOARD_URL` and `MOTHERBOARD_TOKEN`:

```sh
curl -X POST "$MOTHERBOARD_URL/webapps/splunk/en-GB/splunkd/__raw/services/search/jobs/export" \
  -H "Authorization: Bearer $MOTHERBOARD_TOKEN" -d search='search index=main | head 5' -d output_mode=json
```

Remove the `curl` block to turn the proxy off for an app.

Browsers are defined once under `browsers` (Chrome's DevTools URL,
started with `--remote-debugging-port=9222`, plus a timeout) and shared by web
apps; models never see them, and one in use cannot be deleted. The hub must
reach the DevTools port (e.g. with host networking). That port controls the
whole browser, so never expose it beyond the host; a dedicated Chrome profile
keeps other sessions out of reach.

The Components page has one tab per type: **Projects** (`shell`, with the
install command, summary model and connected projects), **HTTP APIs** (`http`,
`/#/components/http`) and **MCP servers** (`mcp`, `/#/components/mcp`). `http`
and `mcp` components (integration components) are added on their tab, or
through the API (client key):

- `GET /integrations/components` — list (header values masked as `"***"`)
- `POST /integrations/components` — create, e.g.
  `{"name": "github", "type": "http", "base_url": "https://api.github.com/",
  "headers": {"Authorization": "Bearer …"}, "description": "GitHub REST API",
  "allow_methods": ["GET"], "timeout": 30}` or
  `{"name": "docs", "type": "mcp", "url": "https://mcp.example.com/mcp",
  "headers": {…}, "description": "…", "timeout": 30}`
- `PUT /integrations/components/<name>` — partial update; a header value of
  `"***"` keeps the stored value, and a `headers` object replaces the set.
  Stored header values are bound to the URL's origin (scheme, host, port):
  changing `base_url`/`url` to another origin drops them, and `"***"` is then
  rejected (`400`) — re-enter the values. Path-only changes keep them.
- `DELETE /integrations/components/<name>`
- `POST /integrations/components/<name>/test` — `http`: `GET` the base URL and
  report its status; `mcp`: initialize and list tools, reporting the count.
  Returns `{"ok": true, ...}` or `{"ok": false, "error": "..."}`.

In `GET /components` they report `allow: ["http"]` / `["mcp"]` and their URL as
`root`. URLs must be `http`/`https`; `allow_methods` is a subset of
GET/POST/PUT/PATCH/DELETE (default `["GET"]`); `timeout` is 1–300 seconds
(default 30).

**HTTP APIs.** `http_request(component, method, path, query?, body?, headers?)`
returns the status, the `content-type` (and `location`) response headers, and up
to 20 KB of body text. The path must be relative and stay under the base URL:
absolute URLs, other schemes, `//host` paths, and `..` segments (also encoded)
are rejected, and the joined URL is re-checked for scheme, host, and path prefix.
Redirects are not followed, so configured headers never reach another host.

**MCP servers.** The hub speaks the Streamable HTTP transport (JSON-RPC over
`POST`, replies as JSON or `text/event-stream`). On first use, and on **Test**
or `mcp_list_tools` with `refresh`, it runs `initialize` →
`notifications/initialized` → `tools/list` (following `nextCursor`), keeps the
`Mcp-Session-Id`, and sends it plus `MCP-Protocol-Version` on later requests; an
expired session (`404`) is re-initialized once. The system prompt lists each
MCP component's cached tools with a one-line description and compact argument
list (capped); building it never waits on the network — without a cached list
the hub fetches it in the background (one fetch at a time, failures backed off
for 60 s) and tells the model to call `mcp_list_tools` for that turn; `mcp_list_tools` returns full input schemas. `mcp_call` returns the
result's content flattened to text (images and resources as `[image …]` /
`[resource uri]`, capped at 20 KB) with `isError`.

**Briefings.** HTTP and MCP components are never summarized; their description
(plus the MCP tool list) is what models see. Web apps get a capabilities summary
(see [Component summaries](#component-summaries)), falling back to the
description until one exists.

**Security notes.**

- Header values (API keys, tokens) are stored in the components file, and are
  added server-side to every request. They are never
  returned by the API, shown in the dashboard, or sent to models; a server
  echoing one back has it replaced with `***`. Model-supplied headers cannot
  override configured ones.
- In dashboard chat every integration component is available, as with shell
  components. Long-running agents only see the components in their
  `components` list. For `http` components, `GET` needs only that; any other
  allowed method also needs the component in `exec_components` (the
  dashboard's **Allow non-GET** toggle). `mcp` components need only to be in
  `components`: what an MCP tool does is the MCP server's responsibility, so
  only add servers whose tools you are comfortable letting agents run
  unattended.

### VS Code provider

VS Code Chat is managed from the Integrations page. Download the VSIX and
install it once in your local VS Code from a local (non-remote) window; in a
remote window, **Install from VSIX** installs into the remote instead. It adds itself to the user setting
`remote.defaultExtensionsIfInstalledLocally`, so VS Code copies it into SSH,
WSL, and dev container windows, where it runs next to Copilot Chat. Reload a
remote window when prompted. From inside containers, a `localhost` gateway
address falls back to `host.docker.internal`.
VS Code sees one **LLM Motherboard** provider with
every model currently available from the gateway and routes the selected model
through the motherboard's `/v1` proxy. The extension also registers the hub's
MCP server, so VS Code chats get the same tools and context as dashboard chats
(enable the **LLM Motherboard** tools in the chat tool picker). Connections saved with
a gateway address are switched to the motherboard's `/v1` automatically.
Select **Connect LLM Motherboard** once to authorize the VS Code profile. The
app creates a short-lived, one-use pairing ticket;
the API key is never put in the VS Code link. VS Code confirms the transfer and
stores the key in SecretStorage. The extension refreshes the gateway model
catalog for each chat request, so newly available models do not require
reconnecting. See
[`vscode-extension/README.md`](vscode-extension/README.md) for details.

Browser security does not allow the web app to silently install extensions, so
the initial VSIX installation remains a VS Code action. Choose models in VS Code.
The extension's key and connection state are local to the
VS Code profile and do not sync across machines.
The VS Code deep link contains only the hub address and a temporary pairing
code, never the API key.

Plug a project in by running this from its root (requires `bash` and `curl`):

```sh
curl -fsSL -H "Authorization: Bearer <CLIENT_API_KEY>" http://localhost:8319/connect.sh | bash
```

Optional flags (`... | bash -s -- --name api --read-only`):

- `--name <name>`: component name, defaults to the folder name.
- `--allow exec,read,write` (the default) or `--read-only`: what the motherboard may do.

Press Ctrl-C to unplug.

The connector keeps running through temporary motherboard outages and
re-registers automatically if the motherboard restarts. A component explicitly
disconnected from the dashboard or API still exits and must be started again.

Connected components are controlled with the client API key:

| Request | Action |
| --- | --- |
| `GET /components` | List connected components |
| `POST /components/<name>/exec` with `{"command": "...", "timeout"?: 120}` | Run a shell command in the project root; returns `exit_code` and `output`. Without `timeout` it runs until it finishes |
| `GET /components/<name>/files?path=<path>` | Read a file (relative to the project root, or absolute) |
| `PUT /components/<name>/files?path=<path>` | Write the request body to a file |
| `DELETE /components/<name>` | Disconnect the component |

### Component summaries

Each component can have a short Markdown summary that tells any model or agent
what the component is and what it enables: what the project is, the capabilities
reachable through it, key entry points and build/test/run commands, and caveats.
Summaries are stored by component name in the history database, so they survive
disconnects and motherboard restarts. They are generated from a compact snapshot
gathered through the component itself (top-level file listing plus the first few
KB of README, `pyproject.toml`, `package.json`, `Cargo.toml`, `go.mod`,
`Makefile`, `Dockerfile`, `compose.yaml` when present), so the component must
allow `read`. Skills are not applied to summary generation.

Web apps are summarized from a survey of their start page (the `curl` block's
`page`, else the app URL): the hub opens it in the browser for 10 seconds, notes
the app's own API requests as method and path (query values dropped, headers
never kept), reads the page text, and closes the tab. The summary lists what a
model can find there and, for proxied apps, the useful endpoints. Editing the
web app marks its summary stale, and deleting it removes the summary. Web app
summaries appear in the web app table and in the chat prompt.

Dashboard chat includes each connected component's summary excerpt in its system
prompt, and the Components page shows the summary, a **Stale** badge, when and
with which model it was generated, the last error, and a **Regenerate** button.

A summary becomes stale (`dirty`) when:

- the connector reports a new content fingerprint (it hashes `git rev-parse HEAD`
  plus `git status`/diff, or file names, sizes and mtimes outside git, every 60 s
  in the background and sends it with registration and job polling);
- a `write` job succeeds or any `exec` job runs through the motherboard;
- anyone calls `POST /components/<name>/summary/dirty`.

Automatic summaries are **off by default**, because generating one sends project
files (README, manifests, file listing) or web app page text to a model. Enable them by setting
`summary-interval` (e.g. `summary-interval: 300`); then a background scheduler
regenerates missing or stale summaries of connected components and web apps one at a time,
using the first configured client API key. `POST /components/<name>/summary`
works either way. Changes reported while a summary is being generated keep it
stale, so it is regenerated on the next run. A component
whose generation failed is retried at most every 15 minutes; a failed generation
keeps the previous summary and records the error.

| Request | Action |
| --- | --- |
| `GET /summaries` | All stored summaries, including disconnected components |
| `GET /components/<name>/summary` | One stored summary (`404` if never summarized) |
| `POST /components/<name>/summary` with optional `{"model": "..."}` | Regenerate now and return the summary |
| `POST /components/<name>/summary/dirty` with optional `{"reason": "..."}` | Mark stale; accepts the client API key or the component's own token |
| `GET /summaries/settings` | The selected summary model, the config fallback, and which one is in effect (`source`: `dashboard`, `config` or `catalog`) |
| `PUT /summaries/settings` with `{"model": "..."}` | Select the summary model (`null` resets to the config/catalog default) |

`GET /components` entries also include `summary` (≤ 300-character excerpt),
`headline`, `dirty`, `summarized_at`, `summary_model` and `summary_error`.

The summary model is chosen in this order: the `model` sent with
`POST /components/<name>/summary`, the **Summary model** selected on the
dashboard's Components page (stored in the components file), the
`summary-model` config key, and finally the first gateway model in sorted order.

```yaml
components:
  port: 8319
  summary-model: claude-sonnet-4-5   # optional; default: first gateway model (sorted)
  summary-interval: 300              # seconds between scheduler runs; default 0 (off)
```

### Conversation tracking

Every model conversation that goes through the motherboard is listed on the
dashboard's **Chat** page, grouped under dividers by origin:

- **Motherboard** – chats started on the dashboard (editable).
- **Integrations** – recorded from requests relayed by the `/v1` and `/v1beta`
  proxy (OpenAI chat completions and Responses, Anthropic messages, Gemini
  `generateContent`). Each shows the client it came from: the
  `X-Motherboard-Client` header (the VS Code extension sends `VS Code`),
  otherwise the `User-Agent`. Clients resend the whole conversation on every
  request, so follow-up requests update the same entry.
- **Agents** – transcripts of agent runs (managed on the **Agents** page).

Recorded and agent conversations are read-only. Only the newest 500 recorded
conversations are kept; send `X-Motherboard-Record: off` to skip recording a
request. `GET /history` returns each conversation's `source` (`motherboard`,
`integration` or `agent`) and `client`.

### One chat context everywhere

Every chat on the motherboard gets the same context, built in one place
(`hub.chat_context(author)`):

- **Tools**: component tools (`list_files`, `read_file`, `component_exec`),
  integration tools (`http_request`, `mcp_call`, `mcp_list_tools`) and the
  messageboard tools (`board_list`, `board_read`, `board_post`).
- **System text**: how to use those tools, component summaries, MCP tool
  listings, the messageboard instructions with the chat's board identity, and
  the enabled skills.

Dashboard chats (`chat:<conversation-id>`) and agent runs (`agent:<run-id>`)
run the tools inside the hub. Outside clients get the same tools from the hub's
MCP server at `POST /mcp` (Streamable HTTP, stateless, client API key), and their
client runs the tool calls. They post to the board as `client:<name>`, where
`<name>` comes from `X-Motherboard-Client` or the `User-Agent`. The VS Code
extension registers this server automatically.

When a proxied request offers the hub's tools (any tool name ending in
`board_post`, e.g. VS Code's `mcp_..._board_post`), the proxy adds the full
system text. Requests without them get only the skills, so models are never
told about tools they cannot call. Other MCP clients can use the server too:

```json
{"type": "http", "url": "http://<host>:8319/mcp",
 "headers": {"Authorization": "Bearer <CLIENT_API_KEY>"}}
```

### Skills

Skills are reusable Markdown instructions applied to model requests that go
through the motherboard. By default they are stored in the history database.
Set `skills.dir` to store them as files instead, e.g. a directory bind-mounted
next to your `compose.yaml` so it can be version-controlled:

```yaml
skills:
  dir: "/skills"   # mount ./skills:/skills in compose
```

Each skill is `<dir>/<name>.md`: optional YAML front matter (`description`,
`enabled`, default `true`) followed by the instructions. Files are read on every
request, so edits on disk (or a `git pull`) apply without a restart. Files the
dashboard writes are world-writable so the host user can edit them. When
`skills.dir` is set, skills still in the database are moved into it once (an
existing file with the same name wins).

```markdown
---
description: Python style
enabled: true
---
Use type hints.
```

Manage skills on the dashboard's **Skills** page (`/#/skills`) or via the API
(client API key required):

| Request | Action |
| --- | --- |
| `GET /skills` | List skills |
| `POST /skills` with `{"name", "description", "instructions", "enabled"}` | Create a skill (`name`: `[A-Za-z0-9._-]{1,64}`, unique; instructions ≤ 32 KB) |
| `GET /skills/<name>` | Get one skill |
| `PUT /skills/<name>` with any of `description`, `instructions`, `enabled` | Update a skill |
| `DELETE /skills/<name>` | Delete a skill |

Enabled skills are merged into one system prompt for every model request that
goes through the motherboard: dashboard chat, agents and connected clients such
as the VS Code extension. The motherboard proxies `POST /v1/chat/completions` (skills merged
into the leading system message), `POST /v1/messages` (merged into the Anthropic
`system` string or block list), `POST /v1/responses` (merged into
`instructions`), Gemini `POST /v1beta/models/<model>:generateContent`,
`:streamGenerateContent` and `:countTokens` (merged into `systemInstruction`),
and `GET /v1/models` / `GET /v1beta/models` to the gateway. Streaming responses are
relayed as they arrive, and upstream errors keep their status. Authenticate with
`Authorization: Bearer <key>`, `x-api-key: <key>`, `x-goog-api-key: <key>` or
`?key=<key>` (Gemini clients). Send
`X-Motherboard-Skills: off` to skip skills for one request; the
`X-Motherboard-Skills-Applied` response header reports how many were applied.

```sh
curl -X POST http://localhost:8319/skills -H "Authorization: Bearer $KEY" \
  -d '{"name":"python-style","description":"Python code","instructions":"Use type hints."}'
curl -N http://localhost:8319/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -d '{"model":"<model>","stream":true,"messages":[{"role":"user","content":"Hi"}]}'
```

Configure every client (VS Code, CLIs, SDKs) with the motherboard address
`http://<host>:8319/v1` (Gemini: base URL `http://<host>:8319`). The gateway
port is internal: anything calling it directly bypasses the motherboard. Once no
client uses it, stop publishing it (or bind it to `127.0.0.1`) in Compose.

### Messageboard

The messageboard lets agents, models, components and people coordinate through
named channels of Markdown posts. Channels (`[A-Za-z0-9._-]{1,64}`) are created
on their first post. A post is
`{id, channel, author, content, reply_to, metadata, created_at}`: ids increase
monotonically across the board, `content` is Markdown (≤ 16 KB), `reply_to` is
an earlier post id in the same channel, and `metadata` is an optional JSON object
(≤ 4 KB). Authors are free-form identities (`[A-Za-z0-9._:@-]{1,64}`) such as
`agent:researcher`, `chat:<conversation-id>`, `component:api` or `user`. Posts
are stored in the history database. Each channel keeps its newest 1000 posts.

Requests need the client API key. Components can also read and post with their
own token by sending `X-Component-Name: <name>`. Their posts always use the
author `component:<name>`.

| Request | Action |
| --- | --- |
| `GET /board` | List channels with `post_count`, `last_post_id`, `last_post_at`, `last_author` |
| `GET /board/<channel>?after=<id>&limit=<n>&wait=<seconds>` | Posts in ascending order. With `after`, returns the oldest `limit` posts newer than that id. Without it, returns the newest `limit` posts (default 50, max 200). With `wait`, long-polls (capped at 25 s) until a post arrives, otherwise returns `[]` |
| `POST /board/<channel>` with `{"content", "author"?, "reply_to"?, "metadata"?}` | Create a post (`201`). `author` defaults to `user` |
| `DELETE /board/<channel>` | Delete a channel and all of its posts (client key only) |
| `DELETE /board/<channel>/<id>` | Delete one post (client key only) |

Every chat gets three messageboard tools (see
[One chat context everywhere](#one-chat-context-everywhere)), even when no
component is connected. `board_list()` lists channels. `board_read(channel,
after?, limit?)` returns at most 20 posts. `board_post(channel, content,
reply_to?)` creates a post. Inside the
hub, call `hub.run_board_tool(author, name, arguments)` to run the same tools
under any identity, or use `hub.board` (`MessageBoard`: `post`, `read`,
`wait_for_posts`, `channels`). `hub.board_tools()` returns the tool definitions.
The dashboard **Board** page (`/#/board`) shows channels and live posts, and
lets you post as `user`.

```sh
curl -X POST http://localhost:8319/board/research -H "Authorization: Bearer $KEY" \
  -d '{"content":"Starting on the **auth** refactor","author":"agent:planner"}'
curl "http://localhost:8319/board/research?after=0&wait=25" -H "Authorization: Bearer $KEY"
```

### Long-running agents

Give an agent a goal and let it work unattended. An agent run uses the same
model/tool loop as dashboard chat, with skills, component briefings and
messageboard tools. It has its own transcript, which shows tool steps, live
streaming and timings, and it keeps working until the model replies without
tool calls. That reply is the run's final Markdown report (`result`). Start, watch and
stop runs on the dashboard **Agents** page (`/#/agents`) or through the API
(client API key required).

A run is `{id, name, goal, model, status, components, exec_components, channel,
max_steps, max_runtime_seconds, steps_used, result, error, conversation_id,
created_at, started_at, finished_at, updated_at}`. `status` is one of `queued`,
`running`, `waiting`, `completed`, `failed` or `stopped`.

**Safety model.** Agents run without anyone watching, so their access is narrow
by default:

- An agent can use only the components listed in `components`. Calls to other
  components fail with "not permitted" and never reach them.
- `component_exec` is offered and allowed only for components in
  `exec_components`, which is empty by default. Granting exec is an explicit
  opt-in per run, and the dashboard warns when any exec is granted. A component's
  own `allow` setting still applies.
- `components` may also list `http` and `mcp` integration components. For an
  `http` component, listing it in `exec_components` permits methods other than
  `GET` (still limited to its `allow_methods`); `mcp` components take no exec
  grant (see [Component types](#component-types)).
- Agents get no write tool. They can list, read and exec, the same as chat.
- Budgets are enforced strictly. `max_steps` counts model calls (default 40, max
  200). `max_runtime_seconds` is wall time (default 3600, max 86400). A run that
  goes over either budget stops with status `failed` and an error that says which
  budget ran out.
- **Stop** takes effect before the next model call or tool batch. A component
  command that is already running may finish first.
- API keys are never stored. The client key that created a run is kept in memory
  only while the run is queued or running. Runs left `queued` or `running` when
  the hub restarts are marked `failed` with "interrupted by hub restart" and are
  not resumed.

Each agent posts as `agent:<id>` to its board channel (default
`agent-<first 8 id chars>`). It posts automatically when it starts and when it
finishes, and it has a `report_progress(message)` tool for updates along the
way.

| Request | Action |
| --- | --- |
| `GET /agents` | List runs, newest first (`stop_requested` shows a pending stop) |
| `POST /agents` with `{"goal", "name"?, "model"?, "components"?, "exec_components"?, "max_steps"?, "max_runtime_seconds"?, "channel"?}` | Queue a run (`201`). `goal` is required (≤ 8 KB). Listed components must be connected (or be integration components) and allow `read` or `exec`. `exec_components` must be a subset of `components` and allow `exec` (or be `http` components). `model` defaults to the first gateway model (sorted) |
| `GET /agents/<id>` | One run, plus its `conversation` transcript |
| `POST /agents/<id>/stop` | Stop a queued run immediately, or a running one before its next step (`409` if it is not active) |
| `DELETE /agents/<id>` | Delete a finished run and its transcript (`409` while it is active) |

Agent transcripts are not listed under `GET /history`, and
`POST /history/<id>/chat` refuses them. Runs execute on a small worker pool, and
extra runs wait in `queued` until a slot is free:

```yaml
agents:
  max-concurrent: 2   # 1-32 runs at once; default 2
```

```sh
curl -X POST http://localhost:8319/agents -H "Authorization: Bearer $KEY" \
  -d '{"goal":"Find flaky tests and report them","components":["api"],"exec_components":["api"],"max_steps":60}'
```
