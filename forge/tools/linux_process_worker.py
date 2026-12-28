'''Own one Linux command, including detached descendants and inherited pipes.

Standard-library-only entrypoint, run by shell.run_process. A command completes
when its process tree and output complete, including redirected descendants.
Cancellation reaps this command's descendants, never peers.
'''
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time


def children():
    return [int(pid) for pid in Path(
        f'/proc/self/task/{os.getpid()}/children'
    ).read_text().split()]


def reap_children():
    """Reap exited children and ask the kernel if any children remain."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if not pid:
            return False


def cleanup():
    deadline = time.monotonic() + 1.5
    # Reap after the last wake too. An exited child remains visible in /proc
    # as a zombie until waitpid, even when the cleanup deadline has elapsed.
    while not reap_children():
        if time.monotonic() >= deadline:
            return False
        for pid in children():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.005)
    return True


def run(command, shell, *, cleanup_normal=False, ready_fd=None, receipt_fd=None):
    if receipt_fd is not None:
        from forge.release.cleanup_receipt import send_receipt
        os.set_inheritable(receipt_fd, False)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0):  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), 'Cannot establish command ownership')
    interrupted = 0

    def stop(number, frame):
        nonlocal interrupted
        interrupted = number

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    if ready_fd is not None:
        os.write(ready_fd, b'!')
        os.close(ready_fd)
    normal_exit = False
    process = None
    try:
        process = subprocess.Popen(command, shell=shell, close_fds=True, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
        # Relay without blocking on a full output pipe. Holding the worker alive
        # until EOF keeps daemonized pipe holders inside its cancellation scope.
        with selectors.PollSelector() as selector:
            streams = []
            for source, target in ((process.stdout, 1), (process.stderr, 2)):
                os.set_blocking(source.fileno(), False)
                os.set_blocking(target, False)
                streams.append({'source': source, 'target': target, 'buffer': bytearray(), 'eof': False})
            while not interrupted:
                code = process.poll()
                if code is not None and all(s['eof'] and not s['buffer'] for s in streams):
                    # The shell may exit before its redirected child. Keep the
                    # same owner alive, so the command deadline still applies.
                    # Helper supervisors instead reclaim children on exit.
                    if cleanup_normal or reap_children():
                        normal_exit = True
                        return code if code >= 0 else 128 - code
                for key in list(selector.get_map().values()):
                    selector.unregister(key.fd)
                for stream in streams:
                    if not stream['eof'] and len(stream['buffer']) < 65536:
                        selector.register(stream['source'], selectors.EVENT_READ, (stream, 'read'))
                    if stream['buffer']:
                        selector.register(stream['target'], selectors.EVENT_WRITE, (stream, 'write'))
                for key, _ in selector.select(0.02):
                    stream, operation = key.data
                    try:
                        if operation == 'read':
                            data = os.read(key.fd, 65536 - len(stream['buffer']))
                            if data:
                                stream['buffer'].extend(data)
                            else:
                                stream['eof'] = True
                        else:
                            size = os.write(key.fd, stream['buffer'])
                            del stream['buffer'][:size]
                    except BlockingIOError:
                        continue
            return 128 + interrupted
    finally:
        failure = None
        # Normal completion already observed ECHILD above. Helper exit and
        # interruption must also reach ECHILD, even if the launcher is gone.
        if not normal_exit or cleanup_normal:
            try:
                if not cleanup():
                    failure = 'cleanup_deadline'
            except Exception as error:
                failure = type(error).__name__
                # Losing /proc visibility does not invalidate this Popen handle.
                # Stop only our direct child. Its exit cannot certify the tree.
                if process is not None and process.poll() is None:
                    try:
                        process.kill()
                        process.wait(timeout=0.15)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
        if process is not None:
            for stream in (process.stdout, process.stderr):
                stream.close()
        if receipt_fd is not None:
            send_receipt(receipt_fd, failure)
        elif failure:
            # Compatibility for callers without the terminal pipe.
            try:
                os.set_blocking(2, False)
                os.write(2, b'FORGECODE_COMMAND_CLEANUP_INCOMPLETE\n')
            except OSError:
                pass
            raise SystemExit(125)


if __name__ == '__main__':
    raise SystemExit(run(json.loads(sys.argv[1]), sys.argv[2] == '1',
        cleanup_normal=len(sys.argv) == 4 and sys.argv[3] == '--cleanup-on-exit'))
