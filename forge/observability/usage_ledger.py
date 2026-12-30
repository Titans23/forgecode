"""Application persistence for the shared usage and pricing contracts."""
import json

from forge_core.observability.usage import (
    SAFE_INTEGER as SAFE_INTEGER,
    RATE as RATE,
    validate_count as validate_count,
    usage_dict as usage_dict,
    normalize_usage as normalize_usage,
    token_usage as token_usage,
    decimal_text as decimal_text,
    PriceBook as PriceBook,
    calculate_cost as calculate_cost,
)


_count = validate_count


def start_request(store,body):
    from forge.protocol import ContractError
    a=body['attributes']
    scope = [body[key] for key in ('run_id', 'trial_id', 'attempt_id')]
    if any(scope) and not all(scope):
        raise ContractError('Model request evaluation scope is incomplete',kind='EVENT_CONFLICT',code=-32010)
    attempt=store.connection.execute('SELECT a.id,r.spec_json,d.owner_epoch,d.trace_id,w.state FROM attempts a JOIN trials t ON t.id=a.trial_id JOIN runs r ON r.id=t.run_id JOIN attempt_details d ON d.attempt_id=a.id JOIN work_items w ON w.id=d.work_item_id WHERE a.id=? AND t.run_id=? AND t.id=?',
        (body['attempt_id'],body['run_id'],body['trial_id'])).fetchone() if body['attempt_id'] else None
    if body['attempt_id'] and (attempt is None or attempt['owner_epoch']!=store.epoch or attempt['state'] not in ('running','cancel_requested') or attempt['trace_id']!=body['trace_id']):
        raise ContractError('Model request evaluation identities conflict',kind='EVENT_CONFLICT',code=-32010)
    frozen=store.connection.execute('SELECT pricing_snapshot FROM turn_observation_config WHERE turn_id=?',(body['turn_id'],)).fetchone()
    snapshot=json.loads(attempt['spec_json'])['observability']['pricing_snapshot'] if attempt else json.loads(frozen[0]) if frozen and frozen[0] else None
    store.connection.execute('INSERT INTO request_details VALUES(?,?,?,?,?,?,?,?,?,?)',
        (a['model_request_id'],body['turn_id'],body['workspace_id'],body['session_id'],body['run_id'],
         body['trace_id'],body['span_id'],a.get('provider','unreported'),a['requested_model'],json.dumps(snapshot) if snapshot else None))
    store.connection.execute('INSERT INTO usage_ledger(request_id,quality,cost_quality) VALUES(?,?,?)',
        (a['model_request_id'],'unknown','unknown'))
    if attempt:
        store.connection.execute('INSERT INTO attempt_requests VALUES(?,?)',(a['model_request_id'],attempt['id']))


