"""Validate registry candidates and reconcile release aliases."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from bundle import PLATFORMS, build_id, canonical, fetch_official, resolve_clients, stable_version


class Registry:
    def __init__(self, image):
        self.image = image

    def run(self, *args):
        return subprocess.run(args, text=True, capture_output=True, check=True).stdout

    def digest(self, tag):
        reference = f"{self.image}:{tag}"
        try:
            result = self.run("docker", "buildx", "imagetools", "inspect", reference,
                              "--format", "{{json .Manifest}}")
        except subprocess.CalledProcessError as error:
            if error.stderr.strip() == f"ERROR: {reference}: not found":
                return None
            raise
        return checked_digest(json.loads(result)["digest"])

    def github(self, endpoint, *options, missing_ok=False):
        try:
            result = json.loads(self.run("gh", "api", endpoint, *options))
        except subprocess.CalledProcessError as error:
            if missing_ok and error.stderr.strip() == "gh: Not Found (HTTP 404)":
                return None
            raise
        if result is None:
            raise ValueError(f"Unexpected null GitHub response for {endpoint}")
        return result

    def release(self, tag, repository, *, missing_ok=False):
        release_tag = f"v{tag}"
        release = self.github(f"repos/{repository}/releases/tags/{release_tag}", missing_ok=missing_ok)
        if release is None and missing_ok:
            return None
        if (not isinstance(release, dict) or release.get("tag_name") != release_tag
                or type(release.get("draft")) is not bool):
            raise ValueError(f"Invalid release record for {release_tag}")
        return release

    def release_digest(self, tag, body):
        prefix = "- Image digest:"
        lines = [line for line in body.splitlines() if line.lstrip().startswith(prefix)] if isinstance(body, str) else []
        pattern = rf"{prefix} `{re.escape(self.image)}@(sha256:[a-f0-9]{{64}})`"
        match = re.fullmatch(pattern, lines[0]) if len(lines) == 1 else None
        if match is None:
            raise ValueError(f"Expected one valid image digest line for {self.image} in release v{tag}")
        return match.group(1)

    def index(self, digest):
        return json.loads(self.run("docker", "buildx", "imagetools", "inspect",
                                   "--raw", f"{self.image}@{digest}"))

    def metadata(self, arch, digest):
        platform = f"linux/{arch}"
        reference = f"{self.image}@{digest}"
        self.run("docker", "pull", "--platform", platform, reference)
        metadata = json.loads(self.run("docker", "image", "inspect", reference))[0]
        if (metadata["Os"], metadata["Architecture"]) != ("linux", arch):
            raise ValueError(f"Image config does not match {platform}")
        container = self.run("docker", "create", "--platform", platform, reference).strip()
        try:
            with tempfile.TemporaryDirectory() as directory:
                lock = Path(directory) / "bundle.lock.json"
                self.run("docker", "cp",
                         f"{container}:/usr/local/share/opencodex/bundle.lock.json", str(lock))
                return metadata["Config"]["Labels"], lock.read_bytes()
        finally:
            self.run("docker", "rm", container)

    def provenance(self, digest, repository, commit):
        self.run("gh", "attestation", "verify", f"oci://{self.image}@{digest}",
                 "--repo", repository, "--signer-workflow", f"{repository}/.github/workflows/release.yml",
                 "--source-ref", "refs/heads/main", "--source-digest", commit,
                 "--deny-self-hosted-runners")

    def tag(self, digest, tags):
        options = [arg for tag in tags for arg in ("--tag", f"{self.image}:{tag}")]
        self.run("docker", "buildx", "imagetools", "create", *options, f"{self.image}@{digest}")


def checked_digest(value):
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", value):
        raise ValueError(f"Invalid registry digest: {value!r}")
    return value


def release_bundle_id(body):
    prefix = "- bundle_id:"
    lines = [line for line in body.splitlines() if line.lstrip().startswith(prefix)] if isinstance(body, str) else []
    if not lines:
        return None  # Older records have no canonical bundle identity.
    match = re.fullmatch(r"- bundle_id: `([a-f0-9]{64})`", lines[0]) if len(lines) == 1 else None
    if match is None:
        raise ValueError("Expected exactly one valid bundle_id line")
    return match.group(1)


def lock_assets(release):
    return [asset for asset in release["assets"] if asset["name"] == "bundle.lock.json"]


def exact_lock_asset(release, lock_bytes):
    assets = lock_assets(release)
    return (len(assets) == 1 and assets[0].get("state") == "uploaded"
            and assets[0].get("digest") == f"sha256:{sha256(lock_bytes).hexdigest()}")


def source_ref_matches(record, ref, commit):
    if record is None:
        return False
    obj = record["object"]
    return record["ref"] == ref and obj.get("type") == "commit" and obj.get("sha") == commit


def completed_bundle_digest(registry, tag, lock, repository):
    release = registry.release(tag, repository, missing_ok=True)
    if release is None or release["draft"] or release_bundle_id(release.get("body")) != build_id(lock):
        return None
    release_tag = f"v{tag}"
    if release.get("name") != release_tag or not exact_lock_asset(release, (canonical(lock) + "\n").encode()):
        return None
    ref = registry.github(f"repos/{repository}/git/ref/tags/{release_tag}", missing_ok=True)
    if not source_ref_matches(ref, f"refs/tags/{release_tag}", lock["packaging_commit"]):
        return None
    digest = registry.release_digest(tag, release["body"])
    if digest != registry.digest(tag):
        raise ValueError(f"Semantic image tag {tag} does not match the completed release digest")
    return digest


def verify_candidate(registry, tag, lock, repository):
    digest = registry.digest(tag)
    if digest is not None:
        verify_image(registry, digest, lock, repository)
    return digest


def verify_image(registry, digest, lock, repository):
    platforms = {}
    for descriptor in registry.index(digest)["manifests"]:
        platform = descriptor["platform"]
        os_name, arch = platform["os"], platform["architecture"]
        if ((os_name, arch) == ("unknown", "unknown")
                and descriptor.get("annotations", {}).get("vnd.docker.reference.type") == "attestation-manifest"):
            continue
        if os_name != "linux" or arch not in PLATFORMS or arch in platforms:
            raise ValueError(f"Unexpected or duplicate platform: {os_name}/{arch}")
        platforms[arch] = checked_digest(descriptor["digest"])
    if platforms.keys() != PLATFORMS.keys() or len(set(platforms.values())) != len(PLATFORMS):
        raise ValueError("Expected distinct linux/amd64 and linux/arm64 images")

    expected_labels = {
        "org.opencontainers.image.source": f"https://github.com/{repository}",
        "org.opencontainers.image.revision": lock["packaging_commit"],
        "org.opencontainers.image.version": lock["upstream"]["version"],
        "io.satorivoid.opencodex.upstream.revision": lock["upstream"]["commit"],
        "io.satorivoid.opencodex.codex.version": lock["clients"]["codex"]["version"],
        "io.satorivoid.opencodex.claude-code.version": lock["clients"]["claude"]["version"],
    }
    expected_lock = (canonical(lock) + "\n").encode()
    for arch, image_digest in platforms.items():
        labels, lock_bytes = registry.metadata(arch, image_digest)
        if lock_bytes != expected_lock:
            raise ValueError(f"Incorrect bundle lock for linux/{arch}")
        if not labels or any(labels.get(key) != value for key, value in expected_labels.items()):
            raise ValueError(f"Incorrect image labels for linux/{arch}")
    registry.provenance(digest, repository, lock["packaging_commit"])


def is_current(lock, resolve_current):
    if resolve_current() == lock:
        return True
    print("Bundle inputs are no longer current. Leaving publication unchanged.")
    return False


def record_image(registry, tag, digest, lock, repository, resolve_current):
    if not is_current(lock, resolve_current) or completed_bundle_digest(registry, tag, lock, repository):
        return
    verify_image(registry, digest, lock, repository)
    if registry.digest(tag) != digest:
        if not is_current(lock, resolve_current):
            return
        registry.tag(digest, [tag])
    if registry.digest(tag) != digest:
        raise ValueError(f"Semantic image tag {tag} does not match the verified digest")

    return digest

HISTORY = "\n## Previous bundles\n"


def release_notes(image, digest, lock, previous):
    body = (
        f"## OpenCodex {lock['upstream']['version']}\n\n"
        f"- Image digest: `{image}@{digest}`\n"
        f"- bundle_id: `{build_id(lock)}`\n"
        f"- Packaging commit: `{lock['packaging_commit']}`\n"
        f"- Upstream commit: `{lock['upstream']['commit']}`\n"
        f"- Bundled Codex CLI: `{lock['clients']['codex']['version']}`\n"
        f"- Bundled Claude Code: `{lock['clients']['claude']['version']}`\n"
        "- Platforms: `linux/amd64`, `linux/arm64`\n"
        "- The attached lock records official download URLs and SHA-256 checksums.\n"
        "- BuildKit SBOM and provenance are attached to the OCI image.\n"
    )
    if previous:
        live, _, older = previous.replace("\r\n", "\n").partition(HISTORY)
        body += HISTORY + "\n" + "\n".join(f"> {line}" for line in live.rstrip().splitlines()) + "\n" + older
    return body


def upsert_release(registry, tag, digest, lock, repository, resolve_current):
    # The release job only receives a digest accepted by record_image while current.
    # An upstream advance cannot cancel that transaction, but a replaced tag can.
    if registry.digest(tag) != digest:
        if not is_current(lock, resolve_current) or completed_bundle_digest(registry, tag, lock, repository):
            return
        raise ValueError(f"Semantic image tag {tag} does not match the verified digest")
    if completed_bundle_digest(registry, tag, lock, repository):
        return
    base = f"repos/{repository}"
    release_tag = f"v{tag}"
    release = registry.release(tag, repository, missing_ok=True)
    if release is None:
        # The by-tag endpoint returns only published releases. Find a draft from an interrupted run.
        pages = registry.github(f"{base}/releases?per_page=100", "--paginate", "--slurp")
        candidates = [item for page in pages for item in page if item["tag_name"] == release_tag]
        if len(candidates) > 1:
            raise ValueError(f"Ambiguous release records for {release_tag}")
        if candidates:
            release = candidates[0]
    if release is not None and (type(release.get("id")) is not int or type(release.get("draft")) is not bool):
        raise ValueError(f"Invalid release record for {release_tag}")
    previous = release.get("body") if release is not None else None
    if previous is not None and not isinstance(previous, str):
        raise ValueError(f"Invalid release notes for {release_tag}")
    # Repairing metadata for the same image should not add it to its own rollback history.
    notes = (previous if release_bundle_id(previous) == build_id(lock)
             and registry.release_digest(tag, previous) == digest
             else release_notes(registry.image, digest, lock, previous))
    ref = f"refs/tags/{release_tag}"
    ref_lookup = f"{base}/git/ref/tags/{release_tag}"
    commit = lock["packaging_commit"]
    def ref_matches(record):
        return source_ref_matches(record, ref, commit)

    def check_unchanged():
        if registry.digest(tag) != digest:
            raise ValueError(f"Semantic image tag changed before updating {release_tag}")
        if release is not None:
            record = registry.github(f"{base}/releases/{release['id']}")
            fields = ("id", "tag_name", "name", "draft", "prerelease", "body")
            if any(record.get(field) != release.get(field) for field in fields):
                raise ValueError(f"Release record changed before updating {release_tag}")
            return record

    existing_ref = registry.github(ref_lookup, missing_ok=True)
    check_unchanged()
    if existing_ref is None:
        registry.github(f"{base}/git/refs", "-X", "POST", "-f", f"ref={ref}", "-f", f"sha={commit}")
    elif not ref_matches(existing_ref):
        registry.github(f"{base}/git/{ref}", "-X", "PATCH", "-f", f"sha={commit}", "-F", "force=true")
    if not ref_matches(registry.github(ref_lookup)):
        raise ValueError(f"Git tag {release_tag} does not point to {commit}")
    if release is None:
        release = registry.github(f"{base}/releases", "-X", "POST", "-f", f"tag_name={release_tag}",
                                  "-f", f"name={release_tag}", "-F", "draft=true", "-F", "prerelease=false")
    lock_bytes = (canonical(lock) + "\n").encode()
    attached = check_unchanged()
    if not ref_matches(registry.github(ref_lookup)):
        raise ValueError(f"Git tag changed before uploading the lock for {release_tag}")
    if not exact_lock_asset(attached, lock_bytes):
        duplicates = lock_assets(attached)
        if len(duplicates) > 1:
            ids = [asset["id"] for asset in duplicates]
            if any(type(asset_id) is not int or asset_id <= 0 for asset_id in ids) or len(set(ids)) != len(ids):
                raise ValueError(f"Invalid lock asset IDs for {release_tag}")
            for asset_id in ids:
                check_unchanged()
                registry.run("gh", "api", f"{base}/releases/assets/{asset_id}", "-X", "DELETE")
        check_unchanged()
        with tempfile.TemporaryDirectory() as directory:
            asset = Path(directory) / "bundle.lock.json"
            asset.write_bytes(lock_bytes)
            registry.run("gh", "release", "upload", release_tag, str(asset), "--repo", repository, "--clobber")

    def verify_asset(record):
        if not exact_lock_asset(record, lock_bytes):
            raise ValueError(f"Release {release_tag} does not contain the exact uploaded lock")

    # Finish by writing the canonical completion marker, after the exact lock is attached.
    if resolve_current() == lock:
        latest = ("-f", "make_latest=true")
    else:
        current_latest = registry.github(f"{base}/releases/latest", missing_ok=True)
        # Leave an existing latest selection alone; never select a historical release.
        latest = () if current_latest and current_latest["id"] == release["id"] else ("-f", "make_latest=false")
    if not ref_matches(registry.github(ref_lookup)):
        raise ValueError(f"Git tag changed before updating {release_tag}")
    verify_asset(check_unchanged())
    registry.github(f"{base}/releases/{release['id']}", "-X", "PATCH", "-f", f"name={release_tag}",
                    "-f", f"body={notes}", "-F", "draft=false", "-F", "prerelease=false", *latest)
    saved = registry.release(tag, repository)
    verify_asset(saved)
    if (saved["id"] != release["id"] or saved["name"] != release_tag or saved["draft"] or saved["body"] != notes
            or not completed_bundle_digest(registry, tag, lock, repository)):
        raise ValueError(f"Release {release_tag} did not retain the verified bundle metadata")


def reconcile_aliases(registry, tag, lock, repository, resolve_current):
    if not is_current(lock, resolve_current):
        return
    digest = completed_bundle_digest(registry, tag, lock, repository)
    if digest is None:
        raise ValueError(f"Expected completed release v{tag} for the current bundle")
    verify_image(registry, digest, lock, repository)
    aliases = [tag.rsplit(".", 1)[0], tag.split(".", 1)[0], "latest"]
    outdated = [alias for alias in aliases if registry.digest(alias) != digest]
    if outdated and is_current(lock, resolve_current):
        if completed_bundle_digest(registry, tag, lock, repository) != digest:
            raise ValueError(f"Completed release v{tag} changed before promoting aliases")
        registry.tag(digest, outdated)
        if any(registry.digest(alias) != digest for alias in outdated):
            raise ValueError("Registry aliases do not match the completed release digest")


def current_bundle(registry, repository):
    env = {**os.environ, "GITHUB_OUTPUT": ""}
    upstream = subprocess.run(
        [str(Path(__file__).with_name("resolve-upstream.sh"))],
        env=env, text=True, check=True, stdout=subprocess.PIPE,
    ).stdout
    fields = dict(line.split("=", 1) for line in upstream.splitlines())
    clients = resolve_clients(fetch_official)
    packaging = registry.run("gh", "api", f"repos/{repository}/git/ref/heads/main",
                             "--jq", ".object.sha").strip()
    for commit in (fields["commit"], packaging):
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError(f"Invalid current Git commit: {commit!r}")
    return {
        "upstream": {"version": stable_version(fields["version"]), "commit": fields["commit"]},
        "packaging_commit": packaging,
        "clients": clients,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("check", "current", "record", "release", "promote"))
    args = parser.parse_args()
    registry = Registry(os.environ["IMAGE"])
    repository = os.environ["GITHUB_REPOSITORY"]
    lock = json.loads(os.environ["BUNDLE"])
    tag = stable_version(lock["upstream"]["version"])
    resolve_current = lambda: current_bundle(registry, repository)
    if args.operation == "current":
        current = is_current(lock, resolve_current)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"current={str(current).lower()}", file=output)
    elif args.operation == "check":
        published = completed_bundle_digest(registry, tag, lock, repository) is not None
        skip = published and os.environ.get("FORCE_REBUILD") != "true"
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"published={str(published).lower()}", file=output)
            print(f"skip={str(skip).lower()}", file=output)
    elif args.operation == "record":
        digest = record_image(registry, tag, checked_digest(os.environ["DIGEST"]), lock, repository, resolve_current)
        if digest:
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"digest={digest}", file=output)
    elif args.operation == "release":
        upsert_release(registry, tag, checked_digest(os.environ["DIGEST"]), lock, repository,
                       resolve_current)
    else:
        reconcile_aliases(registry, tag, lock, repository, resolve_current)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit((error.stderr or "").strip() or str(error)) from error
