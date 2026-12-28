"""One terminal frame on a private Linux supervisor pipe. Standard library only."""
import asyncio
import os
import re


MAX_FRAME = 96  # A single nonblocking write, well below PIPE_BUF.


def unknown(reason):
    return {'state': 'unknown', 'scope': 'owned-process-tree', 'reason': reason}


def send_receipt(fd, failure=None):
    """A transferred owner may already have closed its end of the pipe."""
    try:
        os.set_blocking(fd, False)
        frame = b'clean\n' if failure is None else b'unknown:' + failure.encode('ascii', 'replace')[:64] + b'\n'
        os.write(fd, frame)
    except OSError:
        # A short or missing frame cannot attest to cleanup.
        pass
    finally:
        os.close(fd)


class ReceiptPipe:
    def __init__(self):
        self.reader, self.writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)

    def close_writer(self):
        if self.writer is not None:
            os.close(self.writer)
            self.writer = None

    def close(self):
        self.close_writer()
        if self.reader is not None:
            os.close(self.reader)
            self.reader = None

    def collect(self):
        """Called after process exit. Demand exactly one frame AND EOF, never wait for a leaked fd."""
        try:
            data = os.read(self.reader, MAX_FRAME + 1)
            if not data:
                return unknown('missing_cleanup_receipt')
            if len(data) > MAX_FRAME or os.read(self.reader, 1):
                return unknown('invalid_cleanup_receipt')
            if data == b'clean\n':
                return {'state': 'clean', 'scope': 'owned-process-tree',
                        'reason': 'subreaper_reaped_owned_descendants'}
            match = re.fullmatch(rb'unknown:([a-zA-Z0-9_]{1,64})\n', data)
            return unknown(match[1].decode()) if match else unknown('invalid_cleanup_receipt')
        except OSError:
            return unknown('unconfirmed_cleanup_pipe')
        finally:
            self.close()


async def settle(task):
    """Finish the same owned task even if the waiting caller is cancelled again."""
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return task.result()
