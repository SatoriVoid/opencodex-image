import importlib.util
from pathlib import Path
import subprocess
import unittest

SPEC = importlib.util.spec_from_file_location('migration_diagnostics', Path(__file__).resolve().parents[1] / 'scripts/migrate-public-names.py')
assert SPEC is not None and SPEC.loader is not None
migration = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(migration)


class MigrationDiagnosticsTests(unittest.TestCase):
    def test_api_failure_retains_only_http_status_not_arbitrary_stderr(self):
        def run(args, **kwargs):
            return subprocess.CompletedProcess(args, 1, b'', b'gh: admin permission required; PRIVATE_MARKER (HTTP 403)\n')
        registry = migration.Registry(run)
        with self.assertRaises(RuntimeError) as caught:
            registry.command('gh', 'api', '--method', 'DELETE', migration.VERSIONS + '/1680147146')
        self.assertIn('HTTP 403', str(caught.exception))
        self.assertNotIn('PRIVATE_MARKER', str(caught.exception))
        self.assertNotIn('admin permission required', str(caught.exception))

    def test_api_failure_uses_terminal_cli_status_not_status_in_server_message(self):
        def run(args, **kwargs):
            return subprocess.CompletedProcess(args, 1, b'', b'gh: upstream says (HTTP 403) (HTTP 500)\n')
        with self.assertRaises(RuntimeError) as caught:
            migration.Registry(run).command('gh', 'api', migration.VERSIONS)
        self.assertIn('HTTP 500', str(caught.exception))
        self.assertNotIn('HTTP 403', str(caught.exception))

    def test_failure_without_status_does_not_echo_process_output(self):
        def run(args, **kwargs):
            return subprocess.CompletedProcess(args, 1, b'PRIVATE_STDOUT', b'PRIVATE_STDERR')
        with self.assertRaises(RuntimeError) as caught:
            migration.Registry(run).command('gh', 'api', migration.VERSIONS)
        self.assertNotIn('PRIVATE_', str(caught.exception))
