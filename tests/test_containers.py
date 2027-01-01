"""Against running containers: FUNCAWAY_TEST_CONTAINERS="docker:name podman:name" uv run pytest"""

import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from funcaway import docker, podman, remote_open, ssh
from funcaway.connection import parse

HOSTS = os.environ.get("FUNCAWAY_TEST_CONTAINERS", "").split()


def test_names():
    assert parse("docker:a") == docker("a") != parse("podman:a") == podman("a")
    assert parse("me@host") == ssh("me@host") and parse("docker") == ssh("docker")
    assert podman("a", user="u").argv("x")[:6] == ["podman", "exec", "-i", "-u", "u", "--"]
    a = podman("a", via=ssh("b"))
    assert a.name == "podman:a on b" and a.argv("x")[0] == "ssh" and a != podman("a")


def test_impossible_ways():
    assert "cannot go through docker:a" in cli("ps", "--via", "docker:a", "b").stderr
    assert "ssh only" in cli("ps", "--via", "docker:a", "-p", "1", "docker:b").stderr


def cli(*args, **k):
    return subprocess.run([sys.executable, "-m", "funcaway", *args], capture_output=True, text=True, timeout=60, **k)


CODE = """
import functools, os, subprocess, sys, time
from tempd import tempd
from funcaway import remote

there = remote(sys.argv[1] if len(sys.argv) > 1 else "none", deps=["six"])

@there
def f(x):
    import six
    return six.__version__ != "", x * 2, os.path.exists("/proc/1")

@there
def count(n): yield from range(n)

@there
def slow():
    subprocess.Popen(["sleep", "61.5"])
    print("started", file=sys.stderr, flush=True)
    time.sleep(60)

@there
@tempd(idle=60)
def kept(): return os.getpid()

if __name__ == "__main__":
    if sys.argv[2] == "slow":
        slow()
    data = os.urandom(3_000_000)
    assert f(data) == (True, data * 2, True)
    assert list(count(3)) == [0, 1, 2]
    print(kept())
"""


@pytest.mark.parametrize("host", HOSTS)
def test_container(tmp_path, host):
    f = tmp_path / "job.py"
    f.write_text("# /// script\n# requires-python = '>=3.11'\n# dependencies = ['tempd', 'funcaway']\n# ///\n" + CODE)
    pids = []
    for _ in range(2):
        p = subprocess.run([sys.executable, f, host, "all"], capture_output=True, text=True, timeout=90)
        assert p.returncode == 0, p.stderr
        pids.append(p.stdout)
    assert pids[0] == pids[1]  # tempd kept it there
    listed = cli("ps", host).stdout
    assert listed.count("job.py") == listed.count("job.py (detached)") == 1, listed
    assert "in use" in cli("clean", host).stdout
    assert "stopped" in cli("stop", host, str(f)).stdout

    # However the client ends, nothing is left there.
    p = subprocess.Popen([sys.executable, f, host, "slow"], stderr=subprocess.PIPE, text=True)
    assert p.stderr
    while "started" not in p.stderr.readline():
        assert p.poll() is None
    listed = cli("ps", host).stdout
    assert "job.py" in listed and "detached" not in listed, listed
    p.kill()
    p.wait()
    time.sleep(1.5)
    assert "job.py" not in cli("ps", host).stdout
    assert "61.5" not in parse(host).run("cat /proc/[0-9]*/cmdline 2>/dev/null | tr '\\0' ' '")

    (tmp_path / "s.py").write_text("import time; print('up', flush=True); time.sleep(60)")
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        cmd = [sys.executable, "-m", "funcaway", "run", host, str(tmp_path / "s.py")]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
        assert p.stdout and p.stdout.readline() == "up\n"
        p.send_signal(sig)
        assert p.wait(20) == 128 + sig
        assert "s.py" not in cli("ps", host).stdout


@pytest.mark.parametrize("host", HOSTS)
def test_functions(host):
    env = {**os.environ, "FUNCAWAY_TEST_TARGET": host}
    p = subprocess.run(
        [sys.executable, Path(__file__).with_name("app.py")], env=env, capture_output=True, text=True, timeout=90
    )
    assert p.returncode == 0 and p.stdout.endswith("OK\n"), p.stdout + p.stderr


@pytest.mark.parametrize("host", HOSTS)
def test_missing_container(host):
    p = cli("ps", host + "-nope")
    assert p.returncode == 1 and "Traceback" not in p.stderr and "nope" in p.stderr
    assert cli("ps", "-p", "1", host).returncode == 2


@pytest.mark.parametrize("host", HOSTS)
def test_files(host):
    path, data = f"/tmp/funcaway-test-{uuid.uuid4().hex[:8]}", os.urandom(3_000_000)
    with remote_open(host, path, "wb") as f:
        f.write(data)
    with remote_open(host, path) as f:
        assert f.read() == data
    with remote_open(host, "/dev/zero") as f:
        assert f.read(5) == bytes(5)
    time.sleep(1)
    assert "/dev/zero" not in parse(host).run("ls -l /proc/[0-9]*/fd 2>/dev/null")  # nobody goes on reading it
    with pytest.raises(FileNotFoundError):
        remote_open(host, path + "-nope")
    parse(host).run(f"rm {path}")
