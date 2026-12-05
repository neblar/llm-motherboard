# LLM Motherboard for VS Code

This extension registers one **LLM Motherboard** provider in native VS Code
Chat. It lists the live model catalog and routes the selected model through
the motherboard's `/v1` proxy, so motherboard features such as shared skills
apply to every request. It also registers the motherboard's MCP server
(`<hub>/mcp`), which gives VS Code chats the same component, integration and
messageboard tools as dashboard chats; board posts appear as `client:VS-Code`.
Connect the provider from the Motherboard web app.

## Install

The Integrations page downloads the bundled VSIX. Install it once in your local
VS Code: from a local (non-remote) window, run **Extensions: Install from
VSIX...** and select the downloaded package. In a remote window that command
installs into the remote instead. When an extension is installed both locally
and remotely, VS Code uses the local copy's manifest to decide where it runs, so
keep the local copy up to date.

Copilot Chat only uses models registered in its own extension host, which is the
remote in SSH, WSL, and dev container windows. On first activation the local
copy therefore adds itself to the user setting
`remote.defaultExtensionsIfInstalledLocally`, and VS Code copies it into every
remote window when it connects. In a remote window that does not have the copy
yet, reload when prompted. Remote copies are not upgraded automatically; after
installing a newer VSIX locally, uninstall the old copy from the remote (or
rebuild the container) and reload. For local development, build a package from
this directory:

```sh
npm run package
```

The generated package is `llm-motherboard-vscode-provider-0.1.0.vsix`.

## Connect

In the motherboard web app, open **Integrations**, then select **Connect LLM
Motherboard** once
per VS Code profile. Confirm the connection in VS Code. Pairing tickets expire
after two minutes and can be used once. The API key is stored in VS Code
SecretStorage; the extension refreshes the gateway catalog before each chat
request, so newly available models appear without reconnecting.
Use the extension's **Manage My Provider** command to return to the web app.

The extension supports streamed OpenAI-compatible chat completions and tool
calls. All requests go to the motherboard address the connection came from
(`<hub>/v1`), which must be reachable from the VS Code extension host; the
gateway port is never called directly. Connections saved by 0.1.x, which pointed
at the gateway port, are switched to the motherboard automatically. When a
`localhost` hub address is unreachable (for example inside a dev
container), the extension retries through `host.docker.internal`; map it to
the Docker host with `extra_hosts: ["host.docker.internal:host-gateway"]`. Use HTTPS
when connecting over an untrusted network.

## Settings

Every tunable value is a VS Code setting under `llmMotherboard.*` (open
**Settings** and search for "LLM Motherboard"). Changes apply without a reload.
Defaults are declared only in `package.json`. Values are used as written and
not validated: paths need their leading `/`, and invalid values break the
extension.

| Setting | Default | Purpose |
| --- | --- | --- |
| `tools.enabled` | `true` | Offer the motherboard's tools to Chat through its MCP server |
| `tools.label` | `LLM Motherboard` | Server name in the chat tool picker |
| `tools.path` | `/mcp` | MCP server path on the motherboard |
| `apiPath` | `/v1` | OpenAI-compatible API path on the motherboard |
| `clientName` | `VS Code` | Sent as `X-Motherboard-Client`; labels recorded chats and is the board identity (`client:<name>`) |
| `refreshIntervalSeconds` | `30` | How often to check for model and tool changes (`0` disables) |
| `chatTimeoutSeconds` | `600` | Maximum duration of one chat response |
| `requestTimeoutSeconds` | `15` | Timeout for catalog, pairing and tool-list requests |
| `loopbackHosts` | `localhost`, `127.0.0.1`, `[::1]` | Hosts treated as loopback |
| `loopbackFallbackHosts` | `host.docker.internal` | Hosts tried when a loopback address is unreachable |
| `defaultMaxInputTokens` / `defaultMaxOutputTokens` | `128000` / `8192` | Limits when the gateway reports none |
| `imageMimeTypes` | png, jpeg, gif, webp | Attachments sent as images |
| `imageTokenEstimate` | `1000` | Tokens counted per image in prompt estimates |
| `modelPrefixes` | `anthropic → claude`, … | Model name prefix by the gateway's `owned_by` |

The tools themselves are not settings: the extension loads them from the
motherboard, so new tools never need an extension update.

## Security

The pairing URL contains only the hub address and a short-lived one-use code,
never the API key. The extension redeems that code with the hub, then sends the
API key as a bearer token only to that motherboard. Use HTTPS when
connecting over an untrusted network.