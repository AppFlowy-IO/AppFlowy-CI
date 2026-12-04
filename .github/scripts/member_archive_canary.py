"""Read the two approved private runs for the isolated four-shard archive canary."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import zipfile

# The canary wrapper lives in its own checkout. Import the artifact verifier from
# the exact reviewed tools commit used by the producer and its public consumers.
sys.path.insert(0, str(Path.cwd() / 'ci-tools/.github/scripts'))
from download_cloud_test_binaries import download_artifact, transfer
from request_image_build import API_ROOT, REPOSITORY, api

SERVICES = ('cloud', 'worker', 'search', 'mcp', 'ai')
# Receipts bind repo, ID, workflow, branch, workflow SHA, display title and source.
# No choice of manual inputs can switch this validation to another revision.
RECEIPTS = {'member': 'd5e7cb1153a3a1036249279fdc59971c621f5a654d01f0df68db92ae5715aa48', 'images': 'ab5e6430060e8bec18a28e5730bf39cc9ce3ec5534ffef496937f7a07b4b02cc'}


def source():
    sha = os.environ['SOURCE_SHA']
    if not re.fullmatch(r'[a-f0-9]{40}', sha):
        raise ValueError('Expected an immutable source commit')
    return sha


def artifacts(kind):
    run_id = os.environ['MEMBER_RUN_ID' if kind == 'member' else 'IMAGE_RUN_ID']
    if not re.fullmatch(r'[1-9][0-9]*', run_id):
        raise ValueError('Expected a positive private run ID')
    run = api('GET', f'{API_ROOT}/runs/{run_id}')
    identity = [run['repository']['full_name'], run['id'], run['path'], run['head_branch'],
                run['head_sha'], run['display_title'], source()]
    encoded = json.dumps(identity, separators=(',', ':')).encode()
    if hashlib.sha256(encoded).hexdigest() != RECEIPTS[kind]:
        raise ValueError('Private workflow, run, source or request identity differs from the approved receipt')
    if (run['id'] != int(run_id) or run['repository']['private'] is not True or
            run['event'] != 'workflow_dispatch' or run['conclusion'] != 'success' or
            run['status'] != 'completed' or run['run_attempt'] != 1):
        raise ValueError('Expected a successful first attempt of the approved private workflow')

    listing = api('GET', f'{API_ROOT}/runs/{run_id}/artifacts?per_page=100')
    expected = {f'cloud-member-test-binaries-{source()}'} if kind == 'member' else {
        *(f'docker-image-{s}' for s in SERVICES),
        'private-image-lock-' + run['display_title'].split()[2],
    }
    if len(listing['artifacts']) != listing['total_count']:
        raise ValueError('Incomplete private artifact inventory')
    selected = {}
    for item in listing['artifacts']:
        name = item['name']
        if name in expected:
            if (name in selected or item['expired'] or item['workflow_run']['id'] != int(run_id)
                    or item['size_in_bytes'] <= 0 or not re.fullmatch(r'sha256:[a-f0-9]{64}', item.get('digest') or '')):
                raise ValueError('Ambiguous, expired or unverified private artifact')
            selected[name] = item
    if set(selected) != expected:
        raise ValueError('Missing required private artifacts')
    return selected


def run(task):
    if task == 'verify':
        for kind in RECEIPTS:
            artifacts(kind)
        print('Both private runs and all seven required artifacts match.')
        return
    root = Path(os.environ['RUNNER_TEMP'])
    token = os.environ['GH_TOKEN']
    if task == 'member':
        item, = artifacts('member').values()
        name = 'cloud-member-tests.tar.gz'
        download_artifact(item, root / name, token, archive_name=name)
    elif task == 'images':
        selected = artifacts('images')
        for service in SERVICES:
            name = f'appflowy_{service}.tar.gz'
            download_artifact(selected[f'docker-image-{service}'], root / 'private-cloud-images' / name,
                              token, archive_name=name)
        item, = [a for name, a in selected.items() if name.startswith('private-image-lock-')]
        dest = root / 'private-dependencies'
        dest.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as temp:
            path = Path(temp) / 'manifest.zip'
            transfer(f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/{item['id']}/zip",
                     path, item, token)
            with zipfile.ZipFile(path) as archive:
                if archive.namelist() != ['published-images.json']:
                    raise ValueError('Unexpected private manifest payload')
                with archive.open('published-images.json') as data, (dest / 'published-images.json').open('wb') as out:
                    shutil.copyfileobj(data, out)
    else:
        raise ValueError('Unknown canary step')


if __name__ == '__main__':
    run(sys.argv[1])
