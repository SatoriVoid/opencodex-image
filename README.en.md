# OpenCodex Docker Image

[![Release OpenCodex image](https://github.com/SatoriVoid/opencodex-image/actions/workflows/release.yml/badge.svg)](https://github.com/SatoriVoid/opencodex-image/actions/workflows/release.yml)

English · [Русский](README.md)

Ready-to-run, multi-architecture [OpenCodex](https://github.com/lidge-jun/opencodex) images for GitHub Container Registry:

```text
ghcr.io/satorivoid/opencodex
```

Supports `linux/amd64` and `linux/arm64`.

Each image builds an exact OpenCodex tag and commit with its upstream Dockerfile, then appends the official **Codex CLI** and **Claude Code** clients. The dashboard uses `codex app-server` for its Codex integration. Each provider account is authorized separately.

CI selects the current stable Codex CLI release and the official Claude Code `latest` channel. It locks the versions, URLs, and SHA-256 checksums for both architectures in `bundle.lock.json`. The build verifies the checksums and reported versions. Clients update through image updates.

OpenCodex, Codex, and Claude Code keep state and credentials in separate homes:

- `/home/bun/.opencodex`
- `/home/bun/.codex`
- `/home/bun/.claude`

## Quick start with Docker Compose

Docker and the Docker Compose plugin are required.

### 1. Clone the repository

```bash
git clone https://github.com/SatoriVoid/opencodex-image.git
cd opencodex-image
```

The included [`compose.yaml`](compose.yaml) is ready to run. It uses `ghcr.io/satorivoid/opencodex:latest`, hardened non-root hub runtime settings, and host-visible bind mounts below `./data`.

### 2. Create persistent directories and an API token

```bash
mkdir -p data/opencodex data/codex data/claude secrets

umask 077
openssl rand -hex 32 > secrets/opencodex_api_token
chmod 600 secrets/opencodex_api_token
```

### 3. Prepare the bind-mounted state

```bash
docker compose up init --abort-on-container-exit
```

The short-lived `init` service seeds OpenCodex configuration and fixes ownership for the non-root runtime. It makes fresh bind mounts work with rootless Docker without host `sudo`.

### 4. Initialize the OpenCodex API token

```bash
docker compose run --rm --no-deps -T hub \
  bun run docker/bootstrap-token.ts \
  < secrets/opencodex_api_token
```

The token is stored under `data/opencodex`. Keep `secrets/opencodex_api_token`: authenticated clients need it. Both paths are excluded from Git.

### 5. Start and check the hub

```bash
docker compose up -d hub
curl --fail --silent http://127.0.0.1:10100/healthz
curl --fail --silent http://127.0.0.1:10100/readyz
```

### 6. Check bundled runtimes as the service user

```bash
docker compose exec hub codex --version
docker compose exec hub codex app-server --help
docker compose exec hub claude --version
```

These checks show the installed versions and Codex app-server help without calling either provider API.

## Configuration

`compose.yaml` works without `.env`. Create `.env` only to override ports or state paths:

```dotenv
OPENCODEX_BIND_ADDRESS=127.0.0.1
OPENCODEX_PORT=10100
OPENCODEX_STATE_DIR=./data/opencodex
CODEX_STATE_DIR=./data/codex
CLAUDE_STATE_DIR=./data/claude
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `OPENCODEX_BIND_ADDRESS` | `127.0.0.1` | Host address that publishes OpenCodex. |
| `OPENCODEX_PORT` | `10100` | Published host port. |
| `OPENCODEX_STATE_DIR` | `./data/opencodex` | OpenCodex configuration, API token, and state. |
| `CODEX_STATE_DIR` | `./data/codex` | Codex configuration and authorized client state. |
| `CLAUDE_STATE_DIR` | `./data/claude` | Claude Code configuration and authorized client state. |

Keep the default loopback binding unless you intentionally deploy an authenticated TLS/private-network frontend. Do not publish the hub management port `10101`.

## Image tags and rollback

| Reference | Purpose |
| --- | --- |
| `:2.100.12` | Moving version tag. It also updates for client-only and packaging changes. |
| `:2.100`, `:2`, `:latest` | Moving aliases for the minor series, major series, and current verified bundle. Compose uses `:latest`. |
| `@sha256:…` | Immutable reference to the exact image. |

There is one GitHub Release and Git tag per OpenCodex version, such as `v2.100.12`. The same release is refreshed when only clients or packaging change; there are no public build tags. The release includes the current `bundle.lock.json` and image digest. Its **Previous bundles** section records the earlier digests, bundle IDs, commits, and client versions. For rollback, set `image` in both `init` and `hub` to the same immutable `ghcr.io/satorivoid/opencodex@sha256:…` reference. The exact lock is available in that image at `/usr/local/share/opencodex/bundle.lock.json`. Published images include an SBOM and build provenance.

```bash
gh attestation verify \
  oci://ghcr.io/satorivoid/opencodex@sha256:<digest> \
  -R SatoriVoid/opencodex-image
```

[Build and release workflow](docs/release.md)

## Upstream and licensing

- OpenCodex: [source](https://github.com/lidge-jun/opencodex) — MIT
- Codex CLI: [source and releases](https://github.com/openai/codex) — Apache-2.0
- Claude Code: [installation documentation](https://code.claude.com/docs/en/getting-started) — use subject to Anthropic terms
