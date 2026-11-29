import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/release.yml"


class PublicationTests(unittest.TestCase):
    def check_release(self, tag, *, force=False, fail=False):
        workflow = WORKFLOW.read_text()
        step = workflow.split("id: release\n", 1)[1].split("        run: |\n", 1)[1]
        command = "\n".join(line[10:] for line in step.split("\n\n  build_and_test:", 1)[0].splitlines()
                            if line.startswith("          "))
        with tempfile.TemporaryDirectory() as directory:
            gh = Path(directory) / "gh"
            gh.write_text(
                '#!/bin/sh\n'
                'case "$2" in\n'
                '  */v2.100.11|*/v2.100.11-build-old) echo false; exit 0 ;;\n'
                '  */v2.100.11-build-draft) echo true; exit 0 ;;\n'
                '  */v2.100.11-build-new) echo "gh: Not Found (HTTP 404)" >&2 ;;\n'
                '  *) echo "gh: Server Error (HTTP 500)" >&2 ;;\n'
                'esac\n'
                'exit 1\n'
            )
            gh.chmod(0o755)
            output = Path(directory) / "output"
            env = dict(os.environ, PATH=f"{directory}:{os.environ['PATH']}",
                       RELEASE_TAG=tag, FORCE_REBUILD=str(force).lower(),
                       GITHUB_REPOSITORY="example/image", GITHUB_OUTPUT=str(output))
            result = subprocess.run(["bash", "-eu", "-c", command], env=env, text=True,
                                    capture_output=True)
            if fail:
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("HTTP 500", result.stderr)
                return None
            self.assertEqual(result.returncode, 0, result.stderr)
            return dict(line.split("=", 1) for line in output.read_text().splitlines())

    def test_existing_app_release_does_not_skip_client_only_update(self):
        self.assertEqual(self.check_release("v2.100.11-build-new"),
                         {"skip": "false", "published": "false"})

    def test_repeat_skips_and_force_rebuild_keeps_publication_immutable(self):
        tag = "v2.100.11-build-old"
        self.assertEqual(self.check_release(tag), {"skip": "true", "published": "true"})
        self.assertEqual(self.check_release(tag, force=True), {"skip": "false", "published": "true"})

    def test_draft_release_does_not_skip_incomplete_publication(self):
        self.assertEqual(self.check_release("v2.100.11-build-draft"),
                         {"skip": "false", "published": "false"})

    def test_api_failure_is_not_treated_as_missing_release(self):
        self.check_release("v2.100.11-build-error", fail=True)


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
