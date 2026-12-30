'''Shell write rules for commands that have already been authorized.'''

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


ExecutionProfileName = Literal['host', 'writable-host']


@dataclass(frozen=True, slots=True)
class ExecutionProfile:
    '''This setting never grants permission to start a process.'''

    name: ExecutionProfileName = 'host'
    allow_command_file_writes: bool = False

    @classmethod
    def host(cls) -> ExecutionProfile:
        '''Return the conservative profile for a user's real machine.'''
        return cls(name='host', allow_command_file_writes=False)

    @classmethod
    def writable_host(cls) -> ExecutionProfile:
        '''Allow command writes on the host, subject to the active policy.'''
        return cls(name='writable-host', allow_command_file_writes=True)
