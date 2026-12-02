# OpenCodex Docker Image

[![Release OpenCodex image](https://github.com/SatoriVoid/opencodex-image/actions/workflows/release.yml/badge.svg)](https://github.com/SatoriVoid/opencodex-image/actions/workflows/release.yml)

[English](README.en.md) · Русский

Готовые multi-architecture образы [OpenCodex](https://github.com/lidge-jun/opencodex) в GitHub Container Registry:

```text
ghcr.io/satorivoid/opencodex
```

Поддерживаются `linux/amd64` и `linux/arm64`.

Образ собирается из официального `Dockerfile` OpenCodex на точном коммите тега. Дополнительный слой устанавливает официальные **Codex CLI** и **Claude Code**. Codex используется для интеграции с `codex app-server`. Для работы с учётной записью каждого поставщика нужна отдельная авторизация.

При запуске сборки CI выбирает актуальный стабильный релиз Codex CLI и версию из официального канала `latest` Claude Code. Для обеих архитектур CI фиксирует версии, URL и SHA-256 в `bundle.lock.json`. Сборка проверяет контрольные суммы и версии исполняемых файлов. Клиенты обновляются вместе с образом.

OpenCodex, Codex и Claude Code хранят настройки и учётные данные в отдельных каталогах:

- `/home/bun/.opencodex`
- `/home/bun/.codex`
- `/home/bun/.claude`

## Быстрый старт с Docker Compose

Нужны Docker и плагин Docker Compose.

### 1. Клонируй репозиторий

```bash
git clone https://github.com/SatoriVoid/opencodex-image.git
cd opencodex-image
```

[`compose.yaml`](compose.yaml) уже готов к запуску: `ghcr.io/satorivoid/opencodex:latest`, hardened non-root hub и видимые на хосте bind mounts в `./data`.

### 2. Создай директории состояния и API token

```bash
mkdir -p data/opencodex data/codex data/claude secrets

umask 077
openssl rand -hex 32 > secrets/opencodex_api_token
chmod 600 secrets/opencodex_api_token
```

### 3. Подготовь bind-mounted состояние

```bash
docker compose up init --abort-on-container-exit
```

Короткоживущий `init` создаёт конфигурацию OpenCodex и выставляет владельца для non-root runtime. Благодаря этому свежие bind mounts работают с rootless Docker без `sudo` на хосте.

### 4. Инициализируй API token OpenCodex

```bash
docker compose run --rm --no-deps -T hub \
  bun run docker/bootstrap-token.ts \
  < secrets/opencodex_api_token
```

Token сохраняется в `data/opencodex`. Сохрани `secrets/opencodex_api_token`: он нужен аутентифицированным клиентам. Оба пути исключены из Git.

### 5. Запусти и проверь hub

```bash
docker compose up -d hub
curl --fail --silent http://127.0.0.1:10100/healthz
curl --fail --silent http://127.0.0.1:10100/readyz
```

### 6. Проверь встроенные runtime от service user

```bash
docker compose exec hub codex --version
docker compose exec hub codex app-server --help
docker compose exec hub claude --version
```

Команды показывают версии клиентов и справку `codex app-server` без обращения к API поставщиков.

## Конфигурация

`compose.yaml` запускается без `.env`. Создавай `.env`, только чтобы изменить порт или пути к состоянию:

```dotenv
OPENCODEX_BIND_ADDRESS=127.0.0.1
OPENCODEX_PORT=10100
OPENCODEX_STATE_DIR=./data/opencodex
CODEX_STATE_DIR=./data/codex
CLAUDE_STATE_DIR=./data/claude
```

| Переменная | По умолчанию | Назначение |
| --- | --- | --- |
| `OPENCODEX_BIND_ADDRESS` | `127.0.0.1` | Адрес хоста, публикующий OpenCodex. |
| `OPENCODEX_PORT` | `10100` | Порт хоста. |
| `OPENCODEX_STATE_DIR` | `./data/opencodex` | Конфигурация OpenCodex, API token и состояние. |
| `CODEX_STATE_DIR` | `./data/codex` | Конфигурация Codex и авторизованное состояние клиента. |
| `CLAUDE_STATE_DIR` | `./data/claude` | Конфигурация Claude Code и авторизованное состояние клиента. |

Оставь loopback binding по умолчанию, если только намеренно не разворачиваешь аутентифицированный TLS/private-network frontend. Не публикуй management port `10101`.

## Теги и откат

| Ссылка | Назначение |
| --- | --- |
| `:2.100.12` | Скользящий тег версии. Обновляется и при изменениях только клиентов или упаковки. |
| `:2.100`, `:2`, `:latest` | Скользящие теги для минорной версии, мажорной версии и актуальной проверенной сборки соответственно. Compose использует `:latest`. |
| `@sha256:…` | Неизменяемая ссылка на точный образ. |

Для каждой версии OpenCodex есть один релиз GitHub и один Git-тег, например `v2.100.12`. Если изменились только клиенты или упаковка, обновляется тот же релиз. Публичных тегов сборок нет. В релизе лежат актуальный `bundle.lock.json` и digest образа. В разделе **Previous bundles** сохраняются предыдущие digest, идентификаторы сборок, коммиты и версии клиентов. Для отката укажи в поле `image` обоих сервисов, `init` и `hub`, одну и ту же неизменяемую ссылку `ghcr.io/satorivoid/opencodex@sha256:…`. Точный манифест этой сборки лежит в образе по пути `/usr/local/share/opencodex/bundle.lock.json`. Образы публикуются с SBOM и данными о происхождении сборки.

```bash
gh attestation verify \
  oci://ghcr.io/satorivoid/opencodex@sha256:<digest> \
  -R SatoriVoid/opencodex-image
```

[Сборка и выпуск образов (на английском)](docs/release.md)

## Исходные проекты и лицензии

- OpenCodex: [source](https://github.com/lidge-jun/opencodex) — MIT
- Codex CLI: [source and releases](https://github.com/openai/codex) — Apache-2.0
- Claude Code: [installation documentation](https://code.claude.com/docs/en/getting-started) — использование на условиях Anthropic
