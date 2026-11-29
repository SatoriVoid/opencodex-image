#!/bin/sh
set -eu

requested_version=${1:-}

if [ -n "$requested_version" ]; then
  version=$requested_version
else
  release=$(curl -fsSL --connect-timeout 10 --max-time 30 https://registry.npmjs.org/@bitkyc08%2Fopencodex/latest)
  version=$(printf '%s' "$release" | python3 -c 'import json, sys; print(json.load(sys.stdin)["version"])')
fi

if ! printf '%s\n' "$version" | python3 -c 'import re, sys; sys.exit(not re.fullmatch(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}\n", sys.stdin.read()))'; then
  echo "Expected a stable X.Y.Z version, got: $version" >&2
  exit 1
fi

remote=https://github.com/lidge-jun/opencodex.git
ref="refs/tags/v$version"
refs=$(git ls-remote "$remote" "$ref" "$ref^{}")
commit=$(printf '%s\n' "$refs" | awk -v ref="$ref" '
  $2 == ref { tag = $1 }
  $2 == ref "^{}" { peeled = $1 }
  END { print peeled ? peeled : tag }
')
[ -n "$commit" ] || { echo "Upstream tag v${version} not found" >&2; exit 1; }

if [ -n "${GITHUB_OUTPUT:-}" ]; then
  {
    printf 'version=%s\n' "$version"
    printf 'commit=%s\n' "$commit"
  } >> "$GITHUB_OUTPUT"
else
  printf 'version=%s\ncommit=%s\n' "$version" "$commit"
fi
