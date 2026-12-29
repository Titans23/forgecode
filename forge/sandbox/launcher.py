"""Verify sandbox code and resolve installed tool paths once before task admission."""
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from forge.protocol import ContractError
from forge.sandbox.assets import MANIFEST, VERSION, packaged_inventory, validate_inventory


_SOURCE = Path(__file__).resolve().parents[2]
_DEVELOPMENT = (_SOURCE / 'sandbox_bridge/package.json').is_file() and (_SOURCE / 'pyproject.toml').is_file()
ROOT = _SOURCE if _DEVELOPMENT else _SOURCE / 'forge_code_native'


def unavailable(message):
    raise ContractError(message, kind='SANDBOX_UNAVAILABLE', code=-32010)


def verify_asset(root: Path, asset: dict) -> Path:
    root = root.resolve(strict=True)
    value = asset.get('path')
    if not isinstance(value, str) or not value or '\\' in value or Path(value).is_absolute():
        unavailable('Asset path is outside trusted root')
    lexical = root / value
    if '..' in Path(value).parts:
        unavailable('Asset path is outside trusted root')
    try:
        resolved = lexical.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            unavailable('Asset path is outside trusted root')
        if sha256(resolved.read_bytes()).hexdigest() != asset.get('sha256'):
            unavailable('Asset integrity mismatch')
    except OSError:
        unavailable('Required installed asset is unavailable')
    return resolved


@dataclass(frozen=True)
class TrustedRuntime:
    root: Path
    node: Path
    entry: Path
    manifest_hash: str
    tools: dict[str, Path] = field(default_factory=dict)


def _installed_files(root):
    # Enumerate once. Directory entries catch redirected directories and extra
    # JS loaders that would otherwise escape per-file digest verification.
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_symlink() or entry.is_junction():
                    unavailable('Native sandbox asset redirects outside its installation')
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    yield Path(entry.path).relative_to(root).as_posix()
                else:
                    unavailable('Unexpected native sandbox asset type')


def verify_code_inventory(root: Path | None = None) -> tuple[Path, str]:
    """Check shipped code bytes without claiming host tools or OS acceptance."""
    root = ROOT if root is None else root
    source = root == _SOURCE and _DEVELOPMENT
    try:
        if not root.is_dir() or not (root / MANIFEST).is_file():
            if source:
                unavailable('Build the native sandbox with npm ci --ignore-scripts and scripts/build_bridge.py')
            unavailable(f'Native sandbox missing. Install forge-code-native=={VERSION} for this platform '
                        'or use the complete npm package. Restricted commands cannot start.')
        if root.is_symlink() or root.is_junction():
            unavailable('Native sandbox root must not be redirected')
        raw = (root / MANIFEST).read_bytes()
        inventory = json.loads(raw) if source else packaged_inventory(raw)
        if sha256((root / 'package-lock.json').read_bytes()).hexdigest() != inventory.get('package_lock_sha256'):
            unavailable('Sandbox dependency lock differs; rebuild the sandbox')
        if source:
            for entry in inventory['files']:
                verify_asset(root, entry)
        else:
            expected = {entry['path'] for entry in inventory['files']} | {MANIFEST, 'package-lock.json'}
            if set(_installed_files(root)) != expected:
                unavailable('Native sandbox files differ from the verified inventory')
            for entry in inventory['files']:
                if sha256((root / entry['path']).read_bytes()).hexdigest() != entry['sha256']:
                    unavailable('Native sandbox asset integrity mismatch: ' + entry['path'])
        validate_inventory(inventory, lambda name: (root / name).read_bytes())
        return root / 'sandbox_bridge/dist/native-session.js', sha256(raw).hexdigest()
    except PermissionError:
        unavailable('Permission denied reading the native sandbox component')
    except ValueError as error:
        unavailable(str(error))
    except (OSError, KeyError, TypeError, AttributeError):
        unavailable('Native sandbox installation incomplete or unreadable')


def verify_runtime(root: Path | None = None) -> TrustedRuntime:
    """Require verified code and actual installed host tools before admission."""
    import shutil
    import subprocess
    root = ROOT if root is None else root
    entry, manifest_hash = verify_code_inventory(root)
    try:
        node_path = shutil.which('node')
        if not node_path:
            unavailable('Node 22.13 or newer is required for the native sandbox')
        node = Path(node_path).resolve(strict=True)
        version = subprocess.run([str(node), '--version'], capture_output=True, text=True, timeout=5,
            **({'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}))
        if version.returncode or tuple(map(int, version.stdout.strip().lstrip('v').split('.'))) < (22, 13, 0):
            unavailable('Node 22.13 or newer is required for the native sandbox')
        tools = {}
        for name, executable in (('git', 'git'), ('rg', 'rg'), ('powershell', 'pwsh'), ('bubblewrap', 'bwrap')):
            found = shutil.which(executable)
            if found:
                tools[name] = Path(found).resolve(strict=True)
        return TrustedRuntime(root, node, entry, manifest_hash, tools=tools)
    except ContractError:
        raise
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        unavailable('Native sandbox runtime unavailable; run npm ci and scripts/build_bridge.py')


def bridge_environment(control: Path, *, source=None) -> dict:
    """Rebuild, rather than filter, the management environment. No proxy/key inheritance."""
    environment = {'HOME': str(control), 'TMPDIR': str(control), 'TMP': str(control), 'TEMP': str(control),
                   'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8'}
    if sys.platform == 'win32':
        import ctypes
        buffer = ctypes.create_unicode_buffer(32768)
        if not ctypes.windll.kernel32.GetWindowsDirectoryW(buffer, len(buffer)):
            unavailable('Cannot identify Windows system directory')
        windows = Path(buffer.value)
        program_files = Path(windows.anchor) / 'Program Files'
        from forge.sandbox.windows_worker import windows_local_app_data
        environment.update(SystemRoot=str(windows), WINDIR=str(windows), ProgramFiles=str(program_files),
                           LOCALAPPDATA=str(windows_local_app_data()), USERPROFILE=str(control),
                           PATH=str(windows / 'System32'), PATHEXT='.COM;.EXE;.BAT;.CMD')
    else:
        environment['PATH'] = '/usr/bin:/bin'
    return environment
