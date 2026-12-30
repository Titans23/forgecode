"""Metadata projection of the existing Journal; replay never executes tools."""
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from forge_core.protocol import ContractError
from forge_core.identifiers import encoded, new_id, utc_now
from forge.sessions.store import SessionError, SessionStore
from forge_core.storage_paths import private_storage_path


class JournalProjector:
    def __init__(self, store):
        self.store = store

    def project(self, path: Path, session_id: str | None, *, trusted=False, attempt_id=None):
        self.current_event = None
        try:
            return self._project(path, session_id, trusted=trusted, attempt_id=attempt_id)
        except ContractError as error:
            if error.kind == 'EVENT_CONFLICT' and self.current_event:
                self.store.quarantine_event(*self.current_event)
            raise

    def project_attempt(self, path: Path, attempt_id: str):
        return self.project(path, None, trusted=True, attempt_id=attempt_id)

    def project_appends(self, journal, session_id, captured):
        """Project only records fsynced by the current owner; full recovery still validates disk."""
        if not captured:
            return 0
        records = list(captured)
        self.current_event = None
        try:
            applied = self._project(journal.path, session_id, trusted=True, records=records)
        except ContractError as error:
            if error.kind == 'EVENT_CONFLICT' and self.current_event:
                self.store.quarantine_event(*self.current_event)
            raise
        del captured[:len(records)]
        return applied

    def _project(self, path: Path, session_id: str | None, *, trusted, attempt_id=None, records=None):
        path = Path(path).resolve(strict=True)
        if trusted and not private_storage_path(path).is_relative_to(private_storage_path((self.store.data_dir/'harness').resolve())):
            raise ContractError('Trusted Journal must be in the private Harness directory',kind='POLICY_DENIED',code=-32010)
        session = self.store.connection.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
        attempt = self.store.connection.execute('SELECT a.id,a.trial_id,t.run_id,d.trace_id FROM attempts a JOIN trials t ON t.id=a.trial_id JOIN attempt_details d ON d.attempt_id=a.id WHERE a.id=?', (attempt_id,)).fetchone() if attempt_id else None
        if (attempt_id and (not trusted or session_id is not None or attempt is None)) or (not attempt_id and session is None):
            raise ContractError('Projection session not found', kind='NOT_FOUND', code=-32010)
        reader = SessionStore(path.parent, data_root=self.store.data_dir)
        records = reader.read_records(path) if records is None else records
        if not records:
            return 0
        source = 'journal:' + records[0]['session_id']
        applied = 0
        with self.store.transaction():
            self.store.connection.execute('INSERT OR IGNORE INTO producers VALUES(?,?)', (source, new_id('producer')))
            producer = self.store.connection.execute('SELECT producer_id FROM producers WHERE source_id=?', (source,)).fetchone()[0]
            offset = self.store.connection.execute('SELECT last_applied_seq FROM projection_offsets WHERE source_id=?', (source,)).fetchone()
            last = offset[0] if offset else 0
            for record in records:
                sequence = record['sequence']
                # Validate referenced payload integrity even when replaying old metadata.
                payload = reader.read_payload(record, path)
                digest = sha256(encoded({'record': record, 'payload': payload}).encode('utf-8')).hexdigest()
                attributes = {'native_type': record['type'], 'native_uuid': record['uuid'],
                    'legacy_session_id': record['session_id'], 'record_hash': digest}
                body = self.store.event_body('journal.projected', producer, sequence, attributes,
                    workspace_id=session['workspace_id'] if session else None, session_id=session_id,
                    run_id=attempt['run_id'] if attempt else None, trial_id=attempt['trial_id'] if attempt else None, attempt_id=attempt_id)
                body['origin']='trusted_engine' if trusted else 'imported'
                if trusted and record['type']=='observation':
                    observed=payload.get('event')
                    if not isinstance(observed,dict) or observed.get('origin') not in ('trusted_engine','trusted_bridge','grader_adapter'):
                        raise ContractError('Private observation has invalid provenance',kind='POLICY_DENIED',code=-32010)
                    if attempt:
                        if any(observed.get(k) != attempt[k] for k in ('run_id','trial_id','trace_id')) or observed.get('attempt_id')!=attempt_id or any(observed.get(k) is not None for k in ('session_id','turn_id','workspace_id')):
                            raise ContractError('Observation attempt ownership mismatch',kind='POLICY_DENIED',code=-32010)
                    else:
                        if observed.get('session_id')!=session_id or observed.get('workspace_id')!=session['workspace_id']:
                            raise ContractError('Observation session ownership mismatch',kind='POLICY_DENIED',code=-32010)
                        turn=self.store.connection.execute('SELECT session_id FROM turns WHERE id=?',(observed.get('turn_id'),)).fetchone()
                        if not turn or turn[0]!=session_id:
                            raise ContractError('Observation turn ownership mismatch',kind='POLICY_DENIED',code=-32010)
                    body={**observed,'producer_id':producer,'producer_seq':str(sequence)}
                body['event_id'] = 'evt-' + record['uuid']
                body['occurred_at_utc'] = datetime.fromisoformat(record['timestamp']).astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
                self.current_event = (body, source, sequence)
                if sequence <= last:
                    self.store._insert_event(body, source, sequence)
                    continue
                if sequence != last + 1:
                    raise ContractError('Journal projection sequence has a gap', kind='EVENT_CONFLICT', code=-32010)
                self.store._insert_event(body, source, sequence)
                self.store.connection.execute('INSERT INTO event_provenance VALUES(?,?,?,?,?)',
                    (body['event_id'],source,sequence,digest,'internal' if trusted else 'imported'))
                last = sequence
                applied += 1
            self.store.connection.execute('INSERT INTO projection_offsets VALUES(?,?) ON CONFLICT(source_id) DO UPDATE SET last_applied_seq=excluded.last_applied_seq', (source, last))
        return applied


