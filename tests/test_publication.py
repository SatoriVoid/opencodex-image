import copy
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from bundle import canonical
from publication import Registry, current_bundle, main, reconcile_aliases, verify_candidate


DIGEST = "sha256:" + "1" * 64
CHILDREN = {arch: "sha256:" + char * 64 for arch, char in (("amd64", "2"), ("arm64", "3"))}
REPOSITORY = "SatoriVoid/opencodex-image"
LOCK = {
    "packaging_commit": "a" * 40,
    "upstream": {"version": "2.100.11", "commit": "b" * 40},
    "clients": {"codex": {"version": "1.2.3"}, "claude": {"version": "3.2.1"}},
}
LABELS = {
    "org.opencontainers.image.source": f"https://github.com/{REPOSITORY}",
    "org.opencontainers.image.revision": LOCK["packaging_commit"],
    "org.opencontainers.image.version": "2.100.11",
    "io.satorivoid.opencodex.upstream.revision": LOCK["upstream"]["commit"],
    "io.satorivoid.opencodex.codex.version": "1.2.3",
    "io.satorivoid.opencodex.claude-code.version": "3.2.1",
}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.registry = Mock(spec=Registry)
        self.registry.digest.return_value = DIGEST
        self.registry.index.return_value = {"manifests": [
            {"platform": {"os": "linux", "architecture": arch}, "digest": digest}
            for arch, digest in CHILDREN.items()
        ]}
        self.registry.metadata.return_value = (LABELS, (canonical(LOCK) + "\n").encode())

    def verify(self):
        return verify_candidate(self.registry, "unique", LOCK, REPOSITORY)

    def test_existing_tag_with_old_lock_on_arm64_is_rejected(self):
        old = copy.deepcopy(LOCK)
        old["clients"]["codex"]["version"] = "1.2.2"
        self.registry.metadata.side_effect = [
            (LABELS, (canonical(lock) + "\n").encode()) for lock in (LOCK, old)
        ]
        with self.assertRaises(ValueError):
            self.verify()
        self.registry.provenance.assert_not_called()

    def test_verifies_both_platforms_and_original_provenance(self):
        self.registry.index.return_value["manifests"].append({
            "platform": {"os": "unknown", "architecture": "unknown"},
            "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
            "digest": "sha256:" + "5" * 64,
        })
        self.assertEqual(self.verify(), DIGEST)
        self.assertEqual(self.registry.metadata.call_count, 2)
        self.registry.provenance.assert_called_once_with(DIGEST, REPOSITORY, LOCK["packaging_commit"])

    def test_missing_duplicate_or_extra_platform_is_rejected(self):
        original = self.registry.index.return_value["manifests"]
        for manifests in (original[:1], original + original[:1], original + [
            {"platform": {"os": "linux", "architecture": "386"}, "digest": DIGEST}
        ]):
            with self.subTest(manifests=manifests):
                self.registry.index.return_value = {"manifests": manifests}
                with self.assertRaises(ValueError):
                    self.verify()
        self.registry.metadata.assert_not_called()

    def test_noncanonical_lock_or_bad_labels_are_rejected(self):
        for metadata in ((LABELS, json.dumps(LOCK).encode()), ({}, (canonical(LOCK) + "\n").encode())):
            with self.subTest(metadata=metadata):
                self.registry.metadata.return_value = metadata
                with self.assertRaises(ValueError):
                    self.verify()

    def test_lookup_failure_and_missing_provenance_propagate(self):
        for failed_step in ("digest", "provenance"):
            with self.subTest(step=failed_step):
                method = getattr(self.registry, failed_step)
                method.side_effect = OSError("unavailable")
                with self.assertRaises(OSError):
                    self.verify()
                method.side_effect = None

    def test_missing_tag_can_be_built(self):
        self.registry.digest.return_value = None
        self.assertIsNone(self.verify())
        self.registry.index.assert_not_called()

    def test_record_does_not_overwrite_a_mismatching_unique_tag(self):
        old = copy.deepcopy(LOCK)
        old["clients"]["codex"]["version"] = "1.2.2"
        self.registry.metadata.side_effect = [
            (LABELS, (canonical(lock) + "\n").encode()) for lock in (LOCK, LOCK, old)
        ]
        env = {"IMAGE": "example/image", "IMAGE_TAG": "unique", "BUNDLE": canonical(LOCK),
               "GITHUB_REPOSITORY": REPOSITORY, "DIGEST": "sha256:" + "6" * 64}
        with patch("publication.Registry", return_value=self.registry), patch.dict("os.environ", env), \
                patch.object(sys, "argv", ["publication.py", "record"]):
            with self.assertRaisesRegex(ValueError, "Incorrect bundle lock"):
                main()
        self.registry.tag.assert_not_called()

    def test_registry_adapter_only_treats_matching_missing_tag_as_absent(self):
        registry = Registry("example/image")
        for message in ("network: host not found", "unauthorized", "500: manifest service unavailable"):
            registry.run = Mock(side_effect=subprocess.CalledProcessError(1, "docker", stderr=message))
            with self.subTest(message=message), self.assertRaises(subprocess.CalledProcessError):
                registry.digest("unique")
        registry.run = Mock(side_effect=subprocess.CalledProcessError(
            1, "docker", stderr="ERROR: example/image:unique: not found\n"))
        self.assertIsNone(registry.digest("unique"))


