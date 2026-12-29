"""Native delivery policy, independent of privileged execution."""
from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from forge.sandbox.assets import BINARIES, PTY, host_target, validate_inventory
from scripts.build_bridge import ROOT, SYMBOLS, archive_symbols, select_asset


def test_asset_policy_selects_only_runtime_prebuilds_and_keeps_licenses():
    for target, binaries in BINARIES.items():
        for name in binaries:
            assert select_asset(name, target)
        for other in BINARIES.keys() - {target}:
            assert not select_asset(PTY + other + '/pty.node', target)
        for name in [*SYMBOLS, 'node_modules/zod/src/v3/tests/a.ts',
                     'node_modules/node-pty/third_party/conpty/version/win10-x64/conpty.dll']:
            assert not select_asset(name, target)
        for name in ('node_modules/zod/src/v3/tests/LICENSE', 'node_modules/ajv/dist/refs/json-schema-07.json',
                     'node_modules/new/tests/loader.js', 'node_modules/undici/index.d.ts',
                     'node_modules/node-pty/lib/windowsPtyAgent.js.map'):
            assert select_asset(name, target)


def test_debug_symbols_are_recoverable_by_binary_digest(tmp_path):
    archive_symbols(tmp_path, json.loads((ROOT / 'package-lock.json').read_bytes()))
    with ZipFile(tmp_path / 'node-pty-symbols.zip') as archive:
        index = json.loads(archive.read('index.json'))
        assert {entry['path'] for entry in index['symbols']} == SYMBOLS
        for entry in index['symbols']:
            binary = ROOT / Path(entry['path']).with_suffix('.node')
            assert entry['binary_sha256'] == sha256(binary.read_bytes()).hexdigest()
            assert entry['sha256'] == sha256(archive.read(entry['path'])).hexdigest()


def test_sandbox_closure_rejects_missing_mismatched_or_wrong_arch_binaries():
    inventory = json.loads((ROOT / 'sandbox_bridge/runtime-manifest.json').read_bytes())
    def read(name):
        return (ROOT / name).read_bytes()
    binary = BINARIES[host_target()][0]
    with pytest.raises(ValueError, match='missing'):
        validate_inventory({**inventory, 'files': [entry for entry in inventory['files']
                            if entry['path'] != binary]}, read)
    with pytest.raises(ValueError, match='architecture'):
        validate_inventory(inventory, lambda name: b'not x64' if name == binary else read(name))
    with pytest.raises(ValueError, match='platform'):
        validate_inventory({**inventory, 'target': 'darwin-arm64'}, read)
    with pytest.raises(ValueError, match='dependency version'):
        validate_inventory(inventory, lambda name: b'{"version":"0"}' if name == 'node_modules/node-pty/package.json'
                           else read(name))
