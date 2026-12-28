"""Without FUNCAWAY_TEST_HOST, the SSH tests connect to an SSH server in a container that lives as long as they run."""

import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

NAME = "funcaway-test"  # an SSH host name that only our own configuration knows
IMAGE = """
FROM docker.io/library/debian:stable-slim
RUN apt-get update && apt-get install -y --no-install-recommends openssh-server procps ca-certificates \\
    && rm -rf /var/lib/apt/lists/* && mkdir -p /run/sshd && useradd -m -s /bin/bash -p '*' dev
"""

# Started in the background, a shell makes us and our children ignore Ctrl-C, which some tests send.
signal.signal(signal.SIGINT, signal.default_int_handler)


def _engine() -> str | None:
    for name in ("podman", "docker"):
        if shutil.which(name) and subprocess.run([name, "info"], capture_output=True).returncode == 0:
            return name
    return None


ENGINE = None if os.environ.get("FUNCAWAY_TEST_HOST") or not shutil.which("ssh") else _engine()
if ENGINE:
    os.environ["FUNCAWAY_TEST_HOST"] = NAME  # before the test modules read it
    os.environ.pop("FUNCAWAY_TEST_IDENTITY", None)


@pytest.fixture(scope="session")
def server():
    """Start the container, and put an `ssh` that knows it first in PATH, so ~/.ssh is neither used nor changed."""
    if not ENGINE:
        yield
        return

    def run(*args: str, input: str | None = None) -> str:
        p = subprocess.run([str(ENGINE), *args], capture_output=True, text=True, input=input)
        assert p.returncode == 0, f"{ENGINE} {args[0]}: {p.stderr}"
        return p.stdout.strip()

    run("build", "-t", NAME, "-", input=IMAGE)
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", d / "key"], check=True)
        sshd = "exec /usr/sbin/sshd -D -e -o PasswordAuthentication=no"
        box = run("run", "-d", "--rm", "--init", "-p", "127.0.0.1::22", NAME, "sh", "-c", sshd)
        try:
            install = "umask 077; mkdir -p ~/.ssh; cat > ~/.ssh/authorized_keys"
            run(
                "exec",
                "-i",
                "-u",
                "dev",
                "-e",
                "HOME=/home/dev",
                box,
                "sh",
                "-c",
                install,
                input=(d / "key.pub").read_text(),
            )
            port = run("port", box, "22").splitlines()[0].rpartition(":")[2]
            (d / "config").write_text(
                f"Host {NAME}\n  HostName 127.0.0.1\n  Port {port}\n  User dev\n  IdentityFile {d}/key\n"
                f"  IdentitiesOnly yes\n  UserKnownHostsFile {d}/known_hosts\n  StrictHostKeyChecking accept-new\n"
                "  LogLevel ERROR\n"
            )
            (d / "bin").mkdir()
            (d / "bin/ssh").write_text(f'#!/bin/sh\nexec {shutil.which("ssh")} -F {d}/config "$@"\n')
            (d / "bin/ssh").chmod(0o755)
            with pytest.MonkeyPatch.context() as m:
                m.setenv("PATH", f"{d}/bin:{os.environ['PATH']}")
                for _ in range(50):
                    if subprocess.run(["ssh", NAME, "true"], capture_output=True).returncode == 0:
                        break
                    time.sleep(0.2)
                else:
                    raise AssertionError(f"cannot connect: {run('logs', box)}")
                yield
        finally:
            run("rm", "-f", "-t", "0", box) if ENGINE == "podman" else run("rm", "-f", box)
