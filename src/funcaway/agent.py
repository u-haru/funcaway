"""The server's side of everything but the calls themselves: files, environments, processes.

server.py passes this file as text to `python -c` there, so it can use nothing but the standard library.

<base>/                 private to the user
  env/<hash>/           spec/ (what defines it), venv/ and .ok, which holds the number of files venv/ should have
  src/<name>/           a copy of the user's sources, with .funcaway/ (this package) and .sent (what we put there)
  bin/                  uv, if the server has none that we can use, and the path of the Python that runs this file

A program we start holds a shared lock on its env and src directories, which `clean` and systemd-tmpfiles respect.
Processes it leaves behind (a tempd daemon, say) do not, so those are found by the variables they inherit.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple, NoReturn

if sys.platform != "win32":  # where the client only needs MARK
    import fcntl

MARK = "FUNCAWAY"
LENGTH = struct.Struct("!Q")  # before each chunk of a file
OLDEST_UV = (0, 6)  # the first with `sync --script --active`
OLDEST_PYTHON = (3, 11)


def fail(why: str) -> NoReturn:
    sys.exit(f"funcaway: {why}")


def need(what: str) -> NoReturn:
    """Tell the client to provide something and come back."""
    print(f"\n{MARK} need {what}", flush=True)
    sys.exit()


def hold(d: Path, how: int) -> int | None:
    """Lock a directory. None if it does not exist or, with LOCK_NB, if someone else has it."""
    while True:
        try:
            fd = os.open(d, os.O_RDONLY)
        except FileNotFoundError:
            return None
        try:
            fcntl.flock(fd, how)
            if os.path.samestat(os.fstat(fd), os.stat(d)):
                return fd
        except BlockingIOError:
            os.close(fd)
            return None
        except FileNotFoundError:
            pass
        os.close(fd)  # `clean` deleted it while we waited


def received() -> dict[str, tuple[bytes, bool]]:
    """The files the client sends: name -> content, executable."""
    files = {}
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as tf:
        for m in tf:
            f = tf.extractfile(m)
            assert f
            files[m.name] = f.read(), bool(m.mode & 0o100)
    return files


def write(path: Path, data: bytes, executable: bool = False) -> None:
    """Replace a file at once, so that nobody reads half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.chmod(0o755 if executable else 0o644)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


# Sources


def sent(src: Path) -> dict:
    try:
        return json.loads((src / ".sent").read_bytes())
    except (FileNotFoundError, ValueError):
        return {"id": None, "files": []}


def is_current(src: Path, src_id: str) -> bool:
    state = sent(src)
    return state["id"] == src_id and all((src / f).is_file() for f in state["files"])


