# LLM Motherboard for VS Code

This extension registers one **LLM Motherboard** provider in native VS Code
Chat. It lists the live model catalog and routes the selected model through
the motherboard's `/v1` proxy, so motherboard features such as shared skills
apply to every request. Connect the provider from the Motherboard web app.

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

The generated package is `llm-motherboard-vscode-provider-0.2.0.vsix`.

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

## Security

The pairing URL contains only the hub address and a short-lived one-use code,
never the API key. The extension redeems that code with the hub, then sends the
API key as a bearer token only to that motherboard. Use HTTPS when
connecting over an untrusted network.