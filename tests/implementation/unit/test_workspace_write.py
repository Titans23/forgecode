"""File policy admission cannot downgrade stronger process requirements."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from forge.application.models import ContractError
from forge.engine.persistence import new_id
from forge.permissions.workspace import require_workspace_policy

ROOT=Path(__file__).resolve().parents[3]


def fixture(tmp_path):
    project=tmp_path/'project';project.mkdir()
    stat=project.stat()
    workspace={'id':new_id('ws'),'canonical_path':str(project),'file_identity':f'{stat.st_dev}:{stat.st_ino}'}
    policy=json.loads((ROOT/'contracts/v1/examples/sandbox-policy.valid.json').read_bytes())
    policy['workspace_id']=workspace['id']
    policy['filesystem'].update(read_mode='host_default',read_roots=[str(project)],write_roots=[str(project)],protected_paths=[])
    policy['network'].update(mode='inherit',allowed_domains=[],dns_isolation_required=False)
    return policy


@pytest.mark.parametrize('change',[lambda p:p['filesystem'].update(read_mode='strict_allowlist_required'),
    lambda p:p['network'].update(mode='deny_direct'),lambda p:p['network'].update(allowed_domains=['example.com']),
    lambda p:p['network'].update(dns_isolation_required=True),
    lambda p:p['limits'].update(pids={'value':4,'enforcement':'hard_required'})])
def test_light_mode_refuses_stronger_policy_instead_of_downgrading(tmp_path,change):
    policy=fixture(tmp_path);change(policy)
    with pytest.raises(ContractError):require_workspace_policy(policy)


def test_official_executor_refuses_both_non_strict_modes_before_model_access():
    from benchmark.adapters.harbor import HarborExecutor
    for mode in ('workspace-write','local-trusted'):
        executor=object.__new__(HarborExecutor);executor.service=SimpleNamespace(mode=mode)
        issues=executor.validate({}, {})
        assert issues[0]['kind']=='protocol_incompatible'
