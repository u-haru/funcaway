"""Run Python functions, modules and scripts on a machine you can reach over SSH, or in a container."""

from __future__ import annotations

from .api import RemoteError, module, remote
from .connection import Connection, docker, podman, ssh
from .files import remote_open

__all__ = ["Connection", "RemoteError", "docker", "module", "podman", "remote", "remote_open", "ssh"]
