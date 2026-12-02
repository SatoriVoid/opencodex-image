# Build and release workflow

The release workflow resolves official OpenCodex, Codex CLI and Claude Code `latest` inputs once. Exact versions, artifact URLs and SHA-256 checksums are recorded in `bundle.lock.json`; the same file is used by both architectures.

Each architecture builds once on its native GitHub runner. The Dockerfile checks download checksums and exact executable versions during installation. There is no second combined build, no QEMU publication build, and no full-image download during publication. The publisher reads only registry manifests and image configuration JSON, checks their platform and source/client labels, and combines the two image manifests into one OCI index.

SBOM, BuildKit provenance, separate GitHub attestations and Docker build-record uploads are disabled. A new complete multiarch release requires three registry manifests: AMD64, ARM64 and the common index. Existing historical manifests are not deleted automatically.

Public names remain `v2.100.12` for the release/source tag and `2.100.12`, `2.100`, `2`, `latest` for image aliases. Client-only updates refresh the same version release. The lock and OCI labels retain exact build metadata. Immutable rollback uses an image digest; prior recorded digests are retained in release notes.

A matching image is reused by its registry metadata without rebuilding. A changed input causes one new native build per architecture. `force_rebuild` explicitly requests those builds. Pull-request and non-main runs cannot publish.

For interrupted publication, `reuse_digest` and `reuse_bundle` accept an already built multiarch index and its exact original CI lock JSON. Both architecture configurations must match that lock. The build jobs are skipped and only metadata publication runs. This recovery does not claim to rebuild the original source or remove old ancillary manifests.

The publisher refuses obsolete workflow revisions, older OpenCodex versions and older already-recorded client versions. It assigns and reads back the semantic image tags, refreshes the Git tag and existing GitHub release, and attaches the lock. A GitHub API failure does not invalidate already pushed images: rerun the metadata publication using the same inputs instead of rebuilding them.
