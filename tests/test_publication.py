import copy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from bundle import build_id, canonical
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
LOCK_ASSET = {"id": 91, "name": "bundle.lock.json", "state": "uploaded",
              "digest": "sha256:" + sha256((canonical(LOCK) + "\n").encode()).hexdigest()}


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

    def record(self, *, current=LOCK):
        env = {"IMAGE": "example/image", "IMAGE_TAG": LOCK["upstream"]["version"],
               "BUNDLE": canonical(LOCK), "GITHUB_REPOSITORY": REPOSITORY, "DIGEST": DIGEST,
               "GITHUB_OUTPUT": "test-outputs"}
        with (patch("publication.Registry", return_value=self.registry), patch.dict("os.environ", env),
              patch("publication.open", create=True), patch("publication.current_bundle", return_value=current),
              patch.object(sys, "argv", ["publication.py", "record"])):
            main()

    def test_same_version_refresh_verifies_fresh_digest_and_moves_version_tag(self):
        self.registry.digest.side_effect = ["sha256:" + "4" * 64, DIGEST]
        self.registry.release.return_value = None
        self.record()
        self.registry.provenance.assert_called_once_with(DIGEST, REPOSITORY, LOCK["packaging_commit"])
        self.registry.tag.assert_called_once_with(DIGEST, [LOCK["upstream"]["version"]])

    def test_stale_record_cannot_overwrite_semantic_tag_or_release(self):
        self.registry.digest.return_value = None
        changed_clients = copy.deepcopy(LOCK)
        changed_clients["clients"]["codex"]["version"] = "1.2.4"
        for current in (changed_clients, {**LOCK, "packaging_commit": "f" * 40},
                        {**LOCK, "upstream": {**LOCK["upstream"], "commit": "f" * 40}},
                        {**LOCK, "upstream": {**LOCK["upstream"], "version": "2.100.12"}}):
            with self.subTest(current=current):
                self.record(current=current)
        self.registry.tag.assert_not_called()
        self.registry.run.assert_not_called()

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
        self.version = self.current["upstream"]["version"]
        self.tags = {self.version: DIGEST}
        self.releases: dict[str, object] = {
            f"repos/{REPOSITORY}/releases/tags/v{tag}": self.release(tag, digest)
            for tag, digest in self.tags.items()
        }
        self.releases[f"repos/{REPOSITORY}/git/ref/tags/v{self.version}"] = {
            "ref": f"refs/tags/v{self.version}", "object": {"type": "commit", "sha": LOCK["packaging_commit"]}}
        self.registry.run = Mock(side_effect=self.load_release)
        self.registry.digest = Mock(side_effect=self.tags.get)
        self.registry.index = Mock(side_effect=self.load_index)
        self.registry.metadata = Mock(side_effect=self.load_metadata)
        self.registry.provenance = Mock()
        self.registry.tag = Mock(side_effect=lambda digest, tags: self.tags.update(dict.fromkeys(tags, digest)))

    def release(self, tag, digest):
        ref = f"{self.registry.image}@{digest}"
        return {"tag_name": f"v{tag}", "name": f"v{tag}", "draft": False, "assets": [LOCK_ASSET], "body": (
            f"## OpenCodex\r\n\r\n- Image digest: `{ref}`\r\n"
            f"- bundle_id: `{build_id(self.current)}`\r\n"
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
        self.reconcile(self.version, self.current)
        self.assertEqual(self.tags["latest"], DIGEST)
        self.reconcile(self.version, self.old)
        for alias in ("latest", "2", "2.100", self.version):
            self.assertEqual(self.tags[alias], DIGEST)

    def test_same_version_stale_rerun_does_not_inspect_or_move_newer_semantic_image(self):
        tag = self.current["upstream"]["version"]
        self.tags[tag] = DIGEST
        self.tags["latest"] = DIGEST
        self.releases[f"repos/{REPOSITORY}/releases/tags/v{tag}"] = self.release(tag, DIGEST)
        self.reconcile(tag, self.old)
        self.registry.index.assert_not_called()
        self.registry.tag.assert_not_called()

    def test_no_upstream_commit_alias_is_created(self):
        self.reconcile(self.version, self.current)
        self.assertNotIn(f"upstream-{self.current['upstream']['commit']}", self.tags)

    def test_completed_bundle_repairs_aliases_without_rebuilding(self):
        self.tags.update(latest=self.old_digest, **{"2": DIGEST})
        self.reconcile(self.version, self.current)
        self.assertEqual(self.tags["latest"], DIGEST)
        self.assertEqual(self.tags["2.100"], DIGEST)
        self.registry.provenance.assert_called_once()
        self.reconcile(self.version, self.current)
        self.assertEqual(self.registry.tag.call_count, 1)

    def test_retargeted_semantic_tag_cannot_override_completed_release_digest(self):
        released_digest = "sha256:" + "6" * 64
        self.releases[f"repos/{REPOSITORY}/releases/tags/v{self.version}"] = self.release(self.version, released_digest)
        self.tags["latest"] = released_digest
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.reconcile(self.version, self.current)
        self.registry.provenance.assert_not_called()
        self.registry.tag.assert_not_called()
        self.assertEqual(self.tags["latest"], released_digest)

    def test_invalid_release_record_fails_closed(self):
        endpoint = f"repos/{REPOSITORY}/releases/tags/v{self.version}"
        release = self.release(self.version, DIGEST)
        line = f"- Image digest: `{self.registry.image}@{DIGEST}`"
        for name, payload in (
            ("draft", {**release, "draft": True}),
            ("missing draft status", {"tag_name": release["tag_name"], "body": release["body"]}),
            ("wrong release tag", {**release, "tag_name": "v2.100.10"}),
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
                self.reconcile(self.version, self.current)
        self.registry.tag.assert_not_called()

    def test_missing_release_fails_closed(self):
        del self.releases[f"repos/{REPOSITORY}/releases/tags/v{self.version}"]
        with self.assertRaisesRegex(ValueError, "Expected completed release"):
            self.reconcile(self.version, self.current)
        self.registry.tag.assert_not_called()

    def test_ref_api_failure_fails_closed(self):
        error = subprocess.CalledProcessError(1, "gh", stderr="gh: Unavailable (HTTP 503)")

        def fail_ref(*args):
            if "/git/ref/" in args[2]:
                raise error
            return self.load_release(*args)

        self.registry.run.side_effect = fail_ref
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            self.reconcile(self.version, LOCK)
        self.assertIs(raised.exception, error)
        self.registry.tag.assert_not_called()

    def test_release_api_failure_fails_closed(self):
        error = subprocess.CalledProcessError(1, "gh", stderr="gh: Unavailable (HTTP 503)")
        self.registry.run.side_effect = error
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            self.reconcile(self.version, self.current)
        self.assertIs(raised.exception, error)
        self.registry.tag.assert_not_called()

    def test_stale_packaging_or_upstream_identity_leaves_aliases_alone(self):
        for field, value in (
            ("packaging_commit", "f" * 40),
            ("upstream", {"version": "2.100.11", "commit": "f" * 40}),
            ("upstream", {"version": "2.100.12", "commit": LOCK["upstream"]["commit"]}),
        ):
            with self.subTest(field=field, value=value):
                self.reconcile(self.version, LOCK, resolve_current=lambda: {**LOCK, field: value})
        self.registry.tag.assert_not_called()

    def test_missing_bundle_or_metadata_outage_fails_closed(self):
        with self.assertRaises(ValueError):
            self.tags.pop(self.version)
            self.reconcile(self.version, LOCK)
        with self.assertRaises(OSError):
            self.reconcile(self.version, LOCK, resolve_current=Mock(side_effect=OSError("offline")))
        self.registry.tag.assert_not_called()


class ReleaseUpsertTests(unittest.TestCase):
    def setUp(self):
        import publication
        self.publication = publication
        self.registry = Registry("ghcr.io/satorivoid/opencodex")
        self.tag = LOCK["upstream"]["version"]
        self.old = copy.deepcopy(LOCK)
        self.old["clients"]["codex"]["version"] = "1.2.2"
        self.old["packaging_commit"] = "d" * 40
        self.old_digest = "sha256:" + "4" * 64
        self.old_notes = (f"- Image digest: `{self.registry.image}@{self.old_digest}`\n"
                          f"- bundle_id: `{publication.build_id(self.old)}`\n"
                          f"- Packaging commit: `{self.old['packaging_commit']}`\n"
                          "- Bundled Codex CLI: `1.2.2`\n"
                          "## Previous bundles\n\n- Older rollback record\n")
        self.release = {"id": 12, "tag_name": f"v{self.tag}", "name": f"v{self.tag}",
                        "draft": False, "body": self.old_notes, "assets": []}
        self.ref = {"ref": f"refs/tags/v{self.tag}", "object": {"type": "commit", "sha": "d" * 40}}
        self.calls = []
        self.latest_release = None
        self.registry.run = Mock(side_effect=self.github)
        self.registry.digest = Mock(return_value=DIGEST)

    def github(self, *args):
        self.calls.append(args)
        endpoint = args[2]
        if args[:2] == ("gh", "release"):
            if endpoint == "upload":
                lock_bytes = Path(args[4]).read_bytes()
                self.assertEqual(lock_bytes, (canonical(LOCK) + "\n").encode())
                assert self.release is not None
                assets = self.release["assets"]
                for i, asset in enumerate(assets):
                    if asset["name"] == LOCK_ASSET["name"]:
                        assets.pop(i)
                        break  # gh --clobber is not a duplicate-asset cleanup operation.
                assets.append(dict(LOCK_ASSET))
                return ""
        if "/releases/assets/" in endpoint and "DELETE" in args:
            asset_id = int(endpoint.rsplit("/", 1)[1])
            assert self.release is not None
            self.release["assets"] = [asset for asset in self.release["assets"] if asset["id"] != asset_id]
            return ""
        if endpoint.endswith("/releases/latest") and self.latest_release is not None:
            return json.dumps({"id": self.latest_release})
        if endpoint.endswith("/releases?per_page=100"):
            return json.dumps([[] if self.release is None else [self.release]])
        if endpoint.endswith(f"/releases/tags/v{self.tag}"):
            if self.release is not None and not self.release["draft"]:
                return json.dumps(self.release)
        elif endpoint.endswith(f"/git/ref/tags/v{self.tag}") and self.ref is not None:
            return json.dumps(self.ref)
        elif endpoint.endswith("/git/refs") and "POST" in args:
            self.ref = {"ref": f"refs/tags/v{self.tag}", "object": {"type": "commit", "sha": LOCK["packaging_commit"]}}
            return json.dumps(self.ref)
        elif endpoint.endswith(f"/git/refs/tags/v{self.tag}") and "PATCH" in args:
            self.assertIn(f"sha={LOCK['packaging_commit']}", args)
            self.assertIn("force=true", args)
            self.ref["object"]["sha"] = LOCK["packaging_commit"]
            return json.dumps(self.ref)
        elif endpoint.endswith("/releases") and "POST" in args:
            self.release = {"id": 12, "tag_name": f"v{self.tag}", "draft": True, "assets": []}
            return json.dumps(self.release)
        elif endpoint.endswith("/releases/12") and "PATCH" in args:
            assert self.release is not None
            if "make_latest=true" in args or (self.release["draft"] and "make_latest=false" not in args):
                self.latest_release = self.release["id"]
            elif "make_latest=false" in args and self.latest_release == self.release["id"]:
                self.latest_release = None
            self.release.update(draft=False, name=next(arg[5:] for arg in args if arg.startswith("name=")),
                                body=next(arg[5:] for arg in args if arg.startswith("body=")))
            return json.dumps(self.release)
        elif endpoint.endswith("/releases/12"):
            return json.dumps(self.release)
        raise subprocess.CalledProcessError(1, args, stderr="gh: Not Found (HTTP 404)")

    def upsert(self, *, current=LOCK, digest=DIGEST):
        operation = getattr(self.publication, "upsert_release", None)
        self.assertIsNotNone(operation, "Missing semantic release upsert")
        operation(self.registry, self.tag, digest, LOCK, REPOSITORY, lambda: current)

    def test_upserts_same_release_and_keeps_previous_rollback_metadata(self):
        self.upsert()
        self.assertEqual(self.release["id"], 12)
        self.assertEqual(self.release["name"], f"v{self.tag}")
        self.assertIn(f"- Image digest: `{self.registry.image}@{DIGEST}`", self.release["body"])
        self.assertIn(self.old_digest, self.release["body"])
        self.assertIn(self.publication.build_id(self.old), self.release["body"])
        self.assertIn(self.old["packaging_commit"], self.release["body"])
        self.assertIn("1.2.2", self.release["body"])
        self.assertIn("Older rollback record", self.release["body"])
        self.assertEqual(self.ref["object"]["sha"], LOCK["packaging_commit"])
        self.assertFalse(any("POST" in args for args in self.calls))

    def test_upstream_advance_after_lock_upload_finishes_only_exact_version(self):
        self.latest_release = 12
        tags = {self.tag: self.old_digest, "latest": self.old_digest,
                "2": self.old_digest, "2.100": self.old_digest}
        self.registry.digest.side_effect = tags.get
        self.registry.tag = Mock(side_effect=lambda digest, names: tags.update(dict.fromkeys(names, digest)))
        self.registry.index = Mock(return_value={"manifests": [
            {"platform": {"os": "linux", "architecture": arch}, "digest": child}
            for arch, child in CHILDREN.items()
        ]})
        self.registry.metadata = Mock(return_value=(LABELS, (canonical(LOCK) + "\n").encode()))
        self.registry.provenance = Mock()
        current = LOCK

        def advance_after_upload(*args):
            nonlocal current
            result = self.github(*args)
            if args[:3] == ("gh", "release", "upload"):
                current = {**LOCK, "upstream": {**LOCK["upstream"], "version": "2.100.12"}}
            return result

        self.registry.run.side_effect = advance_after_upload
        accepted = self.publication.record_image(self.registry, self.tag, DIGEST, LOCK, REPOSITORY, lambda: current)
        self.assertEqual(accepted, DIGEST)
        self.publication.upsert_release(self.registry, self.tag, accepted, LOCK, REPOSITORY, lambda: current)
        assert self.release is not None and self.ref is not None
        self.assertEqual(self.publication.release_bundle_id(self.release["body"]), build_id(LOCK))
        self.assertEqual(self.registry.release_digest(self.tag, self.release["body"]), tags[self.tag])
        self.assertEqual(self.ref["object"]["sha"], LOCK["packaging_commit"])
        self.assertEqual(self.release["assets"][0]["digest"], "sha256:" + sha256((canonical(LOCK) + "\n").encode()).hexdigest())
        reconcile_aliases(self.registry, self.tag, LOCK, REPOSITORY, lambda: current)
        self.registry.tag.assert_called_once_with(DIGEST, [self.tag])
        self.assertEqual(tags["latest"], self.old_digest)
        self.assertEqual(self.latest_release, 12)
        self.assertFalse(any("make_latest=true" in args for args in self.calls))

    def test_newer_same_version_completion_after_upload_is_not_overwritten(self):
        newer = {**LOCK, "packaging_commit": "e" * 40}
        newer_digest = "sha256:" + "5" * 64
        newer_notes = self.publication.release_notes(self.registry.image, newer_digest, newer, self.old_notes)

        def newer_completion_after_upload(*args):
            result = self.github(*args)
            if args[:3] == ("gh", "release", "upload"):
                # The release record may be observed before the registry exposes the concurrent tag move.
                assert self.release is not None
                self.release["body"] = newer_notes
            return result

        self.registry.run.side_effect = newer_completion_after_upload
        with self.assertRaisesRegex(ValueError, "changed"):
            self.upsert()
        assert self.release is not None
        self.assertEqual(self.release["body"], newer_notes)
        self.assertFalse(any(args[2].endswith("/releases/12") and "PATCH" in args for args in self.calls))

    def test_first_publication_creates_semantic_ref_and_promotes_one_draft(self):
        self.release = None
        self.ref = None
        self.upsert()
        self.assertFalse(self.release["draft"])
        self.assertEqual(self.release["name"], f"v{self.tag}")
        self.assertEqual(sum("POST" in args for args in self.calls), 2)

    def test_retry_resumes_incomplete_draft(self):
        self.release.update(draft=True)
        self.upsert()
        self.assertFalse(self.release["draft"])
        self.assertFalse(any("POST" in args for args in self.calls))

    def test_stale_release_attempt_has_no_side_effects(self):
        self.upsert(current=self.old, digest=self.old_digest)
        self.assertEqual(self.calls, [])

    def test_release_refuses_digest_mismatch_and_preserves_old_record(self):
        self.registry.digest.return_value = self.old_digest
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.upsert()
        self.assertEqual(self.release["body"], self.old_notes)
        self.assertFalse(any("PATCH" in args or "POST" in args or "upload" in args for args in self.calls))

    def test_missing_uploaded_lock_does_not_replace_completion_record(self):
        def upload_failure(*args):
            if args[:3] == ("gh", "release", "upload"):
                return ""
            return self.github(*args)

        self.registry.run.side_effect = upload_failure
        with self.assertRaisesRegex(ValueError, "lock"):
            self.upsert()
        self.assertEqual(self.release["body"], self.old_notes)

    def test_retry_cannot_replace_already_completed_digest_for_same_lock(self):
        self.upsert()
        self.calls.clear()
        self.upsert(digest=self.old_digest)
        self.assertFalse(any("PATCH" in args or "POST" in args or "upload" in args for args in self.calls))

    def test_incomplete_release_blocks_skip_and_promotion_until_upsert_repairs_it(self):
        notes = self.publication.release_notes(self.registry.image, DIGEST, LOCK, None)
        expected_ref = {"ref": f"refs/tags/v{self.tag}", "object": {"type": "commit", "sha": LOCK["packaging_commit"]}}
        for defect, fields, ref in (
            ("missing lock", {"assets": []}, expected_ref),
            ("wrong lock checksum", {"assets": [{**LOCK_ASSET, "digest": self.old_digest}]}, expected_ref),
            ("unfinished upload", {"assets": [{**LOCK_ASSET, "state": "starter"}]}, expected_ref),
            ("duplicate lock", {"assets": [LOCK_ASSET, {**LOCK_ASSET, "id": 92}]}, expected_ref),
            ("wrong title", {"name": "Wrong title"}, expected_ref),
            ("missing source ref", {}, None),
            ("wrong source commit", {}, {**expected_ref, "object": {"type": "commit", "sha": "f" * 40}}),
        ):
            with self.subTest(defect=defect):
                self.release = {"id": 12, "tag_name": f"v{self.tag}", "name": f"v{self.tag}",
                                "draft": False, "body": notes, "assets": [dict(LOCK_ASSET)], **copy.deepcopy(fields)}
                self.ref = copy.deepcopy(ref)
                self.registry.tag = Mock()
                self.assertIsNone(self.publication.completed_bundle_digest(self.registry, self.tag, LOCK, REPOSITORY))
                with self.assertRaisesRegex(ValueError, "Expected completed release"):
                    reconcile_aliases(self.registry, self.tag, LOCK, REPOSITORY, lambda: LOCK)
                self.registry.tag.assert_not_called()
                self.upsert()
                self.assertEqual(self.publication.completed_bundle_digest(self.registry, self.tag, LOCK, REPOSITORY), DIGEST)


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
