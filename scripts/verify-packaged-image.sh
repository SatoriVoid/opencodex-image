#!/bin/sh
set -eu

image=${1:?usage: verify-packaged-image.sh IMAGE}
docker run --rm --user bun --network none \
  --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m,mode=1777 \
  --security-opt no-new-privileges:true --cap-drop ALL \
  "$image" bun /usr/local/share/opencodex/check-client-versions.js
