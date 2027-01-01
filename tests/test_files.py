"""remote_open on this machine. test_server.py and test_containers.py go elsewhere with it."""

import io
import os
import shutil
import signal
import subprocess
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from funcaway import Connection, remote_open


class Shell(Connection):
    """Like a server whose .bashrc prints something."""

    name = "shell"
    before = "echo hello; printf '\\377 no newline'"

    def argv(self, script, tty=False):
        return ["sh", "-c", self.before + "\n" + script]


def test_round_trip(tmp_path):
    data = os.urandom(5_000_001)
    with remote_open(Shell(), tmp_path / "a", "wb") as f:
        f.write(data)
        assert not (tmp_path / "a").exists()
    assert (tmp_path / "a").read_bytes() == data
    with remote_open(Shell(), tmp_path / "a") as f, open(tmp_path / "b", "wb") as g:
        shutil.copyfileobj(f, g)
        assert f.read(1) == b""
    assert (tmp_path / "b").read_bytes() == data
    with remote_open(Shell(), tmp_path / "empty", "wb") as f:
        f.write(b"")
    with remote_open(Shell(), tmp_path / "empty") as f:
        assert f.read() == b""
    assert sorted(os.listdir(tmp_path)) == ["a", "b", "empty"]


def test_wrappers(tmp_path):
    (tmp_path / "in").mkdir()
    for i in range(20):
        (tmp_path / f"in/{i}").write_text(str(i))
    with remote_open(Shell(), tmp_path / "x.tar", "wb") as f, tarfile.open(fileobj=f, mode="w|") as tar:
        tar.add(tmp_path / "in", "in")
    with remote_open(Shell(), tmp_path / "x.tar") as f, tarfile.open(fileobj=f, mode="r|") as tar:
        assert len(tar.getnames()) == 21

    with remote_open(Shell(), tmp_path / "a", "wb") as f, io.TextIOWrapper(f) as text:  # which closes f
        text.write("old")
    with pytest.raises(KeyError), remote_open(Shell(), tmp_path / "a", "wb") as f, io.TextIOWrapper(f) as text:
        text.write("partial")
        raise KeyError
    assert (tmp_path / "a").read_text() == "old"


