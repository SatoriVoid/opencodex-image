#!/usr/bin/env python3
"""Remove only the three historical build tags from the OpenCodex GHCR package."""

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path


REPOSITORY = 'SatoriVoid/opencodex-image'
IMAGE = 'ghcr.io/satorivoid/opencodex'
VERSIONS = 'users/SatoriVoid/packages/container/opencodex/versions'
ANNOTATION = 'io.satorivoid.opencodex.naming-cleanup'
RUN_NUMBER = r'[1-9][0-9]*'
INDEX_MEDIA_TYPE = 'application/vnd.oci.image.index.v1+json'
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
TAG = re.compile(r'[\w][\w.-]{0,127}', re.ASCII)
OLD_TAGS = {
    '2.100.11-build-f48ebc12dab2ea11707b893bc1c1d183dd804a067a0c0163b19a591407e5ad12':
        'sha256:04cbf0a10bd4f07517f28eaea74d7abfd18d518e0c025f454bbb95f8fa416112',
    '2.100.12-build-9a64881f7dc6042ca82a4d6f59365f1da74e70642cde584aa1705abc4c96c088':
        'sha256:41945b91a8535a55025098a95e5c29c5c0594a0079e88f214c3d5ec4391e9fa0',
    '2.100.12-build-3177b62d389903978255b6be1fea4f8b0ed755565289251d2a32d0f83c72b36d':
        'sha256:f7eba9c0ef9e7a293b407c0350b96ce41ec217b574d65997ae311110399e50df',
}


def digest(raw):
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


class CommandRunner:
    """Stop and reap an interrupted client before allowing rollback to write."""

    def __init__(self):
        self.launching = False
        self.interruption = None

    def interrupt(self, signum, frame):
        if self.interruption is None:
            self.interruption = KeyboardInterrupt(signal.Signals(signum).name)
            if not self.launching:
                raise self.interruption

    def run(self, args, *, capture_output, timeout):
        assert capture_output
        prior = self.interruption
        # Defer the exception until we own the client, even during Popen startup.
        self.launching = True
        try:
            with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  start_new_session=True) as child:
                try:
                    self.launching = False
                    if self.interruption is not None and self.interruption is not prior:
                        raise self.interruption
                    stdout, stderr = child.communicate(timeout=timeout)
                except BaseException:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()
                    raise
                return subprocess.CompletedProcess(args, child.returncode, stdout, stderr)
        finally:
            self.launching = False


class Registry:
    def __init__(self, run):
        self.run = run

    def command(self, *args, missing_error=None):
        result = self.run(list(args), capture_output=True, timeout=90)
        if result.returncode == 0:
            return result.stdout
        if missing_error is not None and result.stderr.decode(errors='replace').strip() == missing_error:
            return None
        # Preserve a machine-readable HTTP status without echoing arbitrary
        # subprocess output, headers, or environment into CI logs.
        status = re.search(rb'\(HTTP ([0-9]{3})\)\s*\Z', result.stderr)
        suffix = f' (HTTP {status.group(1).decode()})' if status else ''
        raise RuntimeError(f'{args[0]} {args[1]} failed (exit {result.returncode}): {args[-1]}{suffix}')

    def versions(self):
        payload = self.command('gh', 'api', '--paginate', '--slurp', VERSIONS + '?per_page=100')
        assert payload is not None
        pages = json.loads(payload)
        if not isinstance(pages, list) or not pages or not all(isinstance(p, list) for p in pages):
            raise RuntimeError('invalid package pagination')
        versions, tags = {}, {}
        try:
            for page in pages:
                for row in page:
                    vid, name, names = row['id'], row['name'], row['metadata']['container']['tags']
                    if (type(vid) is not int or vid <= 0 or vid in versions
                            or not DIGEST.fullmatch(name) or not isinstance(names, list)):
                        raise ValueError()
                    versions[vid] = {'digest': name, 'tags': sorted(names)}
                    for tag in names:
                        if not TAG.fullmatch(tag) or tag in tags:
                            raise ValueError()
                        tags[tag] = name
        except (KeyError, TypeError, ValueError):
            raise RuntimeError('invalid or ambiguous package version inventory') from None
        return versions, tags

    def raw(self, target, *, allow_missing=False):
        ref = IMAGE + target
        return self.command('docker', 'buildx', 'imagetools', 'inspect', '--raw', ref,
                            missing_error=f'ERROR: {ref}: not found' if allow_missing else None)

    def exact_version(self, vid, *, allow_missing=False):
        data = self.command('gh', 'api', f'{VERSIONS}/{vid}',
                            missing_error='gh: Not Found (HTTP 404)' if allow_missing else None)
        return None if data is None else json.loads(data)

    def create(self, source, tags, annotation=None, *, preview=False):
        args = ['docker', 'buildx', 'imagetools', 'create']
        if preview:
            args += ['--dry-run']
        if annotation is not None:
            args += ['--annotation', f'index:{ANNOTATION}={annotation}']
        for tag in tags:
            if tag not in OLD_TAGS:
                raise RuntimeError(f'refusing to write non-allowlisted tag: {tag}')
            args += ['--tag', f'{IMAGE}:{tag}']
        return self.command(*args, f'{IMAGE}@{source}')

    def resolve(self, tag):
        raw = self.raw(':' + tag, allow_missing=True)
        return None if raw is None else digest(raw)

    def require_manifest(self, expected):
        raw = self.raw('@' + expected)
        if digest(raw) != expected:
            raise RuntimeError(f'manifest content disagrees with digest {expected}')
        return raw


