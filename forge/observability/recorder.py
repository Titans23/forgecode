"""ForgeCode authorizes controlled debug capture and provides workspace observations."""
from forge_core.observability.recorder import JournalRecorder as _JournalRecorder


class JournalRecorder(_JournalRecorder):
    def __init__(self, journal, *, scope=None, scope_sink=None):
        super().__init__(journal, scope=scope, scope_sink=scope_sink,
                         evidence_probe=getattr(journal, 'observation_evidence_probe', None))
        self.options = getattr(journal, 'observation_options', self.options)
        self.secrets = getattr(journal, 'observation_secrets', ())

    def capture_debug(self,name,value):
        if self.options.capture_mode!='controlled_debug':
            return {'state':'disabled'}
        import json
        import os
        from forge.observability.export_queue import redact
        from forge_core.storage_paths import private_storage_path
        try:
            directory=private_storage_path(self.journal.path.parent/'controlled-debug'/self.root.trace_id)
            directory.mkdir(parents=True,exist_ok=True,mode=0o700)
            raw=json.dumps(redact(value,self.secrets),ensure_ascii=False,allow_nan=False).encode('utf-8')
            used=sum(path.stat().st_size for path in directory.glob('*.json'))
            if len(raw)>262144 or used+len(raw)>4194304:
                return {'state':'omitted','reason':'debug_retention_quota'}
            with (directory/(name+'.json')).open('xb') as target:
                target.write(raw)
                target.flush()
                os.fsync(target.fileno())
            from hashlib import sha256
            return {'state':'captured','sha256':sha256(raw).hexdigest(),'size_bytes':len(raw),'local_name':name}
        except (OSError,TypeError,ValueError) as error:
            return {'state':'omitted','reason':type(error).__name__}
