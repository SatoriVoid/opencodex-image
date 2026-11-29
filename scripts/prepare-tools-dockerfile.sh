#!/bin/sh
set -eu

upstream_dir=${1:?usage: prepare-tools-dockerfile.sh UPSTREAM_DIR BUNDLE_LOCK}
bundle_lock=${2:?usage: prepare-tools-dockerfile.sh UPSTREAM_DIR BUNDLE_LOCK}
script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)

cp "$bundle_lock" "$upstream_dir/bundle.lock.json"
cp "$script_dir/check-client-versions.js" "$upstream_dir/check-client-versions.js"

# Dockerfile-specific ignore rules take precedence over upstream's root rules.
# Retain the upstream rules and admit the two packaging inputs.
{
  if [ -f "$upstream_dir/Dockerfile.dockerignore" ]; then
    cat "$upstream_dir/Dockerfile.dockerignore"
  elif [ -f "$upstream_dir/.dockerignore" ]; then
    cat "$upstream_dir/.dockerignore"
  fi
  printf '\n!bundle.lock.json\n!check-client-versions.js\n'
} > "$upstream_dir/Dockerfile.packaged.dockerignore"

{
  cat "$upstream_dir/Dockerfile"
  printf '\n'
  cat "$script_dir/../docker/tools.Dockerfile.append"
} > "$upstream_dir/Dockerfile.packaged"
