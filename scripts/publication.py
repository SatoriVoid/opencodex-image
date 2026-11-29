"""Validate registry candidates and reconcile release aliases."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from bundle import PLATFORMS, canonical, fetch_official, resolve_clients, stable_version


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

    def completed_release_digest(self, tag, repository):
        release_tag = f"v{tag}"
        release = json.loads(self.run("gh", "api", f"repos/{repository}/releases/tags/{release_tag}"))
        if (not isinstance(release, dict) or release.get("tag_name") != release_tag
                or release.get("draft") is not False):
            raise ValueError(f"Expected completed release {release_tag}")
        body = release.get("body")
        prefix = "- Image digest:"
        lines = [line for line in body.splitlines() if line.startswith(prefix)] if isinstance(body, str) else []
        pattern = rf"{prefix} `{re.escape(self.image)}@(sha256:[a-f0-9]{{64}})`"
        match = re.fullmatch(pattern, lines[0]) if len(lines) == 1 else None
        if match is None:
            raise ValueError(f"Expected one valid image digest line for {self.image} in release {release_tag}")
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


def reconcile_aliases(registry, tag, lock, repository, resolve_current):
    digest = verify_candidate(registry, tag, lock, repository)
    if digest is None:
        raise ValueError(f"Unique bundle tag is missing: {tag}")
    if digest != registry.completed_release_digest(tag, repository):
        raise ValueError(f"Unique bundle tag {tag} does not match the completed release digest")
    version = lock["upstream"]["version"]
    aliases = [version, version.rsplit(".", 1)[0], version.split(".", 1)[0],
               "latest", f"upstream-{lock['upstream']['commit']}"]
    outdated = [alias for alias in aliases if registry.digest(alias) != digest]
    if resolve_current() != lock:
        print("Bundle inputs are no longer current. Leaving convenience aliases unchanged.")
    elif outdated:
        registry.tag(digest, outdated)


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
    parser.add_argument("operation", choices=("recover", "record", "promote"))
    args = parser.parse_args()
    registry = Registry(os.environ["IMAGE"])
    tag = os.environ["IMAGE_TAG"]
    repository = os.environ["GITHUB_REPOSITORY"]
    lock = json.loads(os.environ["BUNDLE"])
    if args.operation == "recover":
        digest = verify_candidate(registry, tag, lock, repository)
        if digest:
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"digest={digest}", file=output)
    elif args.operation == "record":
        digest = checked_digest(os.environ["DIGEST"])
        verify_image(registry, digest, lock, repository)
        existing = verify_candidate(registry, tag, lock, repository)
        if existing is not None and existing != digest:
            raise ValueError("Unique tag already points to a different digest")
        if existing is None:
            registry.tag(digest, [tag])
    else:
        reconcile_aliases(registry, tag, lock, repository, lambda: current_bundle(registry, repository))


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit((error.stderr or "").strip() or str(error)) from error