def snapshot(registry, versions, tags, *, pending=None):
    pending = {} if pending is None else pending
    for tag, expected in OLD_TAGS.items():
        observed = registry.resolve(tag)
        if observed != tags.get(tag) or observed not in (None, expected, pending.get(tag)):
            raise RuntimeError(f'unexpected mapping for {tag}: registry={observed} API={tags.get(tag)}')
    for tag, expected in tags.items():
        if tag not in OLD_TAGS and registry.resolve(tag) != expected:
            raise RuntimeError(f'preserved tag disagrees with API: {tag}')
    indices, children = {}, set()
    for expected in OLD_TAGS.values():
        if sum(v['digest'] == expected for v in versions.values()) != 1:
            raise RuntimeError(f'original package version is missing or ambiguous: {expected}')
        raw = registry.require_manifest(expected)
        index = json.loads(raw)
        manifests = index.get('manifests')
        if not isinstance(manifests, list) or not manifests:
            raise RuntimeError(f'original digest is not a populated index: {expected}')
        for desc in manifests:
            child = desc['digest']
            if not DIGEST.fullmatch(child):
                raise RuntimeError(f'invalid descriptor in index {expected}')
            children.add(child)
        indices[expected] = raw.decode('utf-8')
    for child in sorted(children):
        registry.require_manifest(child)
    return {'versions': versions, 'tags': tags, 'original_indices': indices, 'children': sorted(children)}


def require_versions_preserved(before, observed):
    if any(observed.get(vid, {}).get('digest') != value['digest'] for vid, value in before.items()):
        raise RuntimeError('a pre-existing package version no longer matches the original ID and digest')


def require_exact_version(registry, vid, expected, tags):
    exact = registry.exact_version(vid)
    try:
        names = exact['metadata']['container']['tags']
        if (type(exact['id']) is int and exact['id'] == vid and exact['name'] == expected
                and isinstance(names, list) and sorted(names) == sorted(tags)):
            return
    except (KeyError, TypeError):
        pass
    raise RuntimeError('exact version readback does not match synthetic digest, ID and tags')


