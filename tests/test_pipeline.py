import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/release.yml"
IMAGE = "ghcr.io/example/image"
TAG = "2.100.12"
DIGEST = "sha256:" + "1" * 64
COMMIT = "a" * 40
BUNDLE = json.dumps({"clients": {"codex": {"version": "1.0.0"}}, "packaging_commit": COMMIT,
                     "upstream": {"version": TAG}}, sort_keys=True, separators=(",", ":"))
BUNDLE_ID = hashlib.sha256(BUNDLE.encode()).hexdigest()


class PublicationTests(unittest.TestCase):
    def check_release(self, *, identity=BUNDLE_ID, force=False, fail=None, draft=False,
                      registry_digest=DIGEST, null_response=False):
        workflow = WORKFLOW.read_text()
        step = workflow.split("id: release\n", 1)[1].split("\n\n  build_and_test:", 1)[0]
        if "        run: |\n" in step:
            command = "\n".join(line[10:] for line in step.split("        run: |\n", 1)[1].splitlines())
        else:
            command = step.split("        run: ", 1)[1].strip()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            gh = path / "gh"
            gh.write_text(
                '#!/bin/sh\n'
                'if [ "$GH_FAIL" = "503" ]; then echo "gh: Unavailable (HTTP 503)" >&2; exit 1; fi\n'
                'case "$2" in */git/ref/tags/*) printf "%s\\n" "$SOURCE_REF";; *) printf "%s\\n" "$RELEASE";; esac\n'
            )
            gh.chmod(0o755)
            docker = path / "docker"
            docker.write_text('#!/bin/sh\nprintf "{\\"digest\\": \\"%s\\"}\\n" "$REGISTRY_DIGEST"\n')
            docker.chmod(0o755)
            output = path / "output"
            source_ref = {"ref": f"refs/tags/v{TAG}", "object": {"type": "commit", "sha": COMMIT}}
            asset = {"name": "bundle.lock.json", "state": "uploaded",
                     "digest": "sha256:" + hashlib.sha256((BUNDLE + "\n").encode()).hexdigest()}
            release = {"tag_name": f"v{TAG}", "name": f"v{TAG}", "draft": draft, "assets": [asset],
                       "body": f"- Image digest: `{IMAGE}@{DIGEST}`\n- bundle_id: `{identity}`"}
            env = dict(os.environ, PATH=f"{directory}:{os.environ['PATH']}", IMAGE=IMAGE,
                       IMAGE_TAG=TAG, BUNDLE=BUNDLE, RELEASE_TAG=f"v{TAG}",
                       FORCE_REBUILD=str(force).lower(), GH_FAIL=fail or "", RELEASE=json.dumps(None if null_response else release),
                       REGISTRY_DIGEST=registry_digest, SOURCE_REF=json.dumps(source_ref),
                       GITHUB_REPOSITORY="example/image", GITHUB_OUTPUT=str(output))
            return subprocess.run(["bash", "-eu", "-c", command], env=env, cwd=ROOT, text=True,
                                  capture_output=True), (output.read_text() if output.exists() else "")

    def assert_decision(self, expected, **kwargs):
        result, output = self.check_release(**kwargs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(dict(line.split("=", 1) for line in output.splitlines()), expected)

    def test_existing_semantic_release_does_not_skip_client_only_update(self):
        old = hashlib.sha256(BUNDLE.replace("1.0.0", "0.9.9").encode()).hexdigest()
        self.assert_decision({"skip": "false", "published": "false"}, identity=old)

    def test_repeat_skips_and_force_rebuild_preserves_completed_bundle(self):
        self.assert_decision({"skip": "true", "published": "true"})
        self.assert_decision({"skip": "false", "published": "true"}, force=True)

    def test_draft_release_does_not_skip_incomplete_publication(self):
        self.assert_decision({"skip": "false", "published": "false"}, draft=True)

    def test_api_failure_is_not_treated_as_missing_release(self):
        result, output = self.check_release(fail="503")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("HTTP 503", result.stderr)
        self.assertEqual(output, "")

    def test_malformed_or_ambiguous_bundle_id_fails_closed(self):
        for identity in ("short", f"{BUNDLE_ID}`\n- bundle_id: `{BUNDLE_ID}"):
            with self.subTest(identity=identity):
                result, output = self.check_release(identity=identity)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("bundle_id", result.stderr)
                self.assertEqual(output, "")

    def test_successful_api_response_with_null_record_fails_closed(self):
        result, output = self.check_release(null_response=True)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("Unexpected null GitHub response", result.stderr)
        self.assertEqual(output, "")

    def test_matching_record_requires_same_registry_digest(self):
        result, output = self.check_release(registry_digest="sha256:" + "9" * 64)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("does not match", result.stderr)
        self.assertEqual(output, "")

    def test_changed_lock_always_builds_by_digest_before_recording(self):
        workflow = WORKFLOW.read_text()
        publish = workflow.split("\n  publish:\n", 1)[1].split("\n  promote:\n", 1)[0]
        self.assertNotIn("publication.py recover", publish)
        self.assertIn("push-by-digest=true", publish)
        self.assertLess(publish.index("actions/attest-build-provenance@"), publish.index("publication.py record"))

    def test_workflow_does_not_push_a_known_stale_or_historical_build(self):
        workflow = WORKFLOW.read_text()
        publish = workflow.split("\n  publish:\n", 1)[1].split("\n  release:\n", 1)[0]
        push = publish.split("- name: Build and push bundle by digest", 1)[1]
        self.assertIn("publication.py current", publish.split("- name: Build and push bundle by digest", 1)[0])
        self.assertIn("if: steps.current.outputs.current == 'true'", push.split("uses:", 1)[0])
        self.assertIn("needs.publish.outputs.digest != ''", workflow.split("\n  release:\n", 1)[1])

    def test_release_uses_only_the_digest_returned_by_successful_recording(self):
        workflow = WORKFLOW.read_text()
        publish = workflow.split("\n  publish:\n", 1)[1].split("\n  release:\n", 1)[0]
        self.assertIn("digest: ${{ steps.record.outputs.digest }}", publish)
        self.assertIn("id: record", publish.split("- name: Record verified semantic image tag", 1)[1])

    def test_workflow_upserts_semantic_release_after_recording_the_digest(self):
        workflow = WORKFLOW.read_text()
        release = workflow.split("\n  release:\n", 1)[1].split("\n  promote:\n", 1)[0]
        self.assertIn("publication.py release", release)
        self.assertIn("needs: [resolve, publish]", release)


class BuildContextTests(unittest.TestCase):
    def test_lock_is_copied_into_each_build_context_and_consumed_by_docker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            upstream = root / "upstream"
            upstream.mkdir()
            (upstream / "Dockerfile").write_text("FROM scratch\n")
            (upstream / ".dockerignore").write_text("**\n!src/**")
            lock = root / "bundle.lock.json"
            lock.write_text('{"packaging_commit":"test-fixture"}\n')
            subprocess.run([str(ROOT / "scripts/prepare-tools-dockerfile.sh"), str(upstream),
                            str(lock)], cwd=ROOT, check=True, capture_output=True)
            self.assertEqual((upstream / lock.name).read_bytes(), lock.read_bytes())
            dockerfile = (upstream / "Dockerfile.packaged").read_text()
            copy = "COPY bundle.lock.json /usr/local/share/opencodex/bundle.lock.json"
            self.assertIn(copy, dockerfile)
            self.assertIn("artifacts", dockerfile.split(copy, 1)[1])
            self.assertNotIn("ARG CODEX_VERSION=", dockerfile)
            self.assertEqual((upstream / "Dockerfile.packaged.dockerignore").read_text(),
                             "**\n!src/**\n!bundle.lock.json\n!check-client-versions.js\n")
