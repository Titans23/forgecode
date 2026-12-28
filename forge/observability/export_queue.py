"""Durable, opt-in application queue for metadata export."""
import asyncio
from hashlib import sha256
import json
from time import time

from forge_core.observability.options import (
    ObservationOptions as ObservationOptions,
    SENSITIVE as SENSITIVE,
    BEARER as BEARER,
    ASSIGNMENT as ASSIGNMENT,
    redact as redact,
    PriceBook as PriceBook,
)


def _failure(store,reason,count=1):
    store.connection.execute('INSERT INTO export_failures(reason,count,last_at) VALUES(?,?,?) ON CONFLICT(reason) '
        'DO UPDATE SET count=count+excluded.count,last_at=excluded.last_at',(reason,count,time()))


def enqueue(store,body):
    options=getattr(store,'observation_options',None)
    if options is None or options.endpoint is None or body['origin'] not in ('trusted_engine','trusted_bridge','grader_adapter'):
        return
    from forge.observability.otel_mapping import export_span
    payload=export_span(store,body)
    if payload is None:
        return
    raw=json.dumps(redact(payload,getattr(store,'observation_secrets',())),ensure_ascii=False,separators=(',',':')).encode()
    if len(raw)>min(options.queue_bytes,262144):
        _failure(store,'span_payload_quota')
        return
    destination=sha256(options.endpoint.encode()).hexdigest()
    rows=store.connection.execute('SELECT event_id,size_bytes FROM export_queue ORDER BY rowid').fetchall()
    total=sum(row['size_bytes'] for row in rows)
    while rows and (len(rows)>=options.queue_items or total+len(raw)>options.queue_bytes):
        row=rows.pop(0)
        total-=row['size_bytes']
        store.connection.execute('DELETE FROM export_queue WHERE event_id=?',(row['event_id'],))
        _failure(store,'queue_capacity')
    store.connection.execute('INSERT INTO export_queue VALUES(?,?,?,?,?,?,?)',
        (body['event_id'],destination,raw.decode(),len(raw),0,0,None))


class ExportQueue:
    def __init__(self,store,options):
        self.store=store
        self.options=options
        self.task=None
        self.destination=sha256(options.endpoint.encode()).hexdigest() if options.endpoint else None

    def start(self):
        if self.options.endpoint and (self.task is None or self.task.done()):
            try:
                import httpx
            except ImportError as error:
                raise ValueError('Metadata export requires forge-code[observability]') from error
            self.task=asyncio.create_task(self.run())

    async def run(self):
        import httpx
        # No environment proxy, redirects, response command interpretation or task-state writes.
        async with httpx.AsyncClient(timeout=self.options.request_timeout,follow_redirects=False,trust_env=False) as client:
            while True:
                row=self.store.connection.execute('SELECT * FROM export_queue WHERE destination=? AND retry_at<=? ORDER BY rowid LIMIT 1',
                    (self.destination,time())).fetchone()
                if row is None:
                    await asyncio.sleep(.1)
                    continue
                reason=None
                retry=False
                try:
                    async with client.stream('POST',self.options.endpoint,content=row['body_json'].encode(),headers={'Content-Type':'application/json'}) as response:
                        data=bytearray()
                        async for chunk in response.aiter_bytes():
                            data.extend(chunk)
                            if len(data)>16384:
                                raise ValueError('response_quota')
                        if response.status_code==200:
                            result=json.loads(data or b'{}')
                            partial=result.get('partialSuccess',{})
                            if int(partial.get('rejectedSpans',0)):
                                reason='collector_partial_rejection'
                        else:
                            reason='http_'+str(response.status_code)
                            retry=response.status_code in (429,502,503,504)
                except httpx.HTTPError:
                    reason='transport_error'
                    retry=True
                except (ValueError,TypeError,AttributeError):
                    reason='invalid_collector_response'
                with self.store.transaction():
                    # Queue eviction during await is harmless. Never resurrect an evicted event.
                    if reason:
                        _failure(self.store,reason)
                    if reason and retry and row['attempts']+1<self.options.max_attempts:
                        self.store.connection.execute('UPDATE export_queue SET attempts=attempts+1,retry_at=?,last_error=? WHERE event_id=?',
                            (time()+min(30,.25*2**row['attempts']),reason,row['event_id']))
                    else:
                        self.store.connection.execute('DELETE FROM export_queue WHERE event_id=?',(row['event_id'],))

    async def aclose(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
            self.task=None

    def status(self):
        row=self.store.connection.execute('SELECT COUNT(*),COALESCE(SUM(size_bytes),0) FROM export_queue').fetchone()
        return {'enabled':bool(self.options.endpoint),'pending_items':row[0],'pending_bytes':row[1],
            'failures':[dict(row) for row in self.store.connection.execute('SELECT * FROM export_failures ORDER BY reason')]}
