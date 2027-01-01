"""Files on the server, over a connection of their own, so that they wait for no call. agent.py has the other end.

After a line that says it is ready, the content travels in chunks, each after its length. A length of 0 says that
it is complete, so neither side takes a broken connection for the end.
"""

from __future__ import annotations

import errno
import io
import os
import subprocess
from pathlib import PurePath
from typing import BinaryIO, Literal, cast, overload

from .agent import LENGTH, MARK
from .api import WORKER
from .connection import OWN_GROUP, Connection, parse


class _Remote:
    """A file there and the local process (ssh, docker) that carries its content."""

    def __init__(self, target: Connection, path: str, mode: str):
        from . import server  # needs files that the server does not have

        self.name = f"{target.name}:{path}"
        script = server.file(target, "read" if mode == "rb" else "write", path)
        for _ in range(2):
            self.proc = subprocess.Popen(
                target.argv(script),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                bufsize=0,
                start_new_session=True,  # Ctrl-C must reach us, not kill that process behind our back
                creationflags=OWN_GROUP,
            )
            self.stdin, self.stdout = cast(io.FileIO, self.proc.stdin), cast(io.FileIO, self.proc.stdout)
            try:
                answer = self.answer()
            except BaseException:
                self.end()
                raise
            if answer == ["ready"]:
                return
            self.end()
            if answer[:2] != ["need", "uv"]:
                break
            server.send_uv(target, answer[2])
        raise ConnectionError(f"could not open {self.name} (see the output above)")

    def answer(self) -> list[str]:
        """The next line for us. Others come from the user's shell startup files."""
        while line := self.stdout.readline():
            words = line.decode(errors="replace").split()
            if words[:1] == [MARK]:
                if words[1:2] == ["error"]:
                    code = getattr(errno, words[-1], errno.EIO)
                    raise OSError(code, os.strerror(code), self.name)
                return words[1:]
        return []

    def send(self, data) -> None:
        view = memoryview(data)
        try:
            while view:
                view = view[self.stdin.write(view) :]
        except OSError as e:
            self.stdin.close()
            self.answer()  # raises what went wrong there, if that is why
            raise ConnectionError(f"{self.name}: the connection broke") from e

    def receive(self, buffer) -> None:
        view = memoryview(buffer)
        while view:
            if not (n := self.stdout.readinto(view)):
                raise ConnectionError(f"{self.name}: the connection broke before the end of the file")
            view = view[n:]

    def end(self) -> None:
        """End the transfer. The server forgets a file that is not complete."""
        self.stdin.close()
        self.stdout.close()
        try:
            self.proc.wait(1)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


class _Reader(io.RawIOBase):
    def __init__(self, remote: _Remote):
        self._remote, self.name = remote, remote.name
        self._left = 0  # of the current chunk
        self._complete = False

    def readable(self) -> bool:
        return True

    def readinto(self, buffer, /) -> int:
        try:
            if not self._left and not self._complete:
                length = bytearray(LENGTH.size)
                self._remote.receive(length)
                (self._left,) = LENGTH.unpack(length)
                self._complete = not self._left
            view = memoryview(buffer).cast("B")[: self._left]
            self._remote.receive(view)
        except BaseException:
            self._remote.end()  # we no longer know where a chunk begins
            raise
        self._left -= len(view)
        return len(view)

    def close(self) -> None:
        if not self.closed:
            super().close()
            self._remote.end()


class _Writer(io.RawIOBase):
    """Only the end of the `with` block puts the file in its place. What wraps us may close us because of an error."""

    def __init__(self, remote: _Remote):
        self._remote, self.name = remote, remote.name
        self._inside = False  # the `with` block

    def writable(self) -> bool:
        return True

    def write(self, data, /) -> int:
        if self.closed:
            raise ValueError("write to closed file")
        if not self._inside:
            raise ValueError("write to it in a `with` block, whose end completes the file")
        view = memoryview(data).cast("B")
        if view:
            try:
                self._remote.send(LENGTH.pack(len(view)))
                self._remote.send(view)
            except BaseException:  # a chunk may be incomplete, so nothing can follow
                self.close()
                self._remote.end()
                raise
        return len(view)

    def close(self) -> None:
        super().close()
        if not self._inside:
            self._remote.end()

    def __enter__(self):
        if self._inside:
            raise ValueError("already in a `with` block")
        super().__enter__()
        self._inside = True
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._inside = False
        try:
            if exc_type is None:
                self._remote.send(LENGTH.pack(0))
                if self._remote.answer() != ["done"]:
                    raise ConnectionError(f"{self.name}: the connection broke, and the new file may be there or not")
        finally:
            self.close()


@overload
def remote_open(
    target: Connection | str, path: str | os.PathLike[str], mode: Literal["rb"] = "rb"
) -> io.BufferedReader: ...
@overload
def remote_open(target: Connection | str, path: str | os.PathLike[str], mode: Literal["wb"]) -> BinaryIO: ...
def remote_open(target: Connection | str, path: str | os.PathLike[str], mode: str = "rb"):
    """Open a file on `target` to read ("rb") or write ("wb") it from start to end.

    Writing takes a `with` block. The file appears at the end of it, and not at all if it fails.
    Only if that end itself is interrupted, or the connection breaks then, can it be there despite the error.
    On the server this is just open(), so there a file changes as it is written.
    """
    if mode not in ("rb", "wb"):
        raise ValueError(f"mode must be 'rb' or 'wb', not {mode!r}")
    name = path.as_posix() if isinstance(path, PurePath) else os.fspath(path)
    if WORKER:
        return open(os.path.expanduser(name), mode)
    remote = _Remote(parse(target) if isinstance(target, str) else target, name, mode)
    return _Writer(remote) if mode == "wb" else io.BufferedReader(_Reader(remote), 1 << 20)
