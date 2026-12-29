"""Validate local storage and bind selected files without opening a database."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat

from forge_core.protocol import ContractError


def file_identity(path):
    """No link/reparse traversal, including ancestors; bind the selected real file."""
    path=Path(os.path.abspath(path))
    for parent in reversed((path,*path.parents)):
        info=parent.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info,'st_file_attributes',0)&0x400:
            raise ContractError('File selection contains a link or reparse point')
    info=path.stat()
    if not path.is_file() or info.st_nlink!=1: raise ContractError('Selection must be one regular, unlinked file')
    return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)


@contextmanager
def selected_file(path,expected=None):
    identity=file_identity(path)
    if expected is not None and tuple(expected)!=identity: raise ContractError('Selected file changed',kind='STALE_REVISION',code=-32010)
    with Path(path).open('rb') as file:
        info=os.fstat(file.fileno())
        if (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)!=identity:
            raise ContractError('Selected file changed before opening',kind='STALE_REVISION',code=-32010)
        yield file
        if file_identity(path)!=identity: raise ContractError('Selected file changed while reading',kind='STALE_REVISION',code=-32010)


def sync_directory(path):
    if os.name != 'nt':
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


class DirectoryLock:
    """The OS handle is authoritative; a stale lock file does not own the directory."""
    def __init__(self, directory, *, existing=False):
        self.file = (directory / 'owner.lock').open('rb' if existing else 'a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                if not existing and self.file.seek(0, os.SEEK_END) == 0:
                    self.file.write(b'0')
                    self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            self.file.close()
            raise ContractError('Data directory already has a writer', kind='DATA_DIR_IN_USE', code=-32010) from error

    def close(self):
        if not self.file.closed:
            if os.name == 'nt':
                import msvcrt
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            self.file.close()


def validate_data_directory(directory):
    directory = directory.resolve()
    if str(directory).startswith(('\\\\', '//')) or any(part.casefold() in ('onedrive', 'dropbox', 'google drive') for part in directory.parts):
        raise ContractError('Use a supported local data directory', kind='UNSUPPORTED_PLATFORM', code=-32010)
    if os.name == 'nt':
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(str(directory.anchor)) != 3:
            raise ContractError('Data directory requires a fixed local drive', kind='UNSUPPORTED_PLATFORM', code=-32010)
    elif Path('/proc/self/mountinfo').is_file():
        matches = []
        for line in Path('/proc/self/mountinfo').read_text().splitlines():
            before, after = line.split(' - ', 1)
            mount = Path(before.split()[4].replace('\\040', ' '))
            if directory.is_relative_to(mount):
                matches.append((len(mount.parts), after.split()[0]))
        if matches and max(matches)[1] in ('nfs', 'nfs4', 'cifs', 'smb3', 'fuse.sshfs', '9p'):
            raise ContractError('Network filesystems are unsupported for control data', kind='UNSUPPORTED_PLATFORM', code=-32010)
    return directory


