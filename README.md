# LLM Motherboard

Local gateway and routing layer for multiple LLM providers.

## Run

Use the Docker deployment bundle from a GitHub Release:

```sh
cd deploy
mkdir -p data skills
docker compose up -d
```

Provide `CLIENT_API_KEY` and `MANAGEMENT_SECRET_KEY` through your preferred
secret or configuration mechanism. Open `http://localhost:8319/` and use
`http://localhost:8319/v1` for clients. Port `8317` is internal.

Pin `MOTHERBOARD_VERSION` to a release tag for repeatable deployments.

## Components

Projects connect to the motherboard and can expose files, commands, and tools.
Configure the hub in `config.yaml`:

```yaml
components:
  port: 8319
  file: /data/components.yaml
```

Connect a project from its root:

```sh
curl -fsSL -H "Authorization: Bearer <CLIENT_API_KEY>" \
  http://localhost:8319/connect.sh | bash
```

Use `--read-only` or `--allow exec,read,write` to set permissions. Components
can also be HTTP APIs, MCP servers, or browser-backed web apps; configure these
on the Components page.

## VS Code

Install the VSIX from the Integrations page, then choose **Connect LLM
Motherboard**. The extension uses the motherboard API and MCP server.

## Configuration

- `data/` stores history, provider authentication, components, and backups.
- `skills.dir` enables Markdown skills, for example `/skills`.
- The dashboard manages integrations, summaries, skills, messageboard channels,
  and agents.

## API

The dashboard port provides:

- OpenAI-compatible: `/v1/chat/completions`, `/v1/responses`
- Anthropic-compatible: `/v1/messages`
- Gemini-compatible: `/v1beta`
- MCP: `/mcp`
- Components: `/components`
- Skills: `/skills`
- Messageboard: `/board`
- Agents: `/agents`

All requests require the client API key. See the source and dashboard for
endpoint details.

## Development

```sh
python -m pip install -e ".[dev]"
flake8 llm_motherboard tests
black --check llm_motherboard tests
python -m pytest
```

See `deploy/README.md`, `examples/`, and `vscode-extension/README.md` for
focused deployment and integration notes.
