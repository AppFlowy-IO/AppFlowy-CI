"""Exercise real Cargo capture, transport, shard ownership and ignored PostgreSQL selectors."""
import json
import os
import platform
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import cloud_member_binaries as member


class MemberArchiveTest(unittest.TestCase):
    @unittest.skipUnless(platform.system() == 'Linux' and platform.machine() == 'x86_64'
                         and shutil.which('cargo'), 'native AMD64 Linux Cargo fixture')
    def test_pack_restore_and_execute_on_separate_shards(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source'
            source.mkdir()
            previous = Path.cwd()
            os.chdir(source)
            self.addCleanup(os.chdir, previous)
            packages = ['database', 'pdf-exporter']
            Path('Cargo.toml').write_text('[workspace]\nresolver="2"\nmembers=["database","pdf-exporter"]\n')
            for name in packages:
                crate = source / name
                (crate / 'src').mkdir(parents=True)
                (crate / 'Cargo.toml').write_text(f'[package]\nname="{name}"\nversion="0.1.0"\nedition="2021"\n')
                (crate / 'build.rs').write_text('fn main() { std::fs::write(std::path::Path::new(&std::env::var("OUT_DIR").unwrap()).join("data"), "ok").unwrap(); }')
                (crate / 'src/lib.rs').write_text('''
/// ```
/// assert!(std::env::var_os("REAL_DOCTEST").is_some());
/// ```
pub fn example() {}
#[test]
fn fixture() {
    use std::io::Write;
    assert_eq!(std::env::current_dir().unwrap(), std::path::Path::new(env!("CARGO_MANIFEST_DIR")));
    assert_eq!(std::env::var("CARGO_PKG_NAME").unwrap(), env!("CARGO_PKG_NAME"));
    assert_eq!(std::fs::read_to_string(concat!(env!("OUT_DIR"), "/data")).unwrap(), "ok");
    writeln!(std::fs::OpenOptions::new().append(true).create(true).open(std::env::var("MEMBER_LOG").unwrap()).unwrap(), "{}", env!("CARGO_PKG_NAME")).unwrap();
}
#[test] #[ignore] fn measurement() { assert!(std::env::var_os("NOTIFICATION_TEST_DATABASE_URL").is_some()) }
''')
            tests = source / 'database/tests'
            tests.mkdir()
            (source / 'database/src/main.rs').write_text('fn main() { println!("ok"); }')
            (tests / 'delivery.rs').write_text('''
#[test] fn helper_bin() {
    let p=std::process::Command::new(env!("CARGO_BIN_EXE_database")).output().unwrap();
    assert_eq!(p.stdout, b"ok\\n");
}
''')
            subprocess.run(['cargo', 'generate-lockfile', '--offline'], check=True)
            subprocess.run(['git', 'init', '-q'], check=True)
            subprocess.run(['git', 'add', '.'], check=True)
            subprocess.run(['git', '-c', 'user.name=CI', '-c', 'user.email=ci@example.test',
                            'commit', '-qm', 'fixture'], check=True)
            log = Path(tmp) / 'executed'
            environment = {'SOURCE_SHA': member.command_output('git', 'rev-parse', 'HEAD'),
                           'CI_TOOLS_SHA': member.command_output('git', '-C', str(member.SCRIPT.parent),
                                                               'rev-parse', 'HEAD'),
                           'MEMBER_LOG': str(log), 'CARGO_INCREMENTAL': '0'}
            archive = Path(tmp) / 'bundle.tar.gz'
            with patch.dict(os.environ, environment):
                member.pack(archive, *packages)
                self.assertFalse(log.exists(), 'Producer executed a member test')
                with tarfile.open(archive) as tar:
                    self.assertFalse(any('.fingerprint' in path or path.endswith('.rlib') for path in tar.getnames()))
                shutil.rmtree('target')
                member.restore(archive)
                with self.assertRaisesRegex(ValueError, 'package selection'):
                    member.execute('check', packages[:1], [])
                with patch.dict(os.environ, {'CLOUD_MEMBER_SHARD': '3/4'}):
                    self.assertEqual(member.execute('run', packages, []), 0)
                self.assertEqual(log.read_text(), 'pdf-exporter\n')
                with patch.dict(os.environ, {'CLOUD_MEMBER_SHARD': '1/4'}):
                    self.assertEqual(member.execute('run', packages, []), 0)
                self.assertEqual(log.read_text(), 'pdf-exporter\ndatabase\n')
                with patch.dict(os.environ, {'NOTIFICATION_TEST_DATABASE_URL': 'fixture'}):
                    self.assertEqual(member.execute('postgres-lib', packages,
                                                    ['--exact', '--ignored', 'measurement']), 0)
                manifest = json.loads(Path(member.MANIFEST).read_text())
                manifest['workspace'] = str(Path(tmp) / 'wrong')
                with self.assertRaisesRegex(ValueError, 'workspace path'):
                    member.validate(manifest)
