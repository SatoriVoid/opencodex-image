# Build and release workflow

The [release workflow](../.github/workflows/release.yml) runs on pull requests, scheduled runs, and manual dispatches. Only scheduled runs and manual dispatches on `main` can publish. Validation builds and smoke-tests AMD64 and ARM64 on native GitHub-hosted runners. Smoke tests check exact client versions, Codex app-server help, health and readiness endpoints, and rejection of unauthenticated model discovery. The hub runs with the same root filesystem, tmpfs, privilege, and capability restrictions as [Compose](../compose.yaml).

Each run resolves the OpenCodex npm `latest` version (or the dispatch input) to its exact Git tag and commit. The resolver reads GitHub's latest stable Codex release and Claude Code's `latest` channel and versioned manifest. It writes one compact lock for all downstream jobs. The build uses the upstream Dockerfile plus an appended layer that verifies all downloads for the target architecture. The published image includes the lock and OCI labels for the packaging commit, upstream commit, and client versions. Claude Code's updater is disabled with `DISABLE_AUTOUPDATER=1`.

The build ID is the SHA-256 of the canonical lock JSON (sorted keys, compact separators, no trailing newline). It covers the packaging commit, upstream version and commit, client versions, and URLs and checksums for both architectures. A completed release for the same bundle skips subsequent builds. `force_rebuild` rebuilds and retests an already published bundle while preserving the original publication. The workflow pushes a fresh build by digest and attests it before assigning the unique tag. If a run stops before the unique tag is assigned, a retry can build again. If the tag already exists, the workflow checks both platform images for the exact canonical lock and expected labels, then verifies the original GitHub provenance for the digest, release workflow, and packaging commit. A mismatch or missing provenance stops publication. A retry can finish recording the release after those checks pass.

GitHub Releases use `v<version>-build-<ID>` and attach `bundle.lock.json`. Registry tags use `<version>-build-<ID>` for the unique build. Scheduled and manual runs on `main` reconcile convenience aliases even when a completed release lets them skip the build. Before moving any alias, the workflow verifies the unique image and checks its lock against the current official client channels, OpenCodex npm `latest` and its Git tag commit, and the current packaging `main` commit. Historical dispatches and stale reruns can publish a unique bundle. Alias updates require the entire tested lock to match current inputs. Use the specific build tag or digest for a deployment that must stay on a selected bundle.

OpenCodex v2.100.11 reports package version 2.100.0 in its source. OpenCodex identity comes from the upstream release tag and Git commit. The packaging workflow preserves the upstream package and compatibility metadata.

Run the fixture-based tests locally with Python 3:

```sh
python3 -B -m unittest discover -s tests -v
for script in scripts/*.sh; do sh -n "$script"; done
```