@pytest.mark.parametrize("name", ["日本 語", "a'b", "$(touch pwned)", "-n", "a\n", "x" * 250, "*", "a\\b", '"'])
def test_names(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    for path in (name, f"{tmp_path}/{name}", f"~/{name}"):
        with remote_open(Shell(), path, "wb") as f:
            f.write(path.encode())
        with remote_open(Shell(), path) as f:
            assert f.read() == path.encode()
        assert os.listdir(tmp_path) == [name]


def test_errors(tmp_path):
    (tmp_path / "old").write_text("old")
    for mode in ("rb", "wb"):
        with pytest.raises(IsADirectoryError):
            remote_open(Shell(), tmp_path, mode)
        for path in ("nope/x", "nope/../old"):
            with pytest.raises(FileNotFoundError, match="nope"):
                remote_open(Shell(), tmp_path / path, mode)
    (tmp_path / "bad").symlink_to("nope/../old")
    (tmp_path / "loop").symlink_to("loop")
    for path in ("/dev/null", tmp_path / "bad", tmp_path / "loop"):
        with pytest.raises(OSError):
            remote_open(Shell(), path, "wb")
    assert (tmp_path / "old").read_text() == "old"
    with pytest.raises(ValueError, match="mode"):
        remote_open(Shell(), tmp_path / "old", "w")  # ty: ignore
    if os.getuid():
        (tmp_path / "old").chmod(0)
        for mode in ("rb", "wb"):
            with pytest.raises(PermissionError):
                remote_open(Shell(), tmp_path / "old", mode)


def test_replaces_like_open(tmp_path):
    (tmp_path / "a").write_text("old")
    (tmp_path / "a").chmod(0o640)
    (tmp_path / "link").symlink_to("a")
    umask = os.umask(0o027)
    try:
        for name in ("link", "new"):
            with remote_open(Shell(), tmp_path / name, "wb") as f:
                f.write(b"new")
                (part,) = tmp_path.glob(".funcaway.*")
                assert part.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(umask)
    for name in ("a", "new"):
        assert (tmp_path / name).read_text() == "new" and (tmp_path / name).stat().st_mode & 0o777 == 0o640
    assert (tmp_path / "link").is_symlink() and sorted(os.listdir(tmp_path)) == ["a", "link", "new"]


def test_unfinished_files_do_not_appear(tmp_path):
    (tmp_path / "a").write_text("old")
    with pytest.raises(KeyError), remote_open(Shell(), tmp_path / "a", "wb") as f:
        f.write(b"x" * 3_000_000)
        raise KeyError
    f = remote_open(Shell(), tmp_path / "a", "wb")
    with pytest.raises(ValueError, match="with"):
        f.write(b"x")
    f.close()
    with pytest.raises(ValueError, match="already"), remote_open(Shell(), tmp_path / "a", "wb") as f:
        with f:
            pass
    assert (tmp_path / "a").read_text() == "old" and os.listdir(tmp_path) == ["a"]


def test_full_disk(tmp_path):
    class Small(Shell):
        before = "ulimit -f 1000"

    (tmp_path / "a").write_text("old")
    with pytest.raises(OSError, match="large"), remote_open(Small(), tmp_path / "a", "wb") as f:
        f.write(bytes(9_000_000))
    with pytest.raises(ValueError), remote_open(Small(), tmp_path / "a", "wb") as f:
        with pytest.raises(OSError, match="large"):
            f.write(bytes(9_000_000))
        # Whoever goes on after the error does not get half a file.
    assert (tmp_path / "a").read_text() == "old" and os.listdir(tmp_path) == ["a"]


def test_interrupted(tmp_path):
    def interrupt(*_):
        raise KeyboardInterrupt

    (tmp_path / "a").write_text("old")
    before = signal.signal(signal.SIGALRM, interrupt)
    try:
        with pytest.raises(KeyboardInterrupt), remote_open(Shell(), tmp_path / "a", "wb") as f:
            remote: Any = f
            os.kill(remote._remote.proc.pid, signal.SIGSTOP)  # it is the other side here
            signal.setitimer(signal.ITIMER_REAL, 0.3)
            f.write(bytes(9_000_000))
    finally:
        signal.signal(signal.SIGALRM, before)
    assert (tmp_path / "a").read_text() == "old"


@pytest.mark.parametrize("mode", ["rb", "wb"])
def test_broken_connection(tmp_path, mode):
    (tmp_path / "a").write_bytes(bytes(9_000_000))
    f: Any = remote_open(Shell(), tmp_path / "a", mode)
    with pytest.raises(ConnectionError), f:
        (f if mode == "wb" else f.raw)._remote.proc.kill()
        f.read() if mode == "rb" else f.write(b"x" * 9_000_000)
    assert (tmp_path / "a").read_bytes() == bytes(9_000_000)


def test_error_while_reading():
    with remote_open(Shell(), "/proc/self/mem") as f, pytest.raises(ConnectionError, match="before the end"):
        f.read()


def test_stops_reading_early():
    with remote_open(Shell(), "/dev/zero") as f:
        assert f.read(3) == bytes(3)
        raw: Any = f.raw
    assert f.closed and raw._remote.proc.returncode is not None


def test_many_at_once(tmp_path):
    def write(i):
        with remote_open(Shell(), tmp_path / "a", "wb") as f:
            f.write(bytes([i]) * 2_000_000)

    with ThreadPoolExecutor() as pool:
        list(pool.map(write, range(8)))
    data = (tmp_path / "a").read_bytes()
    assert len(data) == 2_000_000 and len(set(data)) == 1 and os.listdir(tmp_path) == ["a"]


def test_on_the_server_it_is_open(tmp_path):
    path = str(tmp_path / "a")
    code = f"from funcaway import remote_open\nwith remote_open('nowhere', {path!r}, 'wb') as f: f.write(b'x')"
    subprocess.run([sys.executable, "-c", code], env={**os.environ, "FUNCAWAY_WORKER": "x"}, check=True)
    assert (tmp_path / "a").read_text() == "x"
