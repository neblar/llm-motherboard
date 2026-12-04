# llm-motherboard

This project was born out of a frustration of juggling multiple different LLM subscriptions across multiple projects. This containerised application allows managing several different LLM subscriptions and their routing from one location, exposed as an API on the local network.

## Using the motherboard from a project

The motherboard exposes OpenAI (`/v1/chat/completions`, `/v1/responses`), Anthropic (`/v1/messages`) and Gemini (`/v1beta`) compatible APIs on port `8317`. It never reaches into projects; a project opts in by connecting to it.

### Components

Projects plug into the motherboard as components, which the motherboard and anything using its API can then control. The motherboard never connects to a project; a project connects out to it and stays plugged in until it disconnects.

Enable the component hub in the config:

```yaml
components:
  port: 8319
```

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
connects the bundled VS Code Chat extension to the gateway. Download the VSIX
and connect once. The API address is derived from the dashboard hostname and
the configured gateway port; that port must be reachable by the extension host.
Integrations are client-level, not project-level: no component, project path,
workspace URI, or permissions are needed.

Components also lets you choose a component name and read-only permissions
before copying its connection command.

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
directly through Motherboard.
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
| `POST /components/<name>/exec` with `{"command": "...", "timeout": 120}` | Run a shell command in the project root; returns `exit_code` and `output` |
| `GET /components/<name>/files?path=<path>` | Read a file (relative to the project root, or absolute) |
| `PUT /components/<name>/files?path=<path>` | Write the request body to a file |
| `DELETE /components/<name>` | Disconnect the component |
