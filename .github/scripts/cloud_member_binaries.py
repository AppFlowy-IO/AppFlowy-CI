#!/usr/bin/env python3
"""Transfer Cargo's native member test invocations between identical Ubuntu checkouts."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

from cloud_test_binaries import command_output, host_identity, source_revision, target_path, verify_amd64_executable

SCRIPT = Path(__file__).resolve()
MANIFEST = 'target/cloud-member-tests.json'


def identity():
    workspace = Path.cwd().resolve()
    revision = source_revision()
    ci_revision = command_output('git', '-C', str(SCRIPT.parent), 'rev-parse', 'HEAD')
    if revision != os.environ['SOURCE_SHA'] or ci_revision != os.environ['CI_TOOLS_SHA']:
        raise ValueError('Member binaries require the requested Cloud and CI tool checkouts')
    return dict(version=1, source_sha=revision, tools_sha=ci_revision, workspace=str(workspace),
                host=host_identity(), rustc=command_output('rustc', '-vV'))


def record(executable, *arguments):
    """Cargo invokes this target runner from each package's actual working directory."""
    workspace = Path(os.environ['MEMBER_BUILD_ROOT'])
    path = str(target_path(executable, workspace))
    env = {k: v for k, v in os.environ.items() if k.startswith(('CARGO_PKG_', 'CARGO_BIN_EXE_'))
           or k in ('OUT_DIR', 'CARGO_MANIFEST_DIR', 'CARGO_MANIFEST_PATH', 'CARGO_CRATE_NAME')}
    library_paths = [str(target_path(p, workspace)) for p in os.environ.get('LD_LIBRARY_PATH', '').split(':')
                     if p and Path(p).is_relative_to(workspace / 'target')]
    entry = dict(path=path, cwd=str(Path.cwd().resolve().relative_to(workspace)), args=arguments,
                 env=env, library_paths=library_paths)
    with open(os.environ['MEMBER_INVOCATIONS'], 'a') as out:
        print(json.dumps(entry), file=out)


def pack(archive, *packages):
    workspace = Path.cwd().resolve()
    manifest = identity()
    if not packages or len(packages) != len(set(packages)):
        raise ValueError('Expected the complete unique list of member packages')
    metadata = json.loads(command_output('cargo', 'metadata', '--locked', '--no-deps', '--format-version=1'))
    if Path(metadata['target_directory']) != workspace / 'target':
        raise ValueError('Member binaries require the default Cargo target directory')
    workspace_ids = set(metadata['workspace_members'])
    package_flags = [arg for name in packages for arg in ('-p', name)]
    host = next(s.split()[1] for s in manifest['rustc'].splitlines() if s.startswith('host: '))
    runner_key = 'CARGO_TARGET_' + host.upper().replace('-', '_') + '_RUNNER'
    files = set()
    targets = {}
    package_env = {}
    with tempfile.TemporaryDirectory() as temp:
        trace = Path(temp) / 'invocations'
        env = {**os.environ, runner_key: f'{SCRIPT} record', 'MEMBER_INVOCATIONS': str(trace),
               'MEMBER_BUILD_ROOT': str(workspace), 'RUSTDOC': str(SCRIPT),
               'MEMBER_REAL_RUSTDOC': os.environ.get('RUSTDOC') or 'rustdoc'}
        # Cargo selects exactly the harnesses that an ordinary unfiltered "cargo test" would run.
        # The target runner records them. Shard 1 runs rustdoc with the actual service fixtures.
        with tempfile.TemporaryFile(mode='w+') as messages:
            subprocess.run(['cargo', 'test', '--locked', '--no-fail-fast', '--message-format=json-render-diagnostics',
                            *package_flags, '--', '--test-threads=1'], env=env, stdout=messages, check=True)
            messages.seek(0)
            for line in messages:
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    print(line, end='')
                    continue
                if data.get('reason') == 'compiler-artifact' and data.get('executable'):
                    relative = str(target_path(data['executable'], workspace))
                    targets[relative] = (data['target'], data['package_id'])
                    files.add(relative)
                if data.get('reason') == 'build-script-executed' and data['package_id'] in workspace_ids:
                    package_env[data['package_id']] = dict(data.get('env', []))
                    for file in Path(data['out_dir']).rglob('*'):
                        if file.is_file():
                            files.add(str(target_path(file, workspace)))
        tests = [json.loads(line) for line in trace.read_text().splitlines()]
    if not tests or len({test['path'] for test in tests}) != len(tests):
        raise ValueError('Cargo produced missing or duplicate member test invocations')
    for test in tests:
        verify_amd64_executable(workspace / test['path'])
        target, package = targets[test['path']]
        test.update(kind=target['kind'], name=target['name'])
        test['env'].update(package_env.get(package, {}))
    for file in (workspace / 'target/debug').rglob('*.so*'):
        if file.is_file():
            files.add(str(target_path(file, workspace)))
    manifest.update(packages=list(packages), tests=tests)
    payload = json.dumps(manifest).encode()
    with tarfile.open(archive, 'w:gz', compresslevel=1, dereference=True) as tar:
        for name in sorted(files):
            tar.add(workspace / name, arcname=name, recursive=False)
        info = tarfile.TarInfo(MANIFEST)
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    print(f'Archived {len(tests)} member test harnesses for {manifest["source_sha"]}', flush=True)


