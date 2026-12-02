import hashlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/migrate-public-names.py'
SPEC = importlib.util.spec_from_file_location('name_migration', SCRIPT)
assert SPEC is not None and SPEC.loader is not None
migration = importlib.util.module_from_spec(SPEC)
if SCRIPT.exists():
    SPEC.loader.exec_module(migration)


IMAGE = 'ghcr.io/satorivoid/opencodex'
VERSIONS = 'users/SatoriVoid/packages/container/opencodex/versions'
ANNOTATION = 'io.satorivoid.opencodex.naming-cleanup'
OLD = dict(zip((
    '2.100.11-build-f48ebc12dab2ea11707b893bc1c1d183dd804a067a0c0163b19a591407e5ad12',
    '2.100.12-build-9a64881f7dc6042ca82a4d6f59365f1da74e70642cde584aa1705abc4c96c088',
    '2.100.12-build-3177b62d389903978255b6be1fea4f8b0ed755565289251d2a32d0f83c72b36d',
), (
    'sha256:04cbf0a10bd4f07517f28eaea74d7abfd18d518e0c025f454bbb95f8fa416112',
    'sha256:41945b91a8535a55025098a95e5c29c5c0594a0079e88f214c3d5ec4391e9fa0',
    'sha256:f7eba9c0ef9e7a293b407c0350b96ce41ec217b574d65997ae311110399e50df',
)))


def digest(raw):
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


