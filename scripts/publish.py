#!/usr/bin/env python3
"""Publish two native images using registry metadata, without pulling layers."""
import base64
import hashlib
from http.client import HTTPException
import json
import os
import re
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from bundle import canonical, build_id, stable_version, checksum, resolve_clients, fetch_official

REPO = os.environ.get('GITHUB_REPOSITORY', 'SatoriVoid/opencodex-image')
IMAGE = 'satorivoid/opencodex'
API = 'https://api.github.com/repos/' + REPO
DIGEST = re.compile(r'sha256:[a-f0-9]{64}')
INDEX = 'application/vnd.oci.image.index.v1+json'


class Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = super().redirect_request(req, fp, code, msg, headers, newurl)
        if target and urlsplit(req.full_url).netloc != urlsplit(newurl).netloc:
            target.remove_header('Authorization')
        return target


def http(url, method='GET', data=None, headers=None, missing=False):
    for attempt in range(3):
        try:
            with build_opener(Redirect()).open(Request(url, data=data, method=method,
                    headers={'User-Agent': 'opencodex-image', **(headers or {})}), timeout=30) as response:
                return response.read()
        except HTTPError as error:
            if missing and error.code == 404:
                return None
            if error.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise RuntimeError(f'HTTP {error.code}: {method} {urlsplit(url).netloc}{urlsplit(url).path}') from None
        except (URLError, TimeoutError, HTTPException, OSError):
            if attempt == 2:
                raise RuntimeError(f'Network error: {method} {urlsplit(url).netloc}{urlsplit(url).path}') from None
        time.sleep(2)


def github(path, method='GET', data=None, missing=False):
    raw = http(API + path, method, None if data is None else canonical(data).encode(),
               {'Authorization': 'Bearer ' + os.environ['GH_TOKEN'],
                'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json'}, missing)
    return json.loads(raw) if raw else None


class Registry:
    def __init__(self, write=False):
        headers = {}
        if write:
            credentials = os.environ['GITHUB_ACTOR'] + ':' + os.environ['GH_TOKEN']
            headers['Authorization'] = 'Basic ' + base64.b64encode(credentials.encode()).decode()
        scope = 'pull,push' if write else 'pull'
        self.token = json.loads(http('https://ghcr.io/token?service=ghcr.io&scope=repository:' + IMAGE + ':' + scope,
                                     headers=headers))['token']

    def get(self, kind, reference, missing=False):
        raw = http('https://ghcr.io/v2/' + IMAGE + '/' + kind + '/' + reference,
                   headers={'Authorization': 'Bearer ' + self.token,
                            'Accept': INDEX + ', application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.docker.distribution.manifest.list.v2+json'}, missing=missing)
        if raw is not None and DIGEST.fullmatch(reference) and 'sha256:' + hashlib.sha256(raw).hexdigest() != reference:
            raise ValueError('Registry bytes do not match requested digest')
        return raw

    def images(self, reference, lock, only=None):
        raw = self.get('manifests', reference, missing=True)
        if raw is None:
            return {}
        value = json.loads(raw)
        candidates = value.get('manifests', [{'digest': 'sha256:' + hashlib.sha256(raw).hexdigest()}])
        result = {}
        expected = {'org.opencontainers.image.source': 'https://github.com/' + REPO,
                    'org.opencontainers.image.revision': lock['packaging_commit'],
                    'org.opencontainers.image.version': lock['upstream']['version'],
                    'io.satorivoid.opencodex.upstream.revision': lock['upstream']['commit'],
                    'io.satorivoid.opencodex.codex.version': lock['clients']['codex']['version'],
                    'io.satorivoid.opencodex.claude-code.version': lock['clients']['claude']['version']}
        for item in candidates:
            platform = item.get('platform', {})
            if platform and (platform.get('os') != 'linux' or platform.get('architecture') not in ('amd64', 'arm64')):
                continue
            child = self.get('manifests', item['digest'])
            manifest = json.loads(child)
            config = json.loads(self.get('blobs', manifest['config']['digest']))
            arch = config.get('architecture')
            if config.get('os') != 'linux' or arch not in ('amd64', 'arm64') or (only and arch != only):
                raise ValueError('Unexpected image platform')
            if any(config.get('config', {}).get('Labels', {}).get(k) != v for k, v in expected.items()):
                raise ValueError('Image metadata differs from resolved inputs')
            if arch in result:
                raise ValueError('Duplicate image platform')
            result[arch] = {'mediaType': manifest['mediaType'], 'digest': item['digest'], 'size': len(child),
                            'platform': {'os': 'linux', 'architecture': arch}}
        return result

    def put(self, tag, raw):
        http('https://ghcr.io/v2/' + IMAGE + '/manifests/' + tag, 'PUT', raw,
             {'Authorization': 'Bearer ' + self.token, 'Content-Type': INDEX})
        if self.get('manifests', tag) != raw:
            raise ValueError('Published manifest read-back differs')