def validate(manifest):
    if any(manifest.get(k) != v for k, v in identity().items()):
        raise ValueError('Member archive toolchain, host, checkouts or workspace path differ')
    if not manifest.get('packages') or not manifest.get('tests'):
        raise ValueError('Empty member binary manifest')
    workspace = Path.cwd().resolve()
    for test in manifest['tests']:
        target_path(test['path'], workspace)
        cwd = (workspace / test['cwd']).resolve()
        if not cwd.is_relative_to(workspace) or not (cwd / 'Cargo.toml').is_file():
            raise ValueError('Invalid member working directory')
        for directory in test['library_paths']:
            target_path(directory, workspace)
        if test['args'] != ['--test-threads=1']:
            raise ValueError('Unexpected arguments for member test executable')


def restore(archive):
    workspace = Path.cwd().resolve()
    with tarfile.open(archive, 'r:gz') as tar:
        names = set()
        for entry in tar.getmembers():
            name = str(target_path(entry.name, workspace))
            if name != entry.name or name in names or not entry.isfile():
                raise ValueError(f'Invalid member archive entry {entry.name}')
            names.add(name)
        manifest = json.load(tar.extractfile(MANIFEST))
        validate(manifest)
        if any(test['path'] not in names for test in manifest['tests']):
            raise ValueError('Member archive is missing a listed executable')
        tar.extractall(workspace, filter='data')
    for test in manifest['tests']:
        verify_amd64_executable(workspace / test['path'])
        if not os.access(test['path'], os.X_OK):
            raise ValueError(f'Member test is not executable: {test["path"]}')


def execute(mode, packages, test_args):
    workspace = Path.cwd().resolve()
    manifest = json.loads((workspace / MANIFEST).read_text())
    validate(manifest)
    if packages != manifest['packages']:
        raise ValueError('Member package selection differs from the compiled graph')
    if mode == 'check':
        return 0
    if mode not in ('run', 'postgres-lib', 'postgres-delivery'):
        raise ValueError('Unknown member execution mode')
    syslib = command_output('rustc', '--print', 'target-libdir')
    status = 0
    for test in manifest['tests']:
        if mode.startswith('postgres') and not (
            'lib' in test['kind'] or (mode == 'postgres-delivery' and 'test' in test['kind'] and test['name'] == 'delivery')
        ):
            continue
        env = {**os.environ, **test['env']}
        libs = [str(workspace / p) for p in test['library_paths']] + [syslib]
        if env.get('LD_LIBRARY_PATH'):
            libs.append(env['LD_LIBRARY_PATH'])
        env['LD_LIBRARY_PATH'] = os.pathsep.join(libs)
        command = [str(workspace / test['path']), *(test_args if mode.startswith('postgres') else test['args'])]
        if mode == 'run' and env.get('CLOUD_MEMBER_SHARD'):
            command.insert(0, str(SCRIPT.with_name('cloud_member_shard_runner.sh')))
        print(f'==> {test["cwd"]} / {test["name"]}', flush=True)
        run = subprocess.run(command, cwd=workspace / test['cwd'], env=env, check=False)
        if run.returncode:
            status = run.returncode if run.returncode > 0 else 128 - run.returncode
    return status


if __name__ == '__main__':
    args = sys.argv[1:]
    if args[:1] == ['record']:
        record(*args[1:])
    elif 'MEMBER_REAL_RUSTDOC' in os.environ:
        # Capture only Cargo unit and integration invocations. The real rustdoc runs on shard 1.
        if '--test' not in args:
            program = os.environ['MEMBER_REAL_RUSTDOC']
            os.execvp(program, [program, *args])
    elif args[:1] == ['pack']:
        pack(*args[1:])
    elif args[:1] == ['restore']:
        restore(*args[1:])
    else:
        separator = args.index('--')
        sys.exit(execute(args[0], args[1:separator], args[separator+1:]))
