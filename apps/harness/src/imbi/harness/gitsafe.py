"""The git options and the token pipe of each git command that the
runner or the executor runs with a GitHub token (H22, ADR 0029)."""

import contextlib
import os
import typing

if typing.TYPE_CHECKING:
    from collections import abc

#: Reads the token from ``IMBI_GIT_TOKEN_FD`` (``apps/harness/
#: git-credential-fd``).
CREDENTIAL_HELPER = '/usr/local/libexec/git-credential-fd'
TOKEN_FD = 'IMBI_GIT_TOKEN_FD'


def config(*, http: bool = False, credential: bool = True) -> list[str]:
    """The ``-c`` options: the descriptor credential helper (the empty
    value first removes other helpers), and only the https transport
    (and http with ``http``): no ``ext::``, ``file://``, or ssh."""
    args: list[str] = []
    if credential:
        args += [
            '-c',
            'credential.helper=',
            '-c',
            f'credential.helper={CREDENTIAL_HELPER}',
        ]
    args += ['-c', 'protocol.allow=never']
    if http:
        args += ['-c', 'protocol.http.allow=always']
    return [*args, '-c', 'protocol.https.allow=always']


@contextlib.contextmanager
def token_pipe(
    token: str | None, env: dict[str, str]
) -> abc.Generator[tuple[int, ...]]:
    """Put ``token`` on a pipe and its descriptor in ``env``. Yield the
    ``pass_fds`` of the child; close the read end at the exit."""
    if token is None:
        yield ()
        return
    read, write = os.pipe()
    try:
        # A pipe holds 64 KiB, so the write does not block.
        with os.fdopen(write, 'w') as out:
            out.write(token)
        env[TOKEN_FD] = str(read)
        yield (read,)
    finally:
        os.close(read)
