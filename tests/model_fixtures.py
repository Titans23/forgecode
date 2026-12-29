"""Explicit successful tool terminals for scripted, offline model responses."""
from forge.runtime.state import ModelResponseCompleted, ModelToolCallCompleted


def scripted_events(events):
    calls = False
    for event in events:
        if isinstance(event, BaseException):
            raise event
        if isinstance(event, ModelToolCallCompleted):
            calls = True
        if isinstance(event, ModelResponseCompleted):
            calls = False
        yield event
    if calls:
        yield ModelResponseCompleted('tool_use')