class Registry:
    def __init__(self):
        self.indices = {}
        self.blobs = {}
        self.old = {}
        for tag in OLD:
            descriptors = []
            for kind in ('image', 'attestation'):
                raw = json.dumps({'schemaVersion': 2, 'kind': kind, 'fixture': tag}).encode()
                d = digest(raw)
                self.blobs[d] = raw
                descriptors.append({'digest': d, 'size': len(raw), 'annotations': {'kind': kind}})
            raw = json.dumps({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.index.v1+json',
                              'manifests': descriptors}, indent=2).encode()
            self.indices[digest(raw)] = raw
            self.old[tag] = digest(raw)
        self.children = set(self.blobs)
        self.ids = {d: i for i, d in enumerate([*self.indices, *sorted(self.children)], 10)}
        first, mid, last = self.old.values()
        self.refs = {**self.old, '2.100.11': first, '2.100.12': last,
                     'latest': last, 'upstream-keep': first, 'sha256-keep': mid}
        self.commands = []
        self.writes = []
        self.synthetic = None
        self.fault: str | None = None
        self.pending_new_id = 1000

    def reply(self, args, data=b'', error=b''):
        return subprocess.CompletedProcess(args, bool(error), data, error)

    def run(self, args, **kwargs):
        self.commands.append(args)
        if args == ['gh', 'api', '--paginate', '--slurp', VERSIONS + '?per_page=100']:
            rows = [{'id': i, 'name': d, 'metadata': {'container': {'tags': [
                t for t, target in self.refs.items() if target == d]}}} for d, i in self.ids.items()]
            if self.synthetic and self.fault == 'extra-version-tag':
                next(row for row in rows if row['name'] == self.synthetic)['metadata']['container']['tags'].append('canonical')
            if self.synthetic and self.fault == 'missing-original-before-delete':
                rows = [row for row in rows if row['name'] != min(self.children)]
            if self.synthetic and self.fault == 'wrong-version-id':
                next(row for row in rows if row['name'] == self.synthetic)['id'] = self.ids[next(iter(self.old.values()))]
            if self.synthetic and self.fault == 'rollback-api-mismatch' and any(op == 'restore' for op, _ in self.writes):
                for row in rows:
                    row['metadata']['container']['tags'] = [t for t in row['metadata']['container']['tags'] if t not in self.old]
            return self.reply(args, json.dumps([rows[:2], rows[2:]]).encode())
        if len(args) == 3 and args[:2] == ['gh', 'api'] and args[-1].startswith(VERSIONS + '/'):
            vid = int(args[-1].rsplit('/', 1)[-1])
            target = next((d for d, i in self.ids.items() if i == vid), None)
            if target is None:
                return self.reply(args, error=b'gh: Not Found (HTTP 404)\n')
            tag_names = [tag for tag, d in self.refs.items() if d == target]
            row = {'id': vid, 'name': target,
                   'metadata': {'container': {'tags': tag_names}}}
            if self.fault == 'wrong-direct-version':
                row['name'] = next(iter(self.old.values()))
            return self.reply(args, json.dumps(row).encode())
        if args[:4] == ['gh', 'api', '--method', 'DELETE']:
            self.writes.append(('delete', args[-1]))
            assert self.synthetic is not None and args[-1] == f'{VERSIONS}/{self.pending_new_id}', args
            if self.fault in ('delete-error', 'rollback-api-mismatch'):
                return self.reply(args, error=b'HTTP 500')
            del self.ids[self.synthetic]
            del self.indices[self.synthetic]
            self.refs = {t: d for t, d in self.refs.items() if d != self.synthetic}
            return self.reply(args)
        if args[:4] == ['docker', 'buildx', 'imagetools', 'create']:
            source = args[-1].removeprefix(IMAGE + '@')
            assert source in self.old.values(), args
            tags = [args[i + 1].removeprefix(IMAGE + ':') for i, v in enumerate(args) if v == '--tag']
            assert tags and set(tags) <= self.old.keys(), args
            if '--annotation' in args:
                key, value = args[args.index('--annotation') + 1].split('=', 1)
                assert key == f'index:{ANNOTATION}'
                index = json.loads(self.indices[source])
                index.setdefault('annotations', {})[ANNOTATION] = value
                raw = json.dumps(index).encode()
                if '--dry-run' in args:
                    return self.reply(args, raw + b'\n')
                self.writes.append(('move', tags))
                self.synthetic = digest(raw)
                self.indices[self.synthetic] = raw
                if self.pending_new_id in self.ids.values():
                    self.pending_new_id += 1
                self.ids[self.synthetic] = self.pending_new_id
                target = source if self.fault == 'original-digest' else self.synthetic
                for tag in tags:
                    self.refs[tag] = target
                if self.fault == 'partial-move':
                    self.refs[tags[-1]] = self.old[tags[-1]]
            else:
                self.writes.append(('restore', tags))
                assert len(tags) == 1 and source == self.old[tags[0]], args
                self.refs[tags[0]] = source
            return self.reply(args)
        if args[:4] == ['docker', 'buildx', 'imagetools', 'inspect']:
            ref = args[-1]
            if ref.startswith(IMAGE + '@'):
                d = ref.removeprefix(IMAGE + '@')
            elif ref.startswith(IMAGE + ':'):
                d = self.refs.get(ref.removeprefix(IMAGE + ':'))
            else:
                raise AssertionError(args)
            if '--raw' not in args or len(args) != 6:
                raise AssertionError(args)
            if d in self.indices or d in self.blobs:
                return self.reply(args, (self.indices | self.blobs)[d])
            return self.reply(args, error=f'ERROR: {ref}: not found\n'.encode())
        raise AssertionError(args)


ACTIONS = {
    'GITHUB_REPOSITORY': 'SatoriVoid/opencodex-image',
    'GITHUB_REF': 'refs/heads/main',
    'GITHUB_RUN_ID': '1234',
    'GITHUB_RUN_ATTEMPT': '2',
}


def persisted_registry(path):
    registry = Registry()
    if path.exists():
        state = json.loads(path.read_text())
        state['indices'] = {key: value.encode() for key, value in state['indices'].items()}
        registry.__dict__.update(state)
    return registry


def save_registry(registry, path):
    fields = ('refs', 'writes', 'ids', 'synthetic', 'pending_new_id')
    state = {field: getattr(registry, field) for field in fields}
    state['indices'] = {key: value.decode() for key, value in registry.indices.items()}
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state))
    tmp.replace(path)


