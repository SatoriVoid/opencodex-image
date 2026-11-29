"""Resolve and serialize the immutable build inputs."""
import hashlib
import json
import re


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def build_id(manifest):
    return hashlib.sha256(canonical(manifest).encode()).hexdigest()


CODEX_LATEST = "https://api.github.com/repos/openai/codex/releases/latest"
CLAUDE_BASE = "https://downloads.claude.ai/claude-code-releases"
PLATFORMS = {"amd64": ("x86_64", "linux-x64"), "arm64": ("aarch64", "linux-arm64")}


def stable_version(value):
    if not isinstance(value, str) or not re.fullmatch(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}", value):
        raise ValueError(f"Expected stable X.Y.Z version, got {value!r}")
    return value


def checksum(value, artifact, prefix=""):
    if not isinstance(value, str) or not re.fullmatch(prefix + r"[0-9a-fA-F]{64}", value):
        raise ValueError(f"Missing or invalid SHA-256 for {artifact}")
    return value.removeprefix(prefix).lower()


def resolve_clients(fetch):
    release = json.loads(fetch(CODEX_LATEST))
    tag = release["tag_name"]
    if not tag.startswith("rust-v") or release.get("prerelease") is not False or release.get("draft") is not False:
        raise ValueError("Codex latest is not a stable Rust release")
    codex_version = stable_version(tag.removeprefix("rust-v"))
    claude_version = stable_version(fetch(f"{CLAUDE_BASE}/latest").strip())
    claude_manifest = json.loads(fetch(f"{CLAUDE_BASE}/{claude_version}/manifest.json"))
    if claude_manifest.get("version") != claude_version:
        raise ValueError("Claude Code manifest version differs from latest")
    codex_artifacts, claude_artifacts = {}, {}
    for arch, (codex_platform, claude_platform) in PLATFORMS.items():
        name = f"codex-package-{codex_platform}-unknown-linux-musl.tar.gz"
        matches = [asset for asset in release["assets"] if asset["name"] == name]
        expected_url = f"https://github.com/openai/codex/releases/download/{tag}/{name}"
        if len(matches) != 1 or matches[0].get("browser_download_url") != expected_url:
            raise ValueError(f"Missing, ambiguous or unexpected Codex asset: {name}")
        asset = matches[0]
        claude_entry = claude_manifest["platforms"].get(claude_platform, {})
        codex_artifacts[arch] = {
            "url": asset["browser_download_url"],
            "sha256": checksum(asset.get("digest"), name, "sha256:"),
        }
        claude_artifacts[arch] = {
            "url": f"{CLAUDE_BASE}/{claude_version}/{claude_platform}/claude",
            "sha256": checksum(claude_entry.get("checksum"), claude_platform),
        }
    return {
        "codex": {"version": codex_version, "artifacts": codex_artifacts},
        "claude": {"version": claude_version, "artifacts": claude_artifacts},
    }


def fetch_official(url):
    import os
    from urllib.request import HTTPRedirectHandler, Request, build_opener

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    headers = {"User-Agent": "opencodex-image"}
    if url == CODEX_LATEST:
        headers["Accept"] = "application/vnd.github+json"
        token = os.environ.get("GH_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    with build_opener(NoRedirect()).open(Request(url, headers=headers), timeout=30) as response:
        return response.read().decode()


def main():
    import argparse
    import os
    from urllib.error import HTTPError

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("upstream_commit")
    parser.add_argument("packaging_commit")
    args = parser.parse_args()

    try:
        version = stable_version(args.version)
        for commit in (args.upstream_commit, args.packaging_commit):
            if not re.fullmatch("[0-9a-f]{40}", commit):
                raise ValueError(f"Invalid Git commit: {commit!r}")
        clients = resolve_clients(fetch_official)
    except HTTPError as error:
        parser.exit(1, f"{error.url}: {error}; {error.read(2000).decode(errors='replace')}\n")
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as error:
        parser.exit(1, f"Cannot resolve bundle: {error}\n")

    manifest = {
        "upstream": {"version": version, "commit": args.upstream_commit},
        "packaging_commit": args.packaging_commit,
        "clients": clients,
    }
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        image_tag = f"{version}-build-{build_id(manifest)}"
        with open(output, "a", encoding="utf-8") as stream:
            print(f"manifest={canonical(manifest)}", file=stream)
            print(f"image_tag={image_tag}", file=stream)
            print(f"release_tag=v{image_tag}", file=stream)
    else:
        print(canonical(manifest))


if __name__ == "__main__":
    main()
