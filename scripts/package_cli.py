"""Build the npm archive for the current platform. Never publishes it."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
import re
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from forge.core_artifact import application_lock, read_wheel, validate_bytes, verify_project_lock
from scripts.materialize_core import materialize
from forge.sandbox.assets import MANIFEST, VERSION, host_target, native_filename
from scripts.build_bridge import native_wheel, archive_symbols
from scripts.check_wheel import check as check_wheel, check_base, check_native
from scripts.evidence_gate import inventory_fingerprint, source_fingerprint


def build_fingerprint():
    if (ROOT / '.git').exists():
        return source_fingerprint(ROOT)
    # A release rehearsal runs on a source export without Git metadata.
    def files():
        for parent, directories, names in ROOT.walk():
            directories[:] = [d for d in directories if d not in {'node_modules', '.venv', '__pycache__'}]
            for name in names:
                yield (parent / name).relative_to(ROOT).as_posix()
    return inventory_fingerprint(ROOT, files())


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def run_logged(command, cwd, log):
    with log.open('a', encoding='utf-8') as stream:
        result = subprocess.run(command, cwd=cwd, stdout=stream, stderr=subprocess.STDOUT)
    if result.returncode:
        raise ValueError(f'Build command failed with exit code {result.returncode}; see {log}')


def export_terminal_constraints(uv, destination):
    lock = verify_project_lock(ROOT)
    materialize(ROOT)
    subprocess.run([uv, 'export', '--locked', '--no-dev', '--extra', 'terminal',
                    '--no-emit-project', '--no-emit-package', 'forge-core', '--no-header', '--no-annotate',
                    '--no-hashes', '--output-file', str(destination)],
                   cwd=ROOT, stdout=subprocess.DEVNULL, check=True)
    with destination.open('a', encoding='utf-8') as stream:
        stream.write('forge-core==' + lock['version'] + '\n')


def check_archive(archive, wheel_name):
    with tarfile.open(archive) as package_archive:
        names = package_archive.getnames()
        private_names = {'.npmrc', 'id_rsa', 'id_ed25519', 'credentials.json'}
        for name in names:
            parts = [part.casefold() for part in Path(name).parts]
            if any(part == '.env' or part.startswith('.env.') or part in private_names for part in parts) or '.venv' in parts or 'tests' in parts:
                raise ValueError('Private or development files leaked into the npm archive.')
        lock = verify_project_lock(ROOT)
        assets = 'package/assets/'
        native = native_filename()
        expected = {assets + wheel_name, assets + lock['filename'], assets + native}
        required = expected | {'package/lib/runtime.mjs', 'package/lib/tools.json','package/bin/forge.mjs', 'package/lib/install.mjs', 'package/assets/runtime.json',
                    'package/assets/constraints.txt', 'package/assets/' + wheel_name,
                    'package/LICENSE', 'package/THIRD_PARTY_NOTICES.md',
                    'package/licenses/pi.txt', 'package/licenses/deepseek-harness.txt'}
        if (len(names) != len(set(names)) or any(not entry.isfile() for entry in package_archive)
                or {name for name in names if name.endswith('.whl')} != expected
                or set(names) - required - {'package/README.md', 'package/package.json'}
                or not required.issubset(names)):
            raise ValueError('npm archive is incomplete.')
        def read(name):
            return package_archive.extractfile(name).read()

        manifest = json.loads(read(assets + 'runtime.json'))
        sdk, core = read(assets + wheel_name), read(assets + lock['filename'])
        component = read(assets + native)
        constraints = read(assets + 'constraints.txt')
        if (manifest.get('wheel') != {'file': wheel_name, 'sha256': sha256(sdk).hexdigest()}
                or manifest.get('core') != {'file': lock['filename'], 'sha256': sha256(core).hexdigest()}
                or manifest.get('native') != {'file': native, 'sha256': sha256(component).hexdigest(),
                                              'version': VERSION, 'target': host_target()}
                or manifest.get('constraints_sha256') != sha256(constraints).hexdigest()
                or manifest.get('tools_sha256') != sha256(read('package/lib/tools.json')).hexdigest()):
            raise ValueError('npm asset digest mismatch')
        validate_bytes(core, lock)
        with ZipFile(BytesIO(component)) as payload:
            check_native(payload, native)
        with ZipFile(BytesIO(sdk)) as wheel:
            check_base(wheel)
            if application_lock(wheel, filename=wheel_name) != lock:
                raise ValueError('npm application requires a different Core build')
        lines = constraints.decode('utf-8').splitlines()
        if (any(not re.match(r'^[\w.-]+==[^\s;/\\@]+(?:\s*;.*)?$', line) for line in lines)
                or [p for p in lines if re.match(r'(?i)^forge[-_.]+core==', p)] != ['forge-core==' + lock['version']]):
            raise ValueError('npm constraints must contain version pins only')
    return len(names)


def build(output):
    lock = verify_project_lock(ROOT)
    candidate = materialize(ROOT)
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    log = output / 'package-build.log'
    log.write_text('', encoding='utf-8')
    uv = shutil.which('uv')
    node = shutil.which('node')
    npm = shutil.which('npm')
    if not uv or not node or not npm:
        raise ValueError('Maintainer build requires uv and Node/npm.')
    npm = Path(npm).resolve()
    npm_cli = os.environ.get('npm_execpath') or (npm.parent / 'node_modules/npm/bin/npm-cli.js' if sys.platform == 'win32' else npm)
    npm_command = [node, str(npm_cli)]
    run_logged([*npm_command, 'ci', '--ignore-scripts'], ROOT, log)
    run_logged([sys.executable, str(ROOT / 'scripts/build_bridge.py')], ROOT, log)
    prepared_source = build_fingerprint()
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']['version']
    with tempfile.TemporaryDirectory(prefix='forge-npm-', dir=output) as temporary:
        stage = Path(temporary)
        if not stage.resolve().is_relative_to(output):
            raise ValueError('Package staging exceeds the selected output directory.')
        run_logged([uv, 'build', '--wheel', '--out-dir', str(stage / 'wheel')], ROOT, log)
        wheel, = (stage / 'wheel').glob('*.whl')
        wheel_report = check_wheel(wheel)
        native = native_wheel(json.loads((ROOT / MANIFEST).read_bytes()), stage)
        native_report = check_wheel(native)
        archive_symbols(stage, json.loads((ROOT / 'package-lock.json').read_bytes()))
        symbols = stage / 'node-pty-symbols.zip'
        symbols_hash = digest(symbols)
        private = output / 'private' / f'node-pty-{symbols_hash}.zip'
        private.parent.mkdir(exist_ok=True)
        if not private.exists():
            symbols.rename(private)
        if digest(private) != symbols_hash:
            raise ValueError('Private debug archive changed')
        with ZipFile(wheel) as archive:
            if application_lock(archive, filename=wheel.name) != lock:
                raise ValueError('Application wheel has a different Core lock')
        package = stage / 'package'
        shutil.copytree(ROOT / 'packaging/npm', package)
        for name in ('LICENSE', 'THIRD_PARTY_NOTICES.md'):
            shutil.copyfile(ROOT / name, package / name)
        shutil.copytree(ROOT / 'licenses', package / 'licenses')
        metadata = json.loads((package / 'package.json').read_text(encoding='utf-8'))
        if metadata['version'] != version:
            raise ValueError('npm and Python package versions differ.')
        metadata['os'] = [sys.platform]
        (package / 'package.json').write_text(json.dumps(metadata, indent=2) + '\n', encoding='utf-8')
        assets = package / 'assets'
        assets.mkdir()
        shutil.copyfile(wheel, assets / wheel.name)
        shutil.copyfile(native, assets / native.name)
        (assets / candidate.name).write_bytes(read_wheel(candidate, lock))
        constraints = assets / 'constraints.txt'
        export_terminal_constraints(uv, constraints)
        runtime = {'python_version': (ROOT / '.python-version').read_text(encoding='utf-8').strip(),
                   'wheel': {'file': wheel.name, 'sha256': digest(wheel)},
                   'native': {'file': native.name, 'sha256': native_report['sha256'],
                              'version': VERSION, 'target': host_target()},
                   'core': {'file': candidate.name, 'sha256': lock['sha256']},
                   'constraints_sha256': digest(constraints), 'tools_sha256': digest(package / 'lib/tools.json')}
        (assets / 'runtime.json').write_text(json.dumps(runtime, indent=2) + '\n', encoding='utf-8')
        packed = subprocess.run([*npm_command, 'pack', '--json', '--pack-destination', str(stage)],
                                cwd=package, check=True, capture_output=True, text=True, encoding='utf-8')
        packed_file = stage / json.loads(packed.stdout)[0]['filename']
        files = check_archive(packed_file, wheel_report['wheel'])
        # Keep a separately installable, versioned component for offline recovery.
        component = output / native.name
        if not component.exists():
            native.rename(component)
        if digest(component) != native_report['sha256']:
            raise ValueError('Native wheel already exists with different bytes')
        archive = output / packed_file.name
        if archive.exists():
            archive = output / f'{packed_file.stem}-{digest(packed_file)}.tgz'
        if not archive.exists():
            packed_file.rename(archive)
        elif digest(archive) != digest(packed_file):
            raise ValueError('Existing npm archive digest differs')
    if build_fingerprint() != prepared_source:
        raise ValueError('Source changed during package creation; rebuild the archive.')
    return {'status': 'pass', 'scope': 'npm-archive', 'archive': str(archive), 'sha256': digest(archive),
            'source_inventory_hash': prepared_source,
            'symbols_sha256': symbols_hash, 'native': native_report,
            'platforms': ['win32-x64'] if sys.platform == 'win32' else ['ubuntu-22.04-x64', 'ubuntu-24.04-x64'],
            'wheel': wheel_report, 'core': lock, 'files': files, 'published': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'dist')
    args = parser.parse_args()
    try:
        report = build(args.output_dir)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(json.dumps({'status': 'fail', 'reason': str(error)}))
        return 1
    (args.output_dir / 'npm-package-report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