def update_sources(src: Path, src_id: str) -> None:
    """Replace only what differs, so that programs that watch their files notice edits and nothing else, and
    delete what we sent before but not now. Files the user's code wrote there stay."""
    files = received()
    src.mkdir(parents=True, exist_ok=True)
    with (src.parent / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if is_current(src, src_id):
            return  # another client was faster
        old = sent(src)["files"]
        write(src / ".sent", json.dumps({"id": None, "files": sorted({*old, *files})}).encode())
        for name in {*old} - {*files}:
            (src / name).unlink(missing_ok=True)
        for name, (data, executable) in files.items():
            f = src / name
            if f.is_file() and f.read_bytes() == data and os.access(f, os.X_OK) == executable:
                continue
            write(f, data, executable)
            # Python matches a .pyc to its source by size and time in seconds: not enough for two quick edits.
            for pyc in (f.parent / "__pycache__").glob(f"{f.stem}.*.pyc"):
                pyc.unlink(missing_ok=True)
        write(src / ".sent", json.dumps({"id": src_id, "files": sorted(files)}).encode())


# Environments


def count(d: str) -> int:
    """The files below `d`. Links that lead nowhere do not count: venv/ may consist of links into uv's cache."""
    n = 0
    with os.scandir(d) as entries:
        for e in entries:
            if e.is_dir():
                n += count(e.path)
            elif not e.name.endswith(".pyc") and e.is_file():
                n += 1
    return n


def is_intact(env: Path) -> bool:
    """/tmp gets cleaned by age, and uv's cache by users: then there are fewer files than there were."""
    try:
        return count(str(env / "venv")) >= int((env / ".ok").read_text())
    except (FileNotFoundError, ValueError):
        return False


def build(env: Path, uv: str, own_uv: bool, sync: list[str], here: str) -> None:
    check_uv(uv, own_uv)
    env.mkdir(parents=True, exist_ok=True)
    start, told = time.monotonic(), False
    while (lock := hold(env, fcntl.LOCK_EX | fcntl.LOCK_NB)) is None:
        if is_intact(env):
            return
        env.mkdir(parents=True, exist_ok=True)
        if not (env / ".ok").exists():
            if not told:
                print("[funcaway] waiting for another client that is building it", file=sys.stderr, flush=True)
                told = True
        elif time.monotonic() - start > 3:  # not just someone who looks at it, as we do
            fail("files are missing from the environment, and a program still uses it: `funcaway stop` that first")
        time.sleep(0.3)
    if is_intact(env):
        return
    for d in ("venv", "spec", "tmp"):
        shutil.rmtree(env / d, ignore_errors=True)
    (env / ".ok").unlink(missing_ok=True)
    for name, (data, executable) in received().items():
        write(env / "spec" / name, data, executable)
    (env / "tmp").mkdir()
    environ = {
        **os.environ,
        "TMPDIR": str(env / "tmp"),  # uv leaves lock files in it
        "VIRTUAL_ENV": str(env / "venv"),  # for scripts
        "UV_PROJECT_ENVIRONMENT": str(env / "venv"),
    }
    cache = Path(subprocess.run([uv, "cache", "dir"], capture_output=True, text=True, check=True).stdout.strip())
    cache.mkdir(parents=True, exist_ok=True)
    if cache.stat().st_dev != env.stat().st_dev:
        # uv would copy every file, and /tmp is often RAM: link to the cache instead.
        environ.setdefault("UV_LINK_MODE", "symlink")
    command = [uv, "sync", "-q", *sync]
    if subprocess.run(command, cwd=env / "spec" / here, env=environ, stdin=subprocess.DEVNULL).returncode:
        fail("uv could not build the environment (see above)")
    version = re.search(r"(?m)^version\w* *= *(\d+)\.(\d+)", (env / "venv/pyvenv.cfg").read_text())
    if version and (int(version[1]), int(version[2])) < OLDEST_PYTHON:
        fail(f"the environment got Python {version[1]}.{version[2]}, but funcaway needs 3.11 or newer")
    shutil.rmtree(env / "tmp")
    write(env / ".ok", str(count(str(env / "venv"))).encode())
    os.close(lock)


def check_uv(uv: str, own: bool) -> None:
    if not os.access(uv, os.X_OK):
        need(f"uv {os.uname().machine}")
    text = subprocess.run([uv, "--version"], capture_output=True, text=True).stdout
    version = re.search(r"(\d+)\.(\d+)", text)
    if version is None or (int(version[1]), int(version[2])) < OLDEST_UV:
        if own:
            fail(f"{uv} is too old ({text.strip()}); 0.6 or newer is needed")
        need(f"uv {os.uname().machine}")


# Files, for files.py


def tell(what: str) -> None:
    print(f"\n{MARK} {what}", flush=True)


def leave_with_client() -> None:
    """In a container nothing else tells us that the client is gone, and we could wait forever to send it more."""
    while os.read(0, 1 << 16):
        pass
    os._exit(0)


def read_file(path: str) -> None:
    threading.Thread(target=leave_with_client, daemon=True).start()
    with open(os.path.expanduser(path), "rb") as f:
        tell("ready")
        out = sys.stdout.buffer
        while True:
            try:
                chunk = f.read(1 << 20)
            except OSError as e:  # in the middle of the content: only its missing end can tell the client
                fail(f"{path}: {e.strerror}")
            out.write(LENGTH.pack(len(chunk)))
            out.write(chunk)
            if not chunk:
                break
        out.flush()


def write_file(path: str) -> None:
    """Write beside the old file, or the one a link leads to, and replace that when everything is there."""
    path = os.path.expanduser(path)
    try:
        old = os.stat(path)
    except FileNotFoundError:
        if os.path.islink(path):  # to nothing
            raise
        os.stat(os.path.dirname(path) or ".")  # realpath would accept missing/../file
        old = None
    target = Path(os.path.realpath(path))
    if path.endswith("/") or (old and stat.S_ISDIR(old.st_mode)):
        raise IsADirectoryError(errno.EISDIR, path)
    if old and not stat.S_ISREG(old.st_mode):
        raise OSError(errno.EINVAL, path)
    if old and not os.access(target, os.W_OK):
        raise PermissionError(errno.EACCES, path)
    umask = os.umask(0o077)
    fd, name = tempfile.mkstemp(prefix=".funcaway.", dir=target.parent)  # which only we can read
    try:
        with open(fd, "wb") as f:
            tell("ready")
            inp = sys.stdin.buffer
            while True:
                length = inp.read(LENGTH.size)
                if len(length) < LENGTH.size:
                    return  # the client gave up or is gone
                (left,) = LENGTH.unpack(length)
                if not left:
                    break
                while left:
                    if not (chunk := inp.read(min(left, 1 << 20))):
                        return
                    f.write(chunk)
                    left -= len(chunk)
        if old:
            with contextlib.suppress(PermissionError):  # only root can
                os.chown(name, old.st_uid, old.st_gid)
        os.chmod(name, old.st_mode & 0o777 if old else 0o666 & ~umask)
        os.replace(name, target)
        tell("done")
    finally:
        Path(name).unlink(missing_ok=True)


def file(do: str, path: str) -> None:
    try:
        read_file(path) if do == "read" else write_file(path)
    except BrokenPipeError:
        os._exit(1)  # the client is gone; Python would complain that it cannot flush
    except OSError as e:
        tell(f"error {errno.errorcode.get(e.errno or 0, 'EIO')}")


# Processes


def start(base: Path, env: str, src: str, src_id: str, path: list[str], argv: list[str], label: str, mode: str) -> None:
    """Run Python with `argv` in a prepared environment, and stay to clean up after it.

    mode    "worker": say when it starts, or what is missing. "tty": it shares our terminal. "plain": neither.
    """
    e, s = base / "env" / env, base / "src" / src
    locks = [hold(s, fcntl.LOCK_SH), hold(e, fcntl.LOCK_SH)]
    for what, ok in ("src", locks[0] and is_current(s, src_id)), ("env", locks[1] and is_intact(e)):
        if not ok and mode == "worker":
            need(what)
        elif not ok:
            fail("another client changed or removed the files just now; try again")
    os.utime(s)
    os.utime(e)
    if mode == "worker":
        print(f"\n{MARK} ready {s}", flush=True)  # on a line of its own, whatever the user's .bashrc printed
    if not argv:
        return
    environ = {
        **os.environ,
        "FUNCAWAY_WORKER": f"{base}:{label}",
        "FUNCAWAY_PARENT": str(os.getpid()),
        "VIRTUAL_ENV": str(e / "venv"),
        "PATH": f"{e}/venv/bin:{os.environ.get('PATH', os.defpath)}",
        "PYTHONPATH": ":".join(str(s / p) for p in path),
    }
    p = subprocess.Popen(
        [str(e / "venv/bin/python"), *argv],
        cwd=s,
        env=environ,
        pass_fds=[fd for fd in locks if fd is not None],
        process_group=None if mode == "tty" else 0,  # a terminal talks to one group only: ours
    )
    if mode == "tty":
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # that is for the program to handle
    # Its children would keep the connection open and GPU memory in use. Look before collecting the exit status:
    # until then its process id, and so that of the group, is not used again.
    end = os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)
    if mode == "worker" or (mode == "plain" and end and end.si_code != os.CLD_EXITED):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
    code = p.wait()
    sys.exit(code if code >= 0 else 128 - code)


