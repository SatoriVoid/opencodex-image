# Build and release workflow

The [release workflow](../.github/workflows/release.yml) runs on pull requests, scheduled runs, and manual dispatches. Only scheduled runs and manual dispatches on `main` can publish. Validation builds and smoke-tests AMD64 and ARM64 on native GitHub-hosted runners. Smoke tests check exact client versions, Codex app-server help, health and readiness endpoints, and rejection of unauthenticated model discovery. The hub runs with the same root filesystem, tmpfs, privilege, and capability restrictions as [Compose](../compose.yaml).

Each run resolves the OpenCodex npm `latest` version (or the dispatch input) to its exact Git tag and commit. The resolver reads GitHub's latest stable Codex release and Claude Code's `latest` channel and versioned manifest. It writes one compact lock for all downstream jobs. The build uses the upstream Dockerfile plus an appended layer that verifies all downloads for the target architecture. The published image includes the lock and OCI labels for the packaging commit, upstream commit, and client versions. Claude Code's updater is disabled with `DISABLE_AUTOUPDATER=1`.

Each upstream version has one GitHub Release. Its title and Git tag are exactly `v<version>` (for example, `v2.100.12`), and the corresponding registry tag is `<version>` (`2.100.12`). There are no public build tags or upstream-commit image aliases. Client-only and packaging changes refresh this same release and move the image version tag. The Git tag is updated to point to the exact packaging commit; branch history is not changed.

The `bundle_id` in the release notes is the SHA-256 of the canonical lock JSON (sorted keys, compact separators, no trailing newline). It covers the packaging commit, upstream version and commit, and client versions, URLs, and checksums for both architectures. The workflow skips builds only when the release's canonical bundle ID matches the resolved lock and its recorded digest matches the registry version tag. `force_rebuild` retests an already completed bundle without replacing its digest or editing the release. Both paths still reconcile moving aliases after verifying both platform images, exact locks, OCI labels, and original GitHub provenance.

For changed inputs, the workflow builds and attests a fresh image by digest. It does not reuse an older image just because the version tag exists. It checks both platform images and provenance before moving the version tag, and records the new lock and notes in the existing release. Previous notes retain each recorded image digest, bundle ID, commits, and client versions under **Previous bundles**. To roll back, pin the same `ghcr.io/satorivoid/opencodex@sha256:…` reference in `init` and `hub`. The exact lock for a past build is still in that digest's image at `/usr/local/share/opencodex/bundle.lock.json`.

Only a bundle that still matches packaging `main`, both official latest client resolutions, and the OpenCodex npm `latest` version **and** its exact Git tag commit may begin updating the semantic image tag or update `latest`/minor/major aliases. Historical dispatches can test a specified version but do not begin publishing or promoting it. A refresh whose image tag was already accepted while current may finish the release record for that exact version after upstream advances, provided its image digest and release state have not been replaced by a newer publication. This completion never moves global aliases. GitHub and the registry do not provide a shared transaction: the semantic image tag can temporarily lead the release record, but no convenience aliases move until the release record and verified image agree. Completion and build-skipping checks require the canonical release title, exact source Git-tag commit, uploaded lock checksum, internal bundle ID and matching registry digest. Repository settings must allow editing release assets and moving the semantic Git tags.

OpenCodex v2.100.11 reports package version 2.100.0 in its source. OpenCodex identity comes from the upstream release tag and Git commit. The packaging workflow preserves the upstream package and compatibility metadata.

Run the fixture-based tests locally with Python 3:

```sh
python3 -B -m unittest discover -s tests -v
for script in scripts/*.sh; do sh -n "$script"; done
```