def require_cleanup_index(raw, originals, *, annotation=None):
    def unique_members(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise RuntimeError('duplicate JSON member in cleanup index')
        return result

    def invalid_constant(_):
        raise RuntimeError('non-JSON number in cleanup index')

    def load(data):
        return json.loads(data, object_pairs_hook=unique_members, parse_constant=invalid_constant)

    candidate = load(raw)
    annotations = candidate.get('annotations') if isinstance(candidate, dict) else None
    found = annotations.get(ANNOTATION) if isinstance(annotations, dict) else None
    if (not isinstance(found, str) or not re.fullmatch(f'{RUN_NUMBER}-{RUN_NUMBER}', found)
            or (annotation is not None and found != annotation)):
        raise RuntimeError('invalid cleanup annotation')
    if candidate.get('mediaType') == INDEX_MEDIA_TYPE:
        # Compare the complete structure, including all descriptors, ordering,
        # other annotations and field types; allow only JSON serialization changes.
        encoded = json.dumps(candidate, sort_keys=True)
        for original in originals:
            index = load(original)
            original_annotations = index.setdefault('annotations', {})
            if isinstance(original_annotations, dict) and ANNOTATION not in original_annotations:
                original_annotations[ANNOTATION] = found
                if json.dumps(index, sort_keys=True) == encoded:
                    return
    raise RuntimeError('cleanup index is not an allowlisted index plus the cleanup annotation')


def require_recoverable(registry, versions, pending, originals):
    for candidate in dict.fromkeys(pending.values()):
        matches = [(vid, version['tags']) for vid, version in versions.items()
                   if version['digest'] == candidate]
        if len(matches) != 1:
            raise RuntimeError('expected exactly one stranded synthetic package version')
        vid, names = matches[0]
        if set(names) != {tag for tag, target in pending.items() if target == candidate}:
            raise RuntimeError('stranded synthetic version has non-allowlisted tags')
        require_cleanup_index(registry.require_manifest(candidate), originals.values())
        require_exact_version(registry, vid, candidate, names)


def migrate(*, apply=False, env=None, run=subprocess.run, evidence=None):
    env = os.environ if env is None else env
    if apply and (
        env.get('GITHUB_REPOSITORY') != REPOSITORY
        or env.get('GITHUB_REF') != 'refs/heads/main'
        or any(not re.fullmatch(RUN_NUMBER, env.get(field, ''))
               for field in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT'))
    ):
        raise RuntimeError(f'apply requires {REPOSITORY}, refs/heads/main and numeric Actions run identity')
    report = {} if evidence is None else evidence
    report.update(image=IMAGE, mode='apply' if apply else 'dry-run')
    registry = Registry(run)
    versions, tags = registry.versions()
    pending = {tag: tags[tag] for tag, expected in OLD_TAGS.items() if tag in tags and tags[tag] != expected}
    if any(target in OLD_TAGS.values() for target in pending.values()):
        raise RuntimeError('unexpected mapping: an allowlisted tag points to the wrong original digest')
    before = snapshot(registry, versions, tags, pending=pending)
    if pending:
        require_recoverable(registry, versions, pending, before['original_indices'])
        recovery = report['recovery'] = {'pending': pending}
        if apply:
            # Only restore to fixed original digests. Leave the now-untagged
            # synthetic versions intact. Another run can resume after any write.
            restored = {tag: OLD_TAGS[tag] for tag in pending}
            for tag, expected in restored.items():
                if registry.resolve(tag) != pending[tag]:
                    raise RuntimeError(f'tag changed during recovery: {tag}')
                registry.create(expected, [tag])
            restored_versions, restored_tags = registry.versions()
            require_versions_preserved(versions, restored_versions)
            if restored_tags != (tags | restored):
                raise RuntimeError('package API did not return expected mappings after recovery')
            before = snapshot(registry, restored_versions, restored_tags)
            recovery['verified'] = restored
            versions, tags = restored_versions, restored_tags
    report['before'] = before
    present = {tag: expected for tag, expected in OLD_TAGS.items() if tag in tags}
    report['targets_present'] = present
    if not present or not apply:
        report['result'] = 'no-op' if apply else 'dry-run'
        return report

    annotation = f"{env['GITHUB_RUN_ID']}-{env['GITHUB_RUN_ATTEMPT']}"
    source = next(iter(present.values()))
    preview = registry.create(source, present, annotation, preview=True)
    if preview is None or not preview.endswith(b'\n'):
        raise RuntimeError('missing synthetic index preview')
    # Buildx appends exactly one newline when printing the dry-run manifest.
    raw = preview[:-1]
    synthetic = digest(raw)
    if synthetic in {v['digest'] for v in versions.values()} or synthetic in OLD_TAGS.values():
        raise RuntimeError('preview resolved to an original digest')
    require_cleanup_index(raw, [before['original_indices'][source]], annotation=annotation)
    report['synthetic'] = {'digest': synthetic, 'annotation': annotation, 'source': source}
    keep = {tag: expected for tag, expected in tags.items() if tag not in OLD_TAGS}
    try:
        registry.create(source, present, annotation)
        for tag in present:
            observed = registry.resolve(tag)
            if observed in OLD_TAGS.values() and observed == source:
                raise RuntimeError(f'{tag} resolved to an original digest instead of the synthetic index; did not move')
            if observed != synthetic:
                raise RuntimeError(f'{tag} did not move to expected synthetic digest (observed {observed})')
        if registry.require_manifest(synthetic) != raw:
            raise RuntimeError('synthetic registry bytes differ from preview')
        moved_versions, moved_tags = registry.versions()
        matches = [(vid, version) for vid, version in moved_versions.items() if version['digest'] == synthetic]
        if len(matches) != 1:
            raise RuntimeError('expected exactly one synthetic package version')
        vid, version = matches[0]
        if vid in versions:
            raise RuntimeError('synthetic ID collides with pre-existing package version ID')
        if version['tags'] != sorted(present):
            raise RuntimeError('synthetic version tags differ from intended targets')
        require_versions_preserved(versions, moved_versions)
        if any(moved_tags.get(tag) != expected for tag, expected in keep.items()):
            raise RuntimeError('preserved tag changed before deletion')
        require_exact_version(registry, vid, synthetic, present)
        report['synthetic']['version_id'] = vid
        registry.command('gh', 'api', '--method', 'DELETE', f'{VERSIONS}/{vid}')
        after_versions, after_tags = registry.versions()
        report['after'] = {'versions': after_versions, 'tags': after_tags}
        if (vid in after_versions or any(v['digest'] == synthetic for v in after_versions.values())
                or registry.exact_version(vid, allow_missing=True) is not None):
            raise RuntimeError('synthetic version deletion not confirmed by package API')
        if any(tag in after_tags or registry.resolve(tag) is not None for tag in OLD_TAGS):
            raise RuntimeError('allowlisted tag absence not confirmed by package API and registry')
    except (Exception, KeyboardInterrupt) as error:
        restored, problems = {}, {}
        report['rollback'] = {'verified': restored, 'problems': problems}
        for tag, expected in present.items():
            try:
                try:
                    observed = registry.resolve(tag)
                except Exception:
                    # Even when readback fails, attempt restoration to the known original.
                    observed = None
                if observed != expected:
                    registry.create(expected, [tag])
                if registry.resolve(tag) != expected:
                    raise RuntimeError('registry did not return original digest')
                restored[tag] = expected
            except (Exception, KeyboardInterrupt) as rollback_error:
                problems[tag] = str(rollback_error) or type(rollback_error).__name__
        try:
            _, restored_tags = registry.versions()
            report['rollback']['api_tags'] = {tag: restored_tags.get(tag) for tag in OLD_TAGS}
            if any(restored_tags.get(tag) != present.get(tag) for tag in OLD_TAGS):
                raise RuntimeError('package API did not return original tag mappings')
        except (Exception, KeyboardInterrupt) as rollback_error:
            problems['package_api'] = str(rollback_error) or type(rollback_error).__name__
        result = 'restoration incomplete' if problems else 'restoration verified'
        raise RuntimeError(f'{str(error) or type(error).__name__}; {result}') from error

    report['deletion_confirmed'] = True
    require_versions_preserved(versions, after_versions)
    after = snapshot(registry, after_versions, after_tags)
    report['after'] = after
    if any(after_tags.get(tag) != expected for tag, expected in keep.items()):
        raise RuntimeError('preserved tag mapping changed after deletion')
    if after['original_indices'] != report['before']['original_indices']:
        raise RuntimeError('original index bytes changed after deletion')
    report['result'] = 'removed'
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--apply', action='store_true', help='perform migration (main in the designated repository only)')
    parser.add_argument('--evidence', type=Path, default=Path('name-migration-evidence.json'))
    args = parser.parse_args()
    report = {}
    runner = CommandRunner()
    # Actions sends SIGINT followed by SIGTERM on cancellation. Handle either
    # first and let rollback (and evidence output) finish despite a second signal.
    handlers = {sig: signal.signal(sig, runner.interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        return main_with_runner(args, report, runner.run)
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def main_with_runner(args, report, run):
    try:
        migrate(apply=args.apply, run=run, evidence=report)
    except (Exception, KeyboardInterrupt) as error:
        report.update(result='failed', error=str(error) or type(error).__name__)
    # The runner workspace is ephemeral; also emit the report to retrievable Actions logs.
    encoded = json.dumps(report, indent=2, sort_keys=True)
    print(encoded)
    args.evidence.write_text(encoded + '\n', encoding='utf-8')
    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        targets = len(report.get('targets_present', {}))
        with Path(summary).open('a', encoding='utf-8') as file:
            file.write(f"### OpenCodex GHCR name migration: {report['result']}\n\n"
                       f"Allowlisted tags present at start: **{targets}**. "
                       "See step log for JSON evidence.\n")
    if report['result'] == 'failed':
        print(report['error'], file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