class Process(NamedTuple):
    pid: int
    group: int
    attached: bool  # ends with the client
    started: int
    label: str


def processes(base: Path) -> Iterator[Process]:
    """Everything that descends from a program we started, except what cleared its environment."""
    for d in Path("/proc").iterdir():
        if not d.name.isdecimal():
            continue
        try:
            environ = (d / "environ").read_bytes()
            if b"FUNCAWAY_WORKER=" not in environ:
                continue
            stat = (d / "stat").read_text().rpartition(")")[2].split()  # the name before it can contain anything
        except OSError:
            continue  # gone, or not ours
        variables = dict(v.split("=", 1) for v in os.fsdecode(environ).split("\0") if "=" in v)
        where, _, label = variables.get("FUNCAWAY_WORKER", "").partition(":")
        if where == str(base):
            parent, group, started = stat[1], int(stat[2]), int(stat[19])
            yield Process(int(d.name), group, parent == variables.get("FUNCAWAY_PARENT"), started, label)


def programs(base: Path) -> list[Process]:
    """One process for each group: the one we started, else the group's leader, else any."""
    groups: dict[int, Process] = {}
    for p in sorted(processes(base), key=lambda p: (not p.attached, p.pid != p.group, p.pid)):
        groups.setdefault(p.group, p)
    return sorted(groups.values())


