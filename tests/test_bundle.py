import copy
import json
import os
import tempfile
from unittest.mock import patch
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import bundle

CODEX = "https://api.github.com/repos/openai/codex/releases/latest"
CLAUDE = "https://downloads.claude.ai/claude-code-releases"
ASSETS = [
    {
        "name": f"codex-package-{arch}-unknown-linux-musl.tar.gz",
        "browser_download_url": (
            "https://github.com/openai/codex/releases/download/rust-v1.2.3/"
            f"codex-package-{arch}-unknown-linux-musl.tar.gz"
        ),
        "digest": f"sha256:{digit * 64}",
    }
    for arch, digit in [("x86_64", "a"), ("aarch64", "b")]
]
RESPONSES = {
    CODEX: json.dumps({"tag_name": "rust-v1.2.3", "prerelease": False, "draft": False,
                       "assets": ASSETS}),
    f"{CLAUDE}/latest": "4.5.6\n",
    f"{CLAUDE}/4.5.6/manifest.json": json.dumps({
        "version": "4.5.6",
        "platforms": {"linux-x64": {"checksum": "c" * 64},
                      "linux-arm64": {"checksum": "d" * 64}},
    }),
}


class BundleTests(unittest.TestCase):
    def test_resolves_each_latest_once_and_locks_both_architectures(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return RESPONSES[url]

        clients = bundle.resolve_clients(fetch)
        self.assertEqual(calls, list(RESPONSES))
        self.assertEqual(clients["codex"]["version"], "1.2.3")
        self.assertEqual(clients["claude"]["version"], "4.5.6")
        for arch, codex_asset, platform, checksum in zip(
            ("amd64", "arm64"), ASSETS, ("linux-x64", "linux-arm64"), ("c", "d")
        ):
            self.assertEqual(clients["codex"]["artifacts"][arch], {
                "url": codex_asset["browser_download_url"],
                "sha256": codex_asset["digest"].removeprefix("sha256:"),
            })
            self.assertEqual(clients["claude"]["artifacts"][arch], {
                "url": f"{CLAUDE}/4.5.6/{platform}/claude",
                "sha256": checksum * 64,
            })

    def test_public_names_do_not_change_when_clients_or_packaging_do(self):
        clients = bundle.resolve_clients(RESPONSES.__getitem__)
        changed = copy.deepcopy(clients)
        changed["codex"]["version"] = "1.2.4"
        identities = set()
        for packaging, resolved in (("2" * 40, clients), ("3" * 40, clients), ("2" * 40, changed)):
            with tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "outputs"
                with (patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}),
                      patch.object(sys, "argv", ["bundle.py", "2.100.12", "1" * 40, packaging]),
                      patch.object(bundle, "resolve_clients", return_value=resolved)):
                    bundle.main()
                fields = dict(line.split("=", 1) for line in output.read_text().splitlines())
                self.assertEqual(fields["image_tag"], "2.100.12")
                self.assertEqual(fields["release_tag"], "v2.100.12")
                identities.add(bundle.build_id(json.loads(fields["manifest"])))
        self.assertEqual(len(identities), 3)

    def test_identity_tracks_all_locked_inputs_and_ignores_key_order(self):
        manifest = {"upstream": {"version": "2.100.11", "commit": "1" * 40},
                    "packaging_commit": "2" * 40,
                    "clients": bundle.resolve_clients(RESPONSES.__getitem__)}
        identity = bundle.build_id(manifest)
        self.assertEqual(identity, bundle.build_id(dict(reversed(list(manifest.items())))))
        for path in (("upstream", "version"), ("upstream", "commit"), ("packaging_commit",),
                     ("clients", "codex", "version"), ("clients", "claude", "version"),
                     ("clients", "codex", "artifacts", "amd64", "sha256"),
                     ("clients", "claude", "artifacts", "arm64", "sha256")):
            with self.subTest(path=path):
                changed = copy.deepcopy(manifest)
                field = changed
                for key in path[:-1]:
                    field = field[key]
                field[path[-1]] += "0"
                self.assertNotEqual(identity, bundle.build_id(changed))

    def test_rejects_untrusted_release_metadata(self):
        for url, before, after in (
            (CODEX, '"prerelease": false', '"prerelease": true'),
            (CODEX, "rust-v1.2.3", "rust-v1.2.3-rc.1"),
            (CODEX, "github.com/openai/", "example.org/openai/"),
            (CODEX, "aarch64", "unknown"),
            (CODEX, '"digest":', '"missing":'),
            (CODEX, "sha256:", "sha512:"),
            (f"{CLAUDE}/latest", "4.5.6", "4.5.6-beta.1"),
            (f"{CLAUDE}/4.5.6/manifest.json", "4.5.6", "9.9.9"),
            (f"{CLAUDE}/4.5.6/manifest.json", "linux-arm64", "linux-other"),
            (f"{CLAUDE}/4.5.6/manifest.json", "d" * 64, "invalid"),
        ):
            with self.subTest(url=url, before=before):
                responses = dict(RESPONSES)
                responses[url] = responses[url].replace(before, after)
                with self.assertRaises(ValueError):
                    bundle.resolve_clients(responses.__getitem__)