def fake_command():
    path = Path(os.environ['FAKE_REGISTRY'])
    registry = persisted_registry(path)
    writes = len(registry.writes)
    result = registry.run([Path(sys.argv[0]).name, *sys.argv[1:]])
    if len(registry.writes) > writes:
        save_registry(registry, path)
        if registry.writes[-1][0] == os.environ.get('PAUSE_AFTER'):
            path.with_suffix('.ready').touch()
            time.sleep(2)
            # A surviving client would be able to mutate after the interruption.
            path.with_suffix('.late').touch()
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    return result.returncode


class MigrationTests(unittest.TestCase):
    def cli(self, directory, *, apply=True, pause_after='', run_id='1234'):
        path = Path(directory)
        for name in ('gh', 'docker'):
            command = path / name
            command.write_text(f'#!{sys.executable}\nimport sys\n'
                               f'sys.path.insert(0, {str(Path(__file__).parent)!r})\n'
                               'from test_name_migration import fake_command\n'
                               'raise SystemExit(fake_command())\n')
            command.chmod(0o700)
        driver = (f'import sys; sys.path.insert(0, {str(Path(__file__).parent)!r}); '
                  'from test_name_migration import migration, Registry; '
                  'migration.OLD_TAGS = Registry().old; raise SystemExit(migration.main())')
        args = [sys.executable, '-B', '-c', driver, '--evidence', str(path / 'report.json')]
        env = os.environ | ACTIONS | {'PATH': f'{path}:{os.environ["PATH"]}',
                                      'PYTHONDONTWRITEBYTECODE': '1',
                                      'GITHUB_STEP_SUMMARY': '', 'GITHUB_RUN_ID': run_id,
                                      'FAKE_REGISTRY': str(path / 'state.json'), 'PAUSE_AFTER': pause_after}
        return subprocess.Popen(args + (['--apply'] if apply else []), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def interrupt(self, child, state, sig):
        deadline = time.monotonic() + 10
        while not state.with_suffix('.ready').exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(state.with_suffix('.ready').exists(), child.poll())
        child.send_signal(sig)
        return child.communicate(timeout=10)

    def test_sigterm_reaps_inflight_client_and_verifies_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state.json'
            with self.cli(directory, pause_after='move') as child:
                _, stderr = self.interrupt(child, state, signal.SIGTERM)
                self.assertEqual(persisted_registry(state).refs, Registry().refs, stderr)
                self.assertEqual(child.returncode, 1, stderr)
            report = json.loads((state.parent / 'report.json').read_text())
            self.assertRegex(report['error'], 'SIGTERM.*restoration verified')
            self.assertEqual(report['rollback']['verified'], Registry().old)
            self.assertEqual(report['rollback']['api_tags'], Registry().old)
            self.assertFalse(state.with_suffix('.late').exists())

    def test_fresh_apply_recovers_after_sigkill_and_interrupted_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state.json'
            original = Registry()
            tags = list(original.old)
            with self.cli(directory, pause_after='move') as child:
                self.interrupt(child, state, signal.SIGKILL)
                self.assertEqual(child.returncode, -signal.SIGKILL)
            stranded = persisted_registry(state)
            abandoned = stranded.synthetic
            self.assertTrue(all(stranded.refs[tag] == abandoned for tag in tags))

            with self.cli(directory, apply=False, run_id='1235') as child:
                _, stderr = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 0, stderr)
            report = json.loads((state.parent / 'report.json').read_text())
            self.assertEqual(report['result'], 'dry-run')
            self.assertEqual(report['recovery']['pending'], dict.fromkeys(tags, abandoned))
            self.assertEqual(persisted_registry(state).writes, stranded.writes)

            state.with_suffix('.ready').unlink()
            with self.cli(directory, pause_after='restore', run_id='1235') as child:
                self.interrupt(child, state, signal.SIGKILL)
                self.assertEqual(child.returncode, -signal.SIGKILL)
            partial = persisted_registry(state)
            self.assertEqual(partial.refs[tags[0]], original.old[tags[0]])
            self.assertTrue(all(partial.refs[tag] == abandoned for tag in tags[1:]))

            with self.cli(directory, run_id='1236') as child:
                _, stderr = child.communicate(timeout=15)
                self.assertEqual(child.returncode, 0, stderr)
            final = persisted_registry(state)
            report = json.loads((state.parent / 'report.json').read_text())
            self.assertEqual(report['result'], 'removed')
            self.assertEqual(report['recovery']['verified'], {tag: original.old[tag] for tag in tags[1:]})
            self.assertEqual(final.refs, {tag: d for tag, d in original.refs.items() if tag not in original.old})
            self.assertEqual(final.ids, original.ids | {abandoned: stranded.ids[abandoned]})
            self.assertEqual(final.writes, [['move', tags], *(['restore', [tag]] for tag in tags),
                                           ['move', tags], ['delete', f'{VERSIONS}/1001']])

    def run_migration(self, registry, *, apply=False, evidence=None):
        from unittest.mock import patch

        with patch.object(migration, 'OLD_TAGS', registry.old, create=True):
            return migration.migrate(apply=apply, env=ACTIONS, run=registry.run, evidence=evidence)

    def test_dry_run_snapshots_paginated_inventory_and_never_writes(self):
        registry = Registry()
        report = {}
        self.run_migration(registry, evidence=report)
        self.assertEqual(report['result'], 'dry-run')
        self.assertEqual(report['before']['tags'], registry.refs)
        self.assertEqual(set(report['before']['original_indices']), set(registry.indices))
        self.assertEqual(registry.writes, [])

    def test_absent_tags_are_noop(self):
        registry = Registry()
        for tag in registry.old:
            del registry.refs[tag]
        report = {}
        self.run_migration(registry, apply=True, evidence=report)
        self.assertEqual(report['result'], 'no-op')
        self.assertEqual(registry.writes, [])

    def test_unexpected_old_mapping_fails_before_writes(self):
        registry = Registry()
        first, second = list(registry.old)[:2]
        registry.refs[first] = registry.refs[second]
        with self.assertRaisesRegex(RuntimeError, 'unexpected mapping'):
            self.run_migration(registry, apply=True)
        self.assertEqual(registry.writes, [])

    def test_stranded_candidates_fail_closed_before_any_restores(self):
        for fault, message in (
            ('spoofed-annotation-key', 'invalid cleanup annotation'),
            ('invalid-run', 'invalid cleanup annotation'),
            ('wrong-descriptor', 'not an allowlisted index'),
            ('duplicate-key', 'duplicate JSON member'),
            ('clean-tag', 'non-allowlisted tags'),
            ('direct-api-disagrees', 'exact version readback'),
        ):
            with self.subTest(fault=fault):
                registry = Registry()
                first, second = list(registry.old)[:2]
                source = registry.old[first]
                good = json.loads(registry.indices[source])
                good['annotations'] = {ANNOTATION: '12-3'}
                valid_raw = json.dumps(good).encode()
                valid_digest = digest(valid_raw)
                registry.indices[valid_digest] = valid_raw
                registry.ids[valid_digest] = 1001
                registry.refs[first] = valid_digest

                good['annotations'][ANNOTATION] = '12-4'
                if fault == 'spoofed-annotation-key':
                    good['annotations'] = {ANNOTATION + '.spoofed': '12-4'}
                elif fault == 'invalid-run':
                    good['annotations'][ANNOTATION] = '12-0'
                elif fault == 'wrong-descriptor':
                    good['manifests'][0]['size'] += 1
                raw = json.dumps(good).encode()
                if fault == 'duplicate-key':
                    raw = b'{"schemaVersion": 0, ' + raw[1:]
                candidate = digest(raw)
                registry.indices[candidate] = raw
                registry.ids[candidate] = 1002
                registry.refs[second] = candidate
                if fault == 'clean-tag':
                    registry.refs['latest'] = candidate
                if fault == 'direct-api-disagrees':
                    registry.fault = 'wrong-direct-version'
                before = registry.refs.copy()
                with self.assertRaisesRegex(RuntimeError, message):
                    self.run_migration(registry, apply=True)
                self.assertEqual(registry.refs, before)
                self.assertEqual(registry.writes, [])

    def test_move_then_delete_only_synthetic_preserves_all_originals(self):
        registry = Registry()
        original_ids = registry.ids.copy()
        original_indices = registry.indices.copy()
        keep = {tag: d for tag, d in registry.refs.items() if tag not in registry.old}
        missing = next(iter(registry.old))
        del registry.refs[missing]
        report = self.run_migration(registry, apply=True)
        self.assertEqual(report['result'], 'removed')
        self.assertEqual(registry.writes, [('move', [t for t in registry.old if t != missing]),
                                           ('delete', f'{VERSIONS}/1000')])
        self.assertEqual(registry.ids, original_ids)
        self.assertEqual(registry.indices, original_indices)
        self.assertEqual(registry.refs, keep)
        delete_at = registry.commands.index(['gh', 'api', '--method', 'DELETE', f'{VERSIONS}/1000'])
        for d in original_ids:
            self.assertIn(['docker', 'buildx', 'imagetools', 'inspect', '--raw', f'{IMAGE}@{d}'],
                          registry.commands[delete_at + 1:])

    def test_invalid_synthetic_states_never_delete_and_restore_tags(self):
        for fault, message in (
            ('extra-version-tag', 'synthetic version tags'),
            ('missing-original-before-delete', 'pre-existing package version'),
            ('wrong-version-id', 'ambiguous package version inventory'),
            ('wrong-direct-version', 'exact version readback'),
            ('original-digest', 'original digest'),
            ('partial-move', 'did not move'),
        ):
            with self.subTest(fault=fault):
                registry = Registry()
                registry.fault = fault
                before = registry.refs.copy()
                with self.assertRaisesRegex(RuntimeError, message):
                    self.run_migration(registry, apply=True)
                self.assertEqual(registry.refs, before)
                self.assertNotIn('delete', [op for op, _ in registry.writes])

    def test_delete_failure_restores_and_verifies_original_tag_refs(self):
        registry = Registry()
        registry.fault = 'delete-error'
        before = registry.refs.copy()
        evidence = {}
        with self.assertRaisesRegex(RuntimeError, 'restoration verified'):
            self.run_migration(registry, apply=True, evidence=evidence)
        self.assertEqual(registry.refs, before)
        self.assertEqual(evidence['rollback']['verified'], registry.old)
        self.assertEqual([op for op, _ in registry.writes], ['move', 'delete', 'restore', 'restore', 'restore'])

    def test_rollback_does_not_claim_verified_when_api_disagrees(self):
        registry = Registry()
        registry.fault = 'rollback-api-mismatch'
        report = {}
        with self.assertRaisesRegex(RuntimeError, 'restoration incomplete'):
            self.run_migration(registry, apply=True, evidence=report)
        self.assertIn('package_api', report['rollback']['problems'])

    def test_cli_guards_apply_and_writes_failure_evidence(self):
        import os
        import sys
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory) / 'evidence.json'
            result = subprocess.run([sys.executable, '-B', str(SCRIPT), '--apply', '--evidence', str(evidence)],
                                    env=os.environ | {'GITHUB_REPOSITORY': 'not-the-target'},
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1, result)
            self.assertNotIn('Traceback', result.stderr)
            self.assertRegex(result.stderr, 'apply requires')
            self.assertEqual(json.loads(evidence.read_text())['result'], 'failed')

    def test_apply_requires_exact_repository_and_main_before_registry_access(self):
        def unexpected(*args, **kwargs):
            self.fail('wrong context reached subprocess')

        for field, value in (
            ('GITHUB_REPOSITORY', 'satorivoid/opencodex-image'),
            ('GITHUB_REF', 'refs/heads/wip/clean-release-names'),
            ('GITHUB_RUN_ID', 'invalid'),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, 'apply requires'):
                migration.migrate(apply=True, env=ACTIONS | {field: value}, run=unexpected)
