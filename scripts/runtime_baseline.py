"""Read-only preflight for the offline SDK and runtime tests."""
import argparse
from importlib import metadata
import json
from pathlib import Path
import sys
import tomllib


ROOT = Path(__file__).resolve().parents[1]
PACKAGES = (
    'pydantic', 'python-dotenv', 'jsonschema', 'pyyaml',
    'typer', 'click', 'rich', 'prompt-toolkit', 'pytest',
)


def check():
    issues = []
    if sys.version_info < (3, 12):
        issues.append('unsupported_python')
    if not __debug__:
        issues.append('assertions_disabled')
    for name in ('pyproject.toml', 'forge/api.py', 'scripts/check_architecture.py'):
        if not (ROOT / name).is_file():
            issues.append(f'missing:{name}')

    try:
        with (ROOT / 'uv.lock').open('rb') as file:
            packages = tomllib.load(file)['package']
        pins = {item['name']: item['version'] for item in packages}
    except (OSError, ValueError, KeyError, TypeError):
        issues.append('unreadable_lock')
        return issues

    for name in PACKAGES:
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            issues.append(f'missing:{name}')
        else:
            if installed != pins.get(name):
                issues.append(f'lock_mismatch:{name}')
    return issues


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', required=True)
    parser.parse_args(argv)
    issues = check()
    print(json.dumps({
        'status': 'blocked' if issues else 'ready',
        'python': sys.version.split()[0],
        'platform': sys.platform,
        'issues': issues,
    }))
    return int(bool(issues))


if __name__ == '__main__':
    raise SystemExit(main())