class AliasTests(unittest.TestCase):
    def setUp(self):
        self.registry = Registry("ghcr.io/satorivoid/opencodex")
        self.old = copy.deepcopy(LOCK)
        self.old["clients"]["codex"]["version"] = "1.2.2"
        self.current = LOCK
        self.old_digest = "sha256:" + "4" * 64
        self.tags = {"bundle-a": self.old_digest, "bundle-b": DIGEST}
        self.releases: dict[str, object] = {
            f"repos/{REPOSITORY}/releases/tags/v{tag}": self.release(tag, digest)
            for tag, digest in self.tags.items()
        }
        self.registry.run = Mock(side_effect=self.load_release)
        self.registry.digest = Mock(side_effect=self.tags.get)
        self.registry.index = Mock(side_effect=self.load_index)
        self.registry.metadata = Mock(side_effect=self.load_metadata)
        self.registry.provenance = Mock()
        self.registry.tag = Mock(side_effect=lambda digest, tags: self.tags.update(dict.fromkeys(tags, digest)))

    def release(self, tag, digest):
        ref = f"{self.registry.image}@{digest}"
        return {"tag_name": f"v{tag}", "draft": False, "body": (
            f"## OpenCodex\r\n\r\n- Image digest: `{ref}`\r\n"
            f"- Verify GitHub provenance with `gh attestation verify oci://{ref}`.\r\n"
        )}

    def load_release(self, command, subcommand, endpoint):
        self.assertEqual((command, subcommand), ("gh", "api"))
        if endpoint not in self.releases:
            raise subprocess.CalledProcessError(1, "gh", stderr="gh: Not Found (HTTP 404)")
        return json.dumps(self.releases[endpoint])

    def load_index(self, digest):
        self.inspected_lock = self.current if digest == DIGEST else self.old
        return {"manifests": [
            {"platform": {"os": "linux", "architecture": arch}, "digest": child}
            for arch, child in CHILDREN.items()
        ]}

    def load_metadata(self, arch, digest):
        labels = dict(LABELS)
        labels["io.satorivoid.opencodex.codex.version"] = self.inspected_lock["clients"]["codex"]["version"]
        return labels, (canonical(self.inspected_lock) + "\n").encode()

    def reconcile(self, tag, lock, *, resolve_current=None):
        return reconcile_aliases(self.registry, tag, lock, REPOSITORY,
                                 resolve_current or (lambda: self.current))

    def test_stale_rerun_does_not_move_aliases_after_newer_bundle(self):
        self.reconcile("bundle-b", self.current)
        self.assertEqual(self.tags["latest"], DIGEST)
        self.reconcile("bundle-a", self.old)
        for alias in ("latest", "2", "2.100", "2.100.11"):
            self.assertEqual(self.tags[alias], DIGEST)

    def test_completed_bundle_repairs_aliases_without_rebuilding(self):
        self.tags.update(latest=self.old_digest, **{"2": DIGEST})
        self.reconcile("bundle-b", self.current)
        self.assertEqual(self.tags["latest"], DIGEST)
        self.assertEqual(self.tags["2.100"], DIGEST)
        self.registry.provenance.assert_called_once()
        self.reconcile("bundle-b", self.current)
        self.assertEqual(self.registry.tag.call_count, 1)

    def test_retargeted_unique_tag_cannot_override_completed_release_digest(self):
        released_digest = "sha256:" + "6" * 64
        self.releases[f"repos/{REPOSITORY}/releases/tags/vbundle-b"] = self.release("bundle-b", released_digest)
        self.tags["latest"] = released_digest
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.reconcile("bundle-b", self.current)
        self.registry.provenance.assert_called_once_with(DIGEST, REPOSITORY, LOCK["packaging_commit"])
        self.registry.tag.assert_not_called()
        self.assertEqual(self.tags["latest"], released_digest)

    def test_invalid_release_record_fails_closed(self):
        endpoint = f"repos/{REPOSITORY}/releases/tags/vbundle-b"
        release = self.release("bundle-b", DIGEST)
        line = f"- Image digest: `{self.registry.image}@{DIGEST}`"
        for name, payload in (
            ("draft", {**release, "draft": True}),
            ("missing draft status", {"tag_name": release["tag_name"], "body": release["body"]}),
            ("wrong release tag", {**release, "tag_name": "vbundle-a"}),
            ("non-object response", []),
            ("missing body", {**release, "body": None}),
            ("digest only in prose", {**release, "body": f"Docs mention {line}"}),
            ("trailing prose", {**release, "body": f"{line} is the digest"}),
            ("malformed digest", {**release, "body": line.replace(DIGEST, "sha256:abc")}),
            ("wrong image", {**release, "body": line.replace(self.registry.image, "ghcr.io/other/image")}),
            ("duplicate digest", {**release, "body": f"{line}\n{line}"}),
            ("malformed second digest", {**release, "body": f"{line}\n- Image digest: unknown"}),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.releases[endpoint] = payload
                self.reconcile("bundle-b", self.current)
        self.registry.tag.assert_not_called()

    def test_missing_release_fails_closed(self):
        del self.releases[f"repos/{REPOSITORY}/releases/tags/vbundle-b"]
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            self.reconcile("bundle-b", self.current)
        self.assertIn("HTTP 404", raised.exception.stderr)
        self.registry.tag.assert_not_called()

    def test_release_api_failure_fails_closed(self):
        error = subprocess.CalledProcessError(1, "gh", stderr="gh: Unavailable (HTTP 503)")
        self.registry.run.side_effect = error
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            self.reconcile("bundle-b", self.current)
        self.assertIs(raised.exception, error)
        self.registry.tag.assert_not_called()

    def test_stale_packaging_or_upstream_identity_leaves_aliases_alone(self):
        for field, value in (
            ("packaging_commit", "f" * 40),
            ("upstream", {"version": "2.100.11", "commit": "f" * 40}),
            ("upstream", {"version": "2.100.12", "commit": LOCK["upstream"]["commit"]}),
        ):
            with self.subTest(field=field, value=value):
                self.reconcile("bundle-b", LOCK, resolve_current=lambda: {**LOCK, field: value})
        self.registry.tag.assert_not_called()

    def test_missing_bundle_or_metadata_outage_fails_closed(self):
        with self.assertRaises(ValueError):
            self.reconcile("missing", LOCK)
        with self.assertRaises(OSError):
            self.reconcile("bundle-b", LOCK, resolve_current=Mock(side_effect=OSError("offline")))
        self.registry.tag.assert_not_called()


class CurrentBundleTests(unittest.TestCase):
    def test_reads_default_upstream_channel_and_live_packaging_ref(self):
        registry = Mock(spec=Registry)
        registry.run.return_value = LOCK["packaging_commit"] + "\n"
        upstream = subprocess.CompletedProcess([], 0, "version=2.100.11\ncommit=" + "b" * 40 + "\n")
        with patch("publication.subprocess.run", return_value=upstream) as run, \
                patch("publication.resolve_clients", return_value=LOCK["clients"]) as clients:
            self.assertEqual(current_bundle(registry, REPOSITORY), LOCK)
        self.assertEqual(len(run.call_args.args[0]), 1)
        self.assertTrue(run.call_args.args[0][0].endswith("/resolve-upstream.sh"))
        self.assertEqual(run.call_args.kwargs["env"]["GITHUB_OUTPUT"], "")
        clients.assert_called_once()
        registry.run.assert_called_once_with("gh", "api", f"repos/{REPOSITORY}/git/ref/heads/main",
                                             "--jq", ".object.sha")
