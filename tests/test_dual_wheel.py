"""The application pin, byte inventory and receipt must describe one runtime."""
from io import BytesIO
import json
from pathlib import Path
import platform
import sys
import tomllib
from zipfile import ZipFile

import pytest

from forge.agents import AgentDefinition, PluginSpec
from forge.core_artifact import read_wheel, runtime_lock
from forge.delivery import export_agent, import_agent
from forge.validation import bindings, receipt_status, validate_acceptance


ROOT = Path(__file__).parents[1]


def test_lock_matches_only_relative_core_and_distribution_pin():
    lock = runtime_lock()
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["tool"]["uv"]["sources"] == {"forge-core": {"path": ".core-dist/" + lock["filename"]}}
    assert [p for p in config["project"]["dependencies"] if p.startswith("forge-core")] == [
        "forge-core==" + lock["version"]]
    assert "forge_core.*" in config["tool"]["setuptools"]["packages"]["find"]["exclude"]


def test_receipt_expires_only_on_changed_core_bytes(tmp_path, monkeypatch):
    import forge_core
    agent = AgentDefinition.core()
    cases = validate_acceptance({"cases": []})
    module = tmp_path / "forge_core/__init__.py"
    module.parent.mkdir()
    module.write_text("version = 'same'")
    monkeypatch.setattr(forge_core, "__file__", str(module))
    prior = bindings(agent, cases)
    receipt = {"bindings": prior, "interface": {"status": "passed"}, "business": {"status": "passed"},
               "environment": {"python": platform.python_version(), "platform": sys.platform}}
    assert receipt_status(receipt, agent, cases)["business"] == "passed"
    module.write_text("version = 'same'  # new bytes")
    assert prior["sdk"] == bindings(agent, cases)["sdk"]
    assert receipt_status(receipt, agent, cases) == {"interface": "stale", "business": "stale"}


def test_core_replacement_and_missing_artifact_are_refused(tmp_path):
    lock = runtime_lock()
    path = tmp_path / lock["filename"]
    with pytest.raises(ValueError):
        read_wheel(path, lock)
    path.write_bytes((ROOT / ".core-dist" / path.name).read_bytes() + b"different")
    with pytest.raises(ValueError, match="digest"):
        read_wheel(path, lock)


def test_import_does_not_enable_a_previously_trusted_plugin(tmp_path):
    source = tmp_path / "orders"
    source.mkdir()
    (source / "forge-plugin.json").write_text('{"id":"orders","api_version":1,"files":["plugin.py"]}')
    (source / "plugin.py").write_text("def activate(ctx, config): pass")
    agent = AgentDefinition(name="orders", base="core", plugins=(PluginSpec(str(source), trusted=True),))
    archive = tmp_path / "agent.zip"
    export_agent(agent, {"cases": []}, archive)
    report = import_agent(archive, tmp_path / "received")
    assert report["plugins_enabled"] is False
    assert json.loads((tmp_path / "received/agent.json").read_bytes())["plugins"][0]["trusted"] is False


@pytest.mark.parametrize("dependency", ["forge-core>=0", "forge-core @ file:///tmp/other.whl", "forge-core==9.9.9"])
def test_delivery_rejects_source_or_wrong_pin_before_install(dependency):
    from forge.delivery import _check_pair, _wheel_source
    core = (ROOT / ".core-dist" / runtime_lock()["filename"]).read_bytes()
    with ZipFile(BytesIO(core)) as wheel:
        core_hash = _wheel_source(wheel, "forge_core")
    sdk = BytesIO()
    with ZipFile(sdk, "w") as archive:
        archive.writestr("forge_code-1.0.0.data/data/share/forge-code/core-artifact.lock", json.dumps(runtime_lock()))
        archive.writestr("forge_code-1.0.0.dist-info/METADATA",
                         f"Name: forge-code\nVersion: 1.0.0\nRequires-Dist: {dependency}\n")
    with ZipFile(sdk) as wheel:
        app_hash = _wheel_source(wheel, "forge")
    with pytest.raises(ValueError, match="pin"):
        _check_pair(sdk.getvalue(), core, app_hash, core_hash)
