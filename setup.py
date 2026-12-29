"""Keep ordinary PEP 517 builds independent of stale build/lib payloads."""
from tempfile import TemporaryDirectory

from setuptools import setup


# setuptools copies the entire build tree into the wheel, including files from
# deleted packages. Never clean or reuse a developer's existing build directory.
with TemporaryDirectory(prefix='forge-build-') as build:
    setup(options={'build': {'build_base': build}})
