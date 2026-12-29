"""Offline contract examples independent of the host application."""

import json

import pytest

from forge.protocol import ContractError, canonical_hash, strict_loads, validate_event


def example():
    suffix = "11111111-1111-4111-8111-111111111111"
    return {
        "schema_version": "forge.events.v1", "event_id": "evt-" + suffix,
        "event_type": "context.prepared", "origin": "trusted_engine",
        "producer_id": "producer-" + suffix, "producer_seq": "1",
        "occurred_at_utc": "2026-01-01T00:00:00Z", "monotonic_ns": "1", "store_seq": "0",
        "attributes": {
            "context_version": 1, "reason": "explore_isolated_context",
            "before_tokens": None, "after_tokens": None, "retained_message_ids": [],
            "estimator_version": "not-estimated-v1", "capture_mode": "metadata",
            "context_metadata": {
                "message_ids": [], "message_count": 0, "constraint_message_ids": [],
                "tool_pairs": [], "pairing_complete": True, "truncated": False,
                "estimated_tokens": 0, "estimator_version": "forge.context.characters-div4.v1",
                "messages_sha256": canonical_hash([]),
            },
        },
        "artifact_refs": [], "redaction_version": "metadata-v1",
        "workspace_id": None, "session_id": None, "turn_id": None,
        "run_id": None, "trial_id": None, "attempt_id": None,
        "trace_id": "1" * 32, "span_id": "2" * 16,
        "parent_span_id": None, "execution_id": None,
    }


def test_event_and_payload_validation():
    value = example()
    assert validate_event(value) is value
    for changes in ({"event_type": "removed.unknown"}, {"attributes": {"private": "secret"}},
                    {"schema_version": "forge.harness.event.v1"}, {"trace_id": "0" * 32}):
        with pytest.raises(ContractError) as caught:
            validate_event({**value, **changes})
        assert (caught.value.kind, caught.value.code) == ("INVALID_PARAMS", -32602)
        assert "secret" not in str(caught.value)


@pytest.mark.parametrize(("raw", "code"), [
    ('{"x":0,"x":1}', -32700), ("NaN", -32700), ("Infinity", -32700),
    ("1e999", -32602), ("[" * 33 + "]" * 33, -32602), ("9007199254740992", -32602),
])
def test_strict_errors(raw, code):
    with pytest.raises(ContractError) as caught:
        strict_loads(raw)
    assert caught.value.kind == "INVALID_PARAMS" and caught.value.code == code


def test_size_depth_and_digest():
    value = "[" * 32 + '"[[]]"' + "]" * 32
    assert strict_loads(value) == json.loads(value)
    with pytest.raises(ContractError):
        strict_loads('"abc"', max_bytes=4)
    assert canonical_hash({"x": 1.0, "y": 0}) == canonical_hash({"y": 0, "x": 1})


def test_entire_shared_catalogue_matches_application_projection():
    from forge import protocol as app
    from forge_core import protocol as core

    shared = core.event_bundle()
    assert app._BUNDLE['events'] == shared['events']
    assert {key: app._SCHEMAS[key] for key in shared['schemas']} == shared['schemas']
    assert not hasattr(core, 'validate_request')
    assert app.METHODS and not app.BRIDGE_METHODS
    assert app.validate_event is core.validate_event
    assert app.ContractError is core.ContractError


def test_bad_schema_reference_cannot_override_core_projection(tmp_path, monkeypatch):
    import shutil
    from scripts import check_contracts

    directory = tmp_path / 'contracts'
    shutil.copytree(check_contracts.BASE, directory)
    monkeypatch.setattr(check_contracts, 'BASE', directory)
    path = directory / 'schemas/event-envelope.schema.json'
    original = json.loads(path.read_bytes())
    path.write_text(json.dumps({**original, '$ref': 'urn:invalid'}), encoding='utf-8')
    outputs = check_contracts.generated_files()
    assert json.loads(outputs[path]) == original
    assert '$ref' in json.loads(path.read_bytes())