def validate(lock):
    stable_version(lock['upstream']['version'])
    for commit in (lock['upstream']['commit'], lock['packaging_commit']):
        if not re.fullmatch('[a-f0-9]{40}', commit):
            raise ValueError('Invalid source commit')
    for client in ('codex', 'claude'):
        stable_version(lock['clients'][client]['version'])
        for arch in ('amd64', 'arm64'):
            checksum(lock['clients'][client]['artifacts'][arch]['sha256'], client)


def resolve():
    reuse = os.environ.get('REUSE_DIGEST', '')
    if reuse:
        if not DIGEST.fullmatch(reuse):
            raise ValueError('Invalid existing image digest')
        lock = json.loads(os.environ['REUSE_BUNDLE'])
    else:
        env = dict(os.environ, GITHUB_OUTPUT='')
        args = ['./scripts/resolve-upstream.sh']
        if os.environ.get('USER_VERSION'):
            args.append(os.environ['USER_VERSION'])
        upstream = dict(line.split('=', 1) for line in subprocess.check_output(args, env=env, text=True).splitlines())
        lock = {'upstream': upstream, 'packaging_commit': os.environ['GITHUB_SHA'],
                'clients': resolve_clients(fetch_official)}
    validate(lock)
    registry = Registry()
    try:
        images = registry.images(reuse or lock['upstream']['version'], lock)
    except ValueError:
        if reuse:
            raise
        images = {}
    complete = set(images) == {'amd64', 'arm64'}
    if reuse and not complete:
        raise ValueError('Existing artifact must contain both matching architectures')
    output = {'manifest': canonical(lock), 'version': lock['upstream']['version'],
              'build': str(not complete or (os.environ.get('FORCE_REBUILD') == 'true' and not reuse)).lower(),
              'amd64': images.get('amd64', {}).get('digest', ''), 'arm64': images.get('arm64', {}).get('digest', '')}
    with open(os.environ['GITHUB_OUTPUT'], 'a') as target:
        for name, value in output.items():
            print(f'{name}={value}', file=target)


