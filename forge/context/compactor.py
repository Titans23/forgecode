"""ForgeCode compaction defaults and scoped file evidence."""
from __future__ import annotations

from fnmatch import fnmatchcase
import json
from typing import Any

from forge_core.context import compactor as _shared
from forge_core.context.compactor import (
    CompactionConfig as CompactionConfig,
    CheapCompactionResult as CheapCompactionResult,
    TaskSummary as TaskSummary,
    FullCompactionResult as FullCompactionResult,
    SummaryPrompt as SummaryPrompt,
    extract_json_object as extract_json_object,
    persist_large_tool_results as persist_large_tool_results,
    prune_tool_content as prune_tool_content,
    is_durable_anchor as is_durable_anchor,
    describe_images as describe_images,
    iter_tool_result_blocks as iter_tool_result_blocks,
    atomic_message_units as atomic_message_units,
    has_block_type as has_block_type,
    take_units_from_start as take_units_from_start,
    take_units_from_end as take_units_from_end,
)

CODING_SUMMARY = SummaryPrompt(
    instructions=(
        'Summarize this ForgeCode task history as one JSON object. '
        'Return JSON only, with fields goal, constraints, findings, '
        'modified_files, failed_attempts, verification, open_questions, '
        'and next_action. Every field except goal and next_action is a list '
        'of strings. Preserve user restrictions and failed approaches.\n\n'
    ),
    system=(
        'You compress coding-agent history. Do not call tools. '
        'Do not invent facts. Return valid JSON only.'
    ),
)


async def summarize_history(client, messages, *, retained_messages, scope_hints=(), task_goal=''):
    return await _shared.summarize_history(
        client, messages, retained_messages=retained_messages, scope_hints=scope_hints,
        task_goal=task_goal, template=CODING_SUMMARY,
    )


def cheap_compact(messages, artifact_dir, config=None, *, scope_hints=()):
    return _shared.cheap_compact(
        messages, artifact_dir, config, scope_hints=scope_hints, evidence_selector=select_file_evidence_units,
    )


def snip_middle_messages(messages, config, *, scope_hints=()):
    return _shared.snip_middle_messages(
        messages, config, scope_hints=scope_hints, evidence_selector=select_file_evidence_units,
    )


def select_file_evidence_units(
    units: list[list[dict[str, Any]]],
    *,
    excluded_ids: set[int],
    maximum: int,
    character_budget: int,
    scope_hints: tuple[str, ...] = (),
) -> list[list[dict[str, Any]]]:
    '''Keep recent distinct read_file ranges outside the message window.'''
    if maximum <= 0 or character_budget <= 0:
        return []
    selected: list[list[dict[str, Any]]] = []
    covered: dict[str, list[tuple[int, int]]] = {}
    characters = 0
    for unit in reversed(units):
        spans = file_read_spans(unit, substantive_only=True)
        if id(unit) in excluded_ids:
            add_file_read_spans(covered, spans)
            continue
        paths = {path for path, _, _ in spans}
        if scope_hints and paths and not all(
            any(scope_path_matches(path, hint) for hint in scope_hints)
            for path in paths
        ):
            continue
        if not spans or all(
            file_span_is_covered(covered, path, start, end)
            for path, start, end in spans
        ):
            continue
        unit_characters = len(
            json.dumps(unit, ensure_ascii=False, default=str)
        )
        if characters + unit_characters > character_budget:
            continue
        selected.append(unit)
        add_file_read_spans(covered, spans)
        characters += unit_characters
        if len(selected) >= maximum:
            break
    selected.reverse()
    return selected


def scope_path_matches(path: str, pattern: str) -> bool:
    candidate = path.replace('\\', '/').strip('/')
    normalized = pattern.replace('\\', '/').strip()
    if normalized.endswith('/**'):
        prefix = normalized[:-3].rstrip('/')
        return candidate == prefix or candidate.startswith(prefix + '/')
    return fnmatchcase(candidate, normalized)




def file_read_spans(
    unit: list[dict[str, Any]],
    *,
    substantive_only: bool = False,
) -> set[tuple[str, int, int]]:
    calls: dict[str, tuple[str, int, int]] = {}
    successful_results: dict[
        str, tuple[dict[str, Any], bool]
    ] = {}
    for message in unit:
        content = message.get('content')
        if not isinstance(content, list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and block.get('type') == 'tool_use'
                and block.get('name') == 'read_file'
            ):
                arguments = block.get('input')
                if not isinstance(arguments, dict):
                    continue
                path = str(arguments.get('path', '')).strip()
                if not path:
                    continue
                try:
                    start = int(arguments.get('start_line', 1))
                    raw_end = arguments.get('end_line')
                    end = (
                        2**31 - 1
                        if raw_end is None
                        else int(raw_end)
                    )
                except (TypeError, ValueError):
                    continue
                calls[str(block.get('id', ''))] = (
                    path.replace('\\', '/'),
                    start,
                    end,
                )
            elif (
                isinstance(block, dict)
                and block.get('type') == 'tool_result'
                and block.get('is_error') is not True
            ):
                call_id = str(block.get('tool_use_id', ''))
                raw_result = block.get('content')
                if not call_id or not isinstance(raw_result, str):
                    continue
                try:
                    payload = json.loads(raw_result)
                except json.JSONDecodeError:
                    payload = {}
                if isinstance(payload, dict) and payload.get('success') is False:
                    continue
                metadata = (
                    payload.get('metadata')
                    if isinstance(payload, dict)
                    else None
                )
                resolved_metadata = (
                    metadata if isinstance(metadata, dict) else {}
                )
                payload_content = (
                    payload.get('content', '')
                    if isinstance(payload, dict)
                    else raw_result
                )
                substantive = not bool(
                    resolved_metadata.get('cache_content_omitted')
                ) and not str(payload_content).startswith(
                    '[Cached source omitted'
                )
                successful_results[call_id] = (
                    resolved_metadata,
                    substantive,
                )
    spans: set[tuple[str, int, int]] = set()
    for call_id, fallback in calls.items():
        if call_id not in successful_results:
            continue
        metadata, substantive = successful_results[call_id]
        if substantive_only and not substantive:
            continue
        try:
            path = str(metadata.get('path', fallback[0])).replace(
                '\\',
                '/',
            )
            start = int(metadata.get('start_line', fallback[1]))
            end = int(metadata.get('end_line', fallback[2]))
        except (TypeError, ValueError):
            path, start, end = fallback
        spans.add((path, start, end))
    return spans


def file_span_is_covered(
    covered: dict[str, list[tuple[int, int]]],
    path: str,
    start: int,
    end: int,
) -> bool:
    return any(
        known_start <= start and known_end >= end
        for known_start, known_end in covered.get(path, ())
    )


def add_file_read_spans(
    covered: dict[str, list[tuple[int, int]]],
    spans: set[tuple[str, int, int]],
) -> None:
    for path, start, end in spans:
        ranges = sorted([*covered.get(path, ()), (start, end)])
        merged: list[tuple[int, int]] = []
        for range_start, range_end in ranges:
            if not merged or range_start > merged[-1][1] + 1:
                merged.append((range_start, range_end))
                continue
            previous_start, previous_end = merged[-1]
            merged[-1] = (
                previous_start,
                max(previous_end, range_end),
            )
        covered[path] = merged
