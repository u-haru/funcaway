"""Ways to reach the place where code runs."""

from __future__ import annotations

import base64
import os
import shlex
import subprocess
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar

# For Popen on Windows, what start_new_session is elsewhere: Ctrl-C in our terminal does not reach the process.
OWN_GROUP: int = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


@dataclass(frozen=True, kw_only=True)
class Connection(ABC):
    """All that the rest of the library needs. To add another way, subclass it as a frozen dataclass."""

    # The uv to use there: a path, or "bundled" to always send our own copy.
    # None uses the one found there, and sends a copy if there is none.
    uv: str | None = None
    # The directory there that holds environments and sources.
    tmp: str = "/tmp"

    @property
    @abstractmethod
    def name(self) -> str:
        """What to call it in messages."""
        ...

    @abstractmethod
    def argv(self, script: str, tty: bool = False) -> list[str]:
        """The local command that runs `script` there with sh.

        Its stdin and stdout must be the script's, byte for byte unless `tty` asks for a terminal, and
        when it dies the script must see the end of its stdin.
        """
        ...

    def run(self, script: str, data: bytes = b"") -> str:
        """Run a shell script there and return its output. Its stderr goes to ours."""
        p = subprocess.run(self.argv(script), input=data, stdout=subprocess.PIPE)
        if p.returncode:
            raise ConnectionError(f"command on {self.name} failed with exit code {p.returncode} (see the output above)")
        return p.stdout.decode()


@dataclass(frozen=True)
class ssh(Connection):
    """A server. `host` may be `user@host` or a name from ~/.ssh/config.

    `via` is a server to go through, like ProxyJump: it only passes on what is encrypted for `host`, and needs no keys.
    """

    host: str
    port: int | None = None
    user: str | None = None
    identity: str | None = None
    via: ssh | None = None

    def __post_init__(self):
        if self.via and not isinstance(self.via, ssh):
            raise TypeError(
                f"ssh cannot go through {getattr(self.via, 'name', repr(self.via))}, only through another ssh(...)"
            )

    @property
    def name(self) -> str:
        return self.host + (f" via {self.via.name}" if self.via else "")

    def _options(self) -> list[str]:
        o = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15"]
        if self.port:
            o += ["-p", str(self.port)]
        if self.user:
            o += ["-l", self.user]
        if self.identity:
            o += ["-i", os.path.expanduser(self.identity)]
        if self.via:
            # ssh replaces %h and %p in this, and %% by %. Unlike with -J, the options here apply to that server too.
            hop = [a.replace("%", "%%") for a in (*self.via._options(), "--", self.via.host)]
            join = subprocess.list2cmdline if sys.platform == "win32" else shlex.join  # there no shell runs it
            o += ["-o", "ProxyCommand=" + join(["ssh", "-W", "[%h]:%p", *hop])]
        return o

    def argv(self, script: str, tty: bool = False) -> list[str]:
        # sshd hands this to the user's login shell, and fish or csh quote differently from sh. So that shell
        # only ever sees base64; sh unpacks it. Values inside `script` still need shlex.quote.
        packed = base64.b64encode(script.encode()).decode()
        terminal = ["-t", "-q"] if tty else ["-T"]
        return [
            "ssh",
            *terminal,
            *self._options(),
            "--",
            self.host,
            f"""exec sh -c 'eval "$(echo {packed} | base64 -d)"'""",
        ]


@dataclass(frozen=True)
class docker(Connection):
    """A running container, reached with the docker command and whatever daemon that is set up to use.

    `via` is the server where the container runs, if not this machine. It only passes the data on.
    """

    command: ClassVar[str] = "docker"
    container: str
    user: str | None = None
    via: Connection | None = None

    @property
    def name(self) -> str:
        return f"{self.command}:{self.container}" + (f" on {self.via.name}" if self.via else "")

    def argv(self, script: str, tty: bool = False) -> list[str]:
        user = ["-u", self.user] if self.user else []
        command = [self.command, "exec", "-it" if tty else "-i", *user, "--", self.container, "sh", "-c", script]
        return self.via.argv(f"exec {shlex.join(command)}", tty) if self.via else command


class podman(docker):
    """A running container, reached with the podman command."""

    command = "podman"


def parse(target: str) -> ssh | docker:
    """`docker:container`, `podman:container`, or else something ssh understands."""
    kind, _, container = target.partition(":")
    kinds = {"docker": docker, "podman": podman}
    return kinds[kind](container) if kind in kinds and container else ssh(target)
