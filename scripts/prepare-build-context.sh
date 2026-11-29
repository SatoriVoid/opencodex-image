#!/bin/sh
set -eu

printf '%s\n' "${BUNDLE:?Missing resolved bundle}" > bundle.lock.json
version=$(jq -er .upstream.version bundle.lock.json)
expected_commit=$(jq -er .upstream.commit bundle.lock.json)
test "$(jq -er .packaging_commit bundle.lock.json)" = "$(git rev-parse HEAD)"

git clone --depth 1 --branch "v$version" https://github.com/lidge-jun/opencodex.git upstream
actual_commit=$(git -C upstream rev-parse HEAD)
if [ "$actual_commit" != "$expected_commit" ]; then
  echo "Upstream v$version moved from $expected_commit to $actual_commit" >&2
  exit 1
fi

./scripts/prepare-tools-dockerfile.sh upstream bundle.lock.json