def journal_facts(path, *, native_id, project_root, engine_turn_id=None, store=None):
    """Validate a private existing Journal without repairing bytes or executing it."""
    import json
    from forge.sessions.store import SESSION_ID_PATTERN
    result = {'state': 'unavailable', 'records': 0, 'projected_records': 0, 'intent_count': 0,
        'unmatched_intents': [], 'history_gap': False, 'basis_scope': 'journal'}
    try:
        path = Path(path).absolute()
        if not SESSION_ID_PATTERN.fullmatch(native_id) or path.resolve(strict=True) != path or path.stat().st_size > 104857600:
            raise ValueError('Journal ownership/path/size is unverified')
        raw = path.read_bytes()
        lines = [line for line in raw.splitlines() if line.strip()]
        partial = False
        for index, line in enumerate(lines):
            try:
                json.loads(line)
            except (ValueError, UnicodeError):
                if index == len(lines)-1 and not raw.endswith(b'\n'):
                    partial = True
                else:
                    raise
        reader = SessionStore(Path(project_root), data_root=path.parent)
        records = reader.read_records(path)
        if not records or records[0].get('type') != 'session_started' or any(r.get('session_id') != native_id for r in records):
            raise ValueError('Journal identity changed')
        if len(records) != len(lines)-int(partial):
            raise ValueError('Concurrent Journal branches require explicit inspection')
        payloads = []
        for record in records:
            if record.get('payload_ref'):
                ref = Path(record['payload_ref']['path'])
                target = path.parent / ref
                if ref.is_absolute() or '..' in ref.parts or target.resolve(strict=True) != target.absolute() or not target.resolve().is_relative_to(path.parent):
                    raise ValueError('Journal payload ownership is unverified')
            payload = reader.read_payload(record, path)
            if store is not None:
                previous = store.connection.execute('SELECT record_hash FROM event_provenance WHERE source_id=? AND source_seq=?',
                    ('journal:'+native_id,record['sequence'])).fetchone()
                if previous and previous[0] != sha256(encoded({'record':record,'payload':payload}).encode('utf-8')).hexdigest():
                    raise ValueError('Previously projected Journal record changed')
            payloads.append(payload)
        header = payloads[0]
        if Path(header.get('cwd','')).resolve() != Path(project_root).resolve():
            raise ValueError('Journal project binding changed')
        observed = [p['event'] for r,p in zip(records,payloads) if r.get('type') == 'observation' and
            isinstance(p.get('event'),dict) and p['event'].get('turn_id') == engine_turn_id]
        intents, finished = set(), set()
        if observed:
            result['basis_scope'] = 'turn'
            for event in observed:
                identity = event.get('execution_id')
                if not identity:
                    continue
                if event['event_type'] == 'tool.intent':
                    intents.add(identity)
                elif event['event_type'] == 'tool.finished' and event['attributes'].get('result') != 'indeterminate':
                    finished.add(identity)
        else:
            # Legacy rows have no Engine turn binding: retain journal scope explicitly.
            for record, payload in zip(records,payloads):
                identity = (record.get('turn_id',''), payload.get('tool_call_id'))
                if not identity[1]:
                    continue
                if record.get('type') == 'tool_started':
                    intents.add(identity)
                elif record.get('type') == 'tool_completed' and payload.get('status') != 'indeterminate':
                    finished.add(identity)
        unmatched = [str(x[1] if isinstance(x,tuple) else x)[:200] for x in sorted(intents-finished)]
        result.update(state='partial_tail' if partial else 'complete', records=len(records), intent_count=len(intents),
            unmatched_intents=unmatched[:100], history_gap=len(unmatched)>100)
        return result
    except FileNotFoundError:
        return result
    except (OSError, ValueError, TypeError, KeyError, SessionError):
        return {**result, 'state': 'invalid'}
