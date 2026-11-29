#!/bin/sh
set -eu

image=${1:?usage: smoke-test.sh IMAGE}
name=opencodex-smoke-$$
ocx_volume=opencodex-smoke-ocx-$$
codex_volume=opencodex-smoke-codex-$$
claude_volume=opencodex-smoke-claude-$$
token=$(openssl rand -hex 32)

cleanup() {
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker volume rm -f "$ocx_volume" "$codex_volume" "$claude_volume" >/dev/null 2>&1 || true
}
trap cleanup EXIT HUP INT TERM

docker volume create "$ocx_volume" >/dev/null
docker volume create "$codex_volume" >/dev/null
docker volume create "$claude_volume" >/dev/null

# Dashboard integrations must work as the non-root service user, not merely
# exist on PATH when a diagnostic is run as root.
./scripts/verify-packaged-image.sh "$image"

run_hardened() {
  docker run --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m,mode=1777 \
    --security-opt no-new-privileges:true --cap-drop ALL \
    -v "$ocx_volume:/home/bun/.opencodex" \
    -v "$codex_volume:/home/bun/.codex" \
    -v "$claude_volume:/home/bun/.claude" \
    "$@"
}

# The upstream image initializes the owner-only API token in its state volume.
printf '%s\n' "$token" \
  | run_hardened --rm -i --network none "$image" bun run docker/bootstrap-token.ts

run_hardened -d --init --name "$name" -p 127.0.0.1::10100 "$image" >/dev/null

port=$(docker port "$name" 10100/tcp | sed -n 's/.*:\([0-9][0-9]*\)$/\1/p')
[ -n "$port" ] || { echo "Cannot determine smoke-test port" >&2; exit 1; }

attempt=0
while [ "$attempt" -lt 45 ]; do
  if curl --max-time 5 --fail --silent "http://127.0.0.1:${port}/healthz" >/dev/null \
    && curl --max-time 5 --fail --silent "http://127.0.0.1:${port}/readyz" >/dev/null; then
    status=$(curl --max-time 5 --silent --show-error --output /dev/null --write-out '%{http_code}' \
      "http://127.0.0.1:${port}/v1/models")
    if [ "$status" != "401" ]; then
      echo "Expected HTTP 401 for unauthenticated /v1/models, got $status" >&2
      exit 1
    fi
    echo "Smoke test passed (health and readiness OK, unauthenticated model discovery denied)"
    exit 0
  fi
  attempt=$((attempt + 1))
  sleep 2
done

docker logs "$name" >&2 || true
echo "OpenCodex did not become ready" >&2
exit 1
