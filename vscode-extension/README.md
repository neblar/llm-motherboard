# LLM Motherboard for VS Code

Native VS Code Chat provider for LLM Motherboard. Routes chats through `<hub>/v1`
and registers `<hub>/mcp` for motherboard tools.

## Install

Download the VSIX from **Integrations** and install it from a local VS Code
window with **Extensions: Install from VSIX...**. VS Code copies it to remote
windows when needed.

## Connect

Open **Integrations**, select **Connect LLM Motherboard**, and confirm in VS
Code. Pairing is one-use and expires after two minutes. The key is stored in
VS Code SecretStorage.

Requests use `<hub>/v1`; the gateway port is never called directly. Use HTTPS
on untrusted networks.

## Settings

Settings are under `llmMotherboard.*`.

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

Tools are loaded from the motherboard, so new tools do not require an extension
update.