def update_request(store,body):
    from forge.protocol import ContractError
    a=body['attributes']
    request_id=a['model_request_id']
    row=store.connection.execute('SELECT * FROM usage_ledger WHERE request_id=?',(request_id,)).fetchone()
    details=store.connection.execute('SELECT * FROM request_details WHERE request_id=?',(request_id,)).fetchone()
    if row is None or details is None:
        raise ContractError('Usage has no actual request boundary',kind='EVENT_CONFLICT',code=-32010)
    identity=store.connection.execute('SELECT invocation_id,attempt_no,role FROM model_requests WHERE id=?',(request_id,)).fetchone()
    if tuple(identity)!=(a['invocation_id'],a['attempt_no'],a['role']):
        raise ContractError('Usage attribution differs from the actual request',kind='EVENT_CONFLICT',code=-32010)
    if any(details[key] != body[key] for key in ('turn_id', 'workspace_id', 'session_id', 'run_id', 'trace_id', 'span_id')) or (
            details['provider'], details['requested_model']) != (a.get('provider', 'unreported'), a['requested_model']):
        raise ContractError('Usage scope differs from the actual request',kind='EVENT_CONFLICT',code=-32010)
    attempt = store.connection.execute('SELECT ar.attempt_id,a.trial_id FROM attempt_requests ar JOIN attempts a ON a.id=ar.attempt_id WHERE ar.request_id=?',
        (request_id,)).fetchone()
    if (body['attempt_id'], body['trial_id']) != (tuple(attempt) if attempt else (None, None)):
        raise ContractError('Usage evaluation scope differs from the actual request',kind='EVENT_CONFLICT',code=-32010)
    raw=a.get('raw_usage')
    observed=a.get('usage')
    # Older trusted events report totals only. Keep the totals without guessing cache prices.
    try:
        normalized=normalize_usage(details['provider'],raw) if raw is not None else (
            {**observed,'components':{}} if observed is not None else None)
    except (ValueError,KeyError,TypeError,AttributeError) as error:
        raise ContractError('Provider usage is inconsistent',kind='EVENT_CONFLICT',code=-32010) from error
    if a['usage_quality']=='actual' and (normalized is None or any(normalized.get(k) is None for k in ('input_tokens','output_tokens'))):
        raise ContractError('Actual usage requires observed token counts',kind='EVENT_CONFLICT',code=-32010)
    if normalized is not None and observed is not None and any(normalized[k]!=observed[k] for k in ('input_tokens','output_tokens')):
        raise ContractError('Raw and normalized token totals conflict',kind='EVENT_CONFLICT',code=-32010)
    normalized_json=json.dumps(normalized,sort_keys=True) if normalized is not None else None
    raw_json=json.dumps(raw,sort_keys=True) if raw is not None else None
    if row['quality']!='unknown':
        if (row['normalized_usage'],row['raw_usage'],row['quality'])!=(normalized_json,raw_json,a['usage_quality']):
            raise ContractError('Confirmed usage cannot be overwritten',kind='EVENT_CONFLICT',code=-32010)
        return
    price=None
    snapshot=json.loads(details['pricing_snapshot']) if details['pricing_snapshot'] else None
    if snapshot:
        source=store.connection.execute('SELECT normalized_json FROM configuration_snapshots WHERE id=? AND hash=?',
            (snapshot['snapshot_id'],snapshot['sha256'])).fetchone()
        value=json.loads(source[0])
        if 'rates' not in value:
            from forge.protocol import validate
            validate('pricing',value)
            value={'revision':value['revision'],'currency':value['currency'],'source':'frozen-pricing:'+value['effective_at_utc'],
                'rates':[{'provider':value['provider'],'model':value['model'],'per_million':{key:value[field] for key,field in (
                    ('input_tokens','input_per_million'),('output_tokens','output_per_million'),
                    ('cache_read_tokens','cache_read_per_million'),('cache_write_tokens','cache_write_per_million')) if value[field] is not None}}]}
        price=PriceBook(value)
    rates=price.lookup(details['provider'],a.get('returned_model') or details['requested_model']) if price else None
    amount=calculate_cost(normalized,rates) if a['usage_quality']!='unknown' and normalized and normalized.get('components') else None
    quality=a['usage_quality'] if amount is not None else 'unknown'
    store.connection.execute('UPDATE usage_ledger SET raw_usage=?,normalized_usage=?,price_revision=?,cost=?,quality=?,currency=?,cost_quality=? WHERE request_id=?',
        (raw_json,normalized_json,price.as_dict()['revision'] if price else None,amount,a['usage_quality'],'USD' if price else None,quality,request_id))
    if a.get('provider_request_id'):
        store.connection.execute('UPDATE model_requests SET provider_request_id=? WHERE id=?',(a['provider_request_id'],request_id))


def confirm_usage(store,request_id,raw_usage,*,returned_model=None,provider_request_id=None):
    """Trusted late-provider callback. A confirmation replaces the unknown row."""
    from forge.protocol import ContractError
    source=store.connection.execute("SELECT body_json FROM events WHERE json_extract(body_json,'$.event_type')='model.request.started' "
        "AND json_extract(body_json,'$.attributes.model_request_id')=? AND json_extract(body_json,'$.origin')='trusted_engine'",(request_id,)).fetchone()
    if source is None:
        raise ContractError('No owned model request',kind='NOT_FOUND',code=-32010)
    original=json.loads(source[0])
    attributes=original['attributes']
    try:
        usage=normalize_usage(attributes.get('provider','unreported'),raw_usage)
    except (ValueError,KeyError,TypeError,AttributeError) as error:
        raise ContractError('Provider usage is inconsistent',kind='EVENT_CONFLICT',code=-32010) from error
    attributes={**attributes,'raw_usage':raw_usage,'usage':{k:usage[k] for k in ('input_tokens','output_tokens')},
        'usage_quality':'actual','returned_model':returned_model,'provider_request_id':provider_request_id,'usage_is_final':True}
    producer=store.connection.execute("SELECT value FROM store_meta WHERE key='producer_id'").fetchone()[0]
    sequence=store.connection.execute('SELECT COALESCE(MAX(source_seq),0)+1 FROM events WHERE source_id=?',(producer,)).fetchone()[0]
    body=store.event_body('model.usage.confirmed',producer,sequence,attributes,
        **{key:original[key] for key in ('workspace_id','session_id','turn_id','run_id','trial_id','attempt_id','trace_id','span_id','parent_span_id','execution_id')})
    return store.append_event(body,producer,sequence)