def printable(label: str) -> str:
    """On one line, whatever a file is called."""
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in label)


def ps(base: Path) -> None:
    # Age against ourselves: in LXC, /proc/uptime counts from another moment.
    now = int(Path("/proc/self/stat").read_text().rpartition(")")[2].split()[19])
    for p in programs(base):
        with contextlib.suppress(OSError):
            memory = re.search(r"VmRSS:\s*(\d+)", Path(f"/proc/{p.pid}/status").read_text())
            t = (now - p.started) // os.sysconf("SC_CLK_TCK")
            age = f"{t // 3600}:{t // 60 % 60:02}:{t % 60:02}"
            detached = "" if p.attached else " (detached)"
            print(f"{p.pid}\t{age}\t{int(memory[1]) // 1024 if memory else 0}MB\t{printable(p.label)}{detached}")


def stop(base: Path, pids: list[int] | None, labels: list[str] | None, attached: bool) -> None:
    """Kill programs, with their children: those with these pids or labels, or all if both are None.
    `funcaway run` adds a token to the label."""
    for p in programs(base):
        label = re.sub(r" \[[0-9a-f]{8}\]\Z", "", p.label)
        chosen = pids is None and labels is None or p.pid in (pids or []) or {label, p.label} & {*(labels or [])}
        if chosen and (p.attached or not attached):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.group, signal.SIGKILL)
                print(f"stopped {p.pid} {printable(p.label)}")


def clean(base: Path) -> None:
    """Delete environments and sources that no process is using."""
    used = b""
    for d in Path("/proc").iterdir():
        with contextlib.suppress(OSError):
            environ = (d / "environ").read_bytes() if d.name.isdecimal() else b""
            if b"FUNCAWAY_WORKER=" in environ:
                used += environ
    (base / "src").mkdir(exist_ok=True)
    with (base / "src/.lock").open("w") as updating:
        fcntl.flock(updating, fcntl.LOCK_EX)
        for d in sorted([*base.glob("env/*"), *base.glob("src/*/")]):
            if os.fsencode(d) in used or (lock := hold(d, fcntl.LOCK_EX | fcntl.LOCK_NB)) is None:
                print(f"in use  {d.relative_to(base)}")
                continue
            shutil.rmtree(d)
            os.close(lock)
            print(f"removed {d.relative_to(base)}")


def main() -> None:
    base, uv, request = Path(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
    do = request.pop("do")
    try:
        if do == "start":
            start(base, **request)
        elif do in ("read", "write"):
            file(do, **request)
        elif do == "sources":
            update_sources(base / "src" / request["src"], request["src_id"])
        elif do == "build":
            build(base / "env" / request.pop("env"), uv, **request)
        else:
            {"ps": ps, "stop": stop, "clean": clean}[do](base, **request)
    except OSError as e:  # a full disk, for example
        fail(str(e))


if __name__ == "__main__":
    main()
