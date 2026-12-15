# LLM Motherboard deployment

Runs the published image from GitHub Container Registry. Persistent state is in
`data/`; gateway settings are in `config.yaml`.

## Start

Requires Docker Engine and Compose v2.

```sh
mkdir -p data skills
docker compose up -d
```

Provide `CLIENT_API_KEY` and `MANAGEMENT_SECRET_KEY` using your preferred
configuration or secret mechanism.

Open <http://localhost:8319/>. Point clients at `http://localhost:8319/v1`.

Port `8317` is internal. Protect the dashboard and `data/` on shared networks.

## Upgrade

Set `MOTHERBOARD_VERSION` to a release tag, then run:

```sh
docker compose pull
docker compose up -d
```

Back up `data/` before upgrading.