def publish():
    lock = json.loads(os.environ['BUNDLE'])
    validate(lock)
    if github('/git/ref/heads/main')['object']['sha'] != os.environ['GITHUB_SHA']:
        raise ValueError('Refusing publication from an obsolete workflow revision')
    registry = Registry(write=True)
    images = {}
    for arch in ('amd64', 'arm64'):
        reference = os.environ[arch.upper() + '_DIGEST']
        if not DIGEST.fullmatch(reference):
            raise ValueError('Missing architecture digest')
        images.update(registry.images(reference, lock, only=arch))
    if set(images) != {'amd64', 'arm64'}:
        raise ValueError('Both architectures are required')
    version = lock['upstream']['version']
    tag = 'v' + version
    latest = github('/releases/latest', missing=True)
    if latest and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', latest['tag_name']):
        if tuple(map(int, latest['tag_name'][1:].split('.'))) > tuple(map(int, version.split('.'))):
            raise ValueError('Refusing to replace latest with an older OpenCodex version')
    existing = github('/releases/tags/' + tag, missing=True)
    # Refuse a stale client-only retry if a newer client set already completed.
    if existing:
        for client, label in (('codex', 'Codex CLI'), ('claude', 'Claude Code')):
            match = re.search(r'^- Bundled ' + label + r': `([0-9.]+)`$', existing.get('body', ''), re.M)
            if match and tuple(map(int, match[1].split('.'))) > tuple(map(int, lock['clients'][client]['version'].split('.'))):
                raise ValueError('Refusing to overwrite newer bundled clients')
    raw = canonical({'schemaVersion': 2, 'mediaType': INDEX,
                     'manifests': [images['amd64'], images['arm64']]}).encode()
    image_digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
    registry.put(version, raw)
    source = '/git/ref/tags/' + tag
    ref = github(source, missing=True)
    if ref is None:
        github('/git/refs', 'POST', {'ref': 'refs/tags/' + tag, 'sha': lock['packaging_commit']})
    elif ref['object']['sha'] != lock['packaging_commit']:
        github('/git/refs/tags/' + tag, 'PATCH', {'sha': lock['packaging_commit'], 'force': True})
    release = existing or github('/releases', 'POST', {'tag_name': tag, 'name': tag, 'draft': True, 'prerelease': False})
    lock_bytes = (canonical(lock) + '\n').encode()
    assets = [a for a in release.get('assets', []) if a['name'] == 'bundle.lock.json']
    if len(assets) != 1 or assets[0].get('digest') != 'sha256:' + hashlib.sha256(lock_bytes).hexdigest():
        for asset in assets:
            github('/releases/assets/' + str(asset['id']), 'DELETE')
        http('https://uploads.github.com/repos/' + REPO + '/releases/' + str(release['id']) + '/assets?name=bundle.lock.json',
             'POST', lock_bytes, {'Authorization': 'Bearer ' + os.environ['GH_TOKEN'], 'Content-Type': 'application/json'})
    notes = '\n'.join(['## OpenCodex ' + version, '',
        '- Upstream commit: `' + lock['upstream']['commit'] + '`',
        '- Packaging commit: `' + lock['packaging_commit'] + '`',
        '- Bundled Codex CLI: `' + lock['clients']['codex']['version'] + '`',
        '- Bundled Claude Code: `' + lock['clients']['claude']['version'] + '`',
        '- Image digest: `ghcr.io/' + IMAGE + '@' + image_digest + '`',
        '- bundle_id: `' + build_id(lock) + '`',
        '- Platforms: `linux/amd64`, `linux/arm64`',
        '- Image versions use plain semantic tags. Immutable rollback uses an image digest.']) + '\n'
    old = set(re.findall(r'sha256:[a-f0-9]{64}', existing.get('body', '') if existing else '')) - {image_digest}
    if old:
        notes += '\n## Previous image digests\n' + '\n'.join('- `' + d + '`' for d in sorted(old)) + '\n'
    github('/releases/' + str(release['id']), 'PATCH', {'name': tag, 'body': notes, 'draft': False,
                                                    'prerelease': False, 'make_latest': 'true'})
    saved = github('/releases/tags/' + tag)
    if saved['body'] != notes or saved['name'] != tag or saved['draft']:
        raise ValueError('Release read-back differs')
    for alias in (version.rsplit('.', 1)[0], version.split('.')[0], 'latest'):
        registry.put(alias, raw)
    print('Published ' + tag + ' and ghcr.io/' + IMAGE + ':latest at ' + image_digest)


if __name__ == '__main__':
    if REPO != 'SatoriVoid/opencodex-image':
        raise SystemExit('Unexpected repository')
    {'resolve': resolve, 'publish': publish}[sys.argv[1]]()
