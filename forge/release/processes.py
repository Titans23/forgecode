"""Dedicated stdlib workers isolate foreign loaders without changing the Engine."""
import json
import os
from pathlib import Path
import subprocess
import sys

def foreign_environment(source=None, *, platform=None):
    environment=dict(os.environ if source is None else source)
    task_path=environment.pop('FORGE_TASK_PATH', None)
    if task_path is not None:
        environment['PATH']=os.pathsep.join(dict.fromkeys([
            *task_path.split(os.pathsep), *environment.get('PATH', '').split(os.pathsep)]))
    platform=platform or sys.platform
    no_bytecode=environment.get('PYTHONDONTWRITEBYTECODE')=='1'
    original=environment.pop('LD_LIBRARY_PATH_ORIG',None)
    environment={key:value for key,value in environment.items()
        if not key.upper().startswith(('PYTHON','NODE_','ELECTRON_','DYLD_'))
        and key.upper() not in ('LD_PRELOAD','LD_AUDIT')
        and not any(marker in key.upper() for marker in ('API_KEY','TOKEN','SECRET','PASSWORD','CREDENTIAL','PRIVATE_KEY'))}
    if platform.startswith('linux'):
        if original: environment['LD_LIBRARY_PATH']=original
        else: environment.pop('LD_LIBRARY_PATH',None)
    if no_bytecode:environment['PYTHONDONTWRITEBYTECODE']='1'
    return environment

def reset_foreign_loader():
    if sys.platform=='win32' and getattr(sys,'frozen',False):
        import ctypes
        function=ctypes.WinDLL('kernel32',use_last_error=True).SetDllDirectoryW
        function.argtypes=[ctypes.c_wchar_p];function.restype=ctypes.c_int
        if not function(None): raise ctypes.WinError(ctypes.get_last_error())
    os.environ.clear()
    os.environ.update(foreign_environment(_worker_environment))

# Capture the bootloader's original loader values before any worker cleanup.
_worker_environment=dict(os.environ)

def worker_argv(command, *, shell=False, cleanup=False, gated=True, ready_fd=None, receipt_fd=None):
    role='process-worker' if gated or sys.platform.startswith('linux') else 'external-worker'
    base=[sys.executable,role] if getattr(sys,'frozen',False) else [sys.executable,'-I','-B','-m','forge.workers',role]
    args = base + [json.dumps(command), '1' if shell else '0']
    if cleanup:
        args.append('--cleanup-on-exit')
    if ready_fd is not None:
        args.append(f'--ready-fd={ready_fd}')
    if receipt_fd is not None:
        args.append(f'--receipt-fd={receipt_fd}')
    return args

def external_argv(command):
    return worker_argv(command,gated=False) if getattr(sys,'frozen',False) else list(command)

def external_options():
    return {'creationflags':subprocess.CREATE_NO_WINDOW} if sys.platform=='win32' else {}

def _worker_options(options):
    cleanup = False
    fds = {}
    pipes = set()
    for arg in options:
        if arg == '--cleanup-on-exit' and not cleanup:
            cleanup = True
            continue
        flag, _, value = arg.partition('=')
        if (flag not in ('--ready-fd', '--receipt-fd') or flag in fds
                or not sys.platform.startswith('linux') or not value.isascii() or not value.isdecimal()):
            raise ValueError('Invalid worker option')
        import fcntl
        import stat
        fd = int(value)
        info = os.fstat(fd)
        identity = info.st_dev, info.st_ino
        if (fd < 3 or identity in pipes or not stat.S_ISFIFO(info.st_mode)
                or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_WRONLY):
            raise ValueError('Worker notifications need distinct writable pipes')
        pipes.add(identity)
        fds[flag] = fd
    return cleanup, fds.get('--ready-fd'), fds.get('--receipt-fd')


def main(arguments, *, gated=True):
    if len(arguments) < 2 or arguments[1] not in ('0','1'):
        return 125
    try:
        cleanup, ready_fd, receipt_fd = _worker_options(arguments[2:])
        command = json.loads(arguments[0])
    except (ValueError, OSError, OverflowError):
        return 125
    shell=arguments[1]=='1'
    if (shell and not isinstance(command,str)) or (not shell and
        (not isinstance(command,list) or not command or not all(isinstance(x,str) for x in command))):
        return 125
    reset_foreign_loader()
    if sys.platform.startswith('linux'):
        from forge.tools.linux_process_worker import run
        return run(command, shell, cleanup_normal=cleanup, ready_fd=ready_fd, receipt_fd=receipt_fd)
    if sys.platform!='win32': return 125
    if gated and os.read(0,1)!=b'!': return 125
    if not gated:
        from forge.tools.windows_job import WindowsJob
        # The kernel closes this non-inheritable handle when the worker exits,
        # including forced termination. Do not close a job containing ourselves.
        job=WindowsJob()
        job.assign(os.getpid())
    return subprocess.call(command,shell=shell)
