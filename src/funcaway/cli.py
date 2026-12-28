from __future__ import annotations

import argparse
import contextlib
import importlib
import importlib.util
import os
import shutil
import signal
import subprocess
import sys
import uuid
from dataclasses import replace
from pathlib import Path

from . import api, server
from .connection import OWN_GROUP, Connection, parse, ssh
from .project import bundle, script_block

HOST = "user@host, a name from ~/.ssh/config, docker:container or podman:container"


def _bundle(a):
    if a.module:
        return bundle(None, modules=(a.target,), deps=a.deps, groups=a.group, include=a.include, python=a.python)
    file = Path(a.target)
    if not file.is_file():
        sys.exit(f"funcaway: no such file: {file} (use -m for a module)")
    return bundle(file, deps=a.deps, groups=a.group, include=a.include, python=a.python)


def _setup(a) -> None:
    """Prepare every server that the @remote decorators in a script name, as calling its functions would."""
    file = Path(a.target).resolve()
    if not a.module:
        if not file.is_file():
            sys.exit(f"funcaway: no such file: {a.target} (use -m for a module)")
        # Importing the script takes its own packages: go on in the environment `uv run` would give it.
        if script_block(file) is not None and "FUNCAWAY_SETUP" not in os.environ and shutil.which("uv"):
            subprocess.run(["uv", "sync", "-q", "--script", file], check=True)
            find = ["uv", "python", "find", "--script", file]
            python = subprocess.run(find, check=True, capture_output=True, text=True).stdout.strip()
            command = [python, "-m", "funcaway", "setup", str(file)]
            sys.exit(subprocess.run(command, env={**os.environ, "FUNCAWAY_SETUP": "1"}).returncode)
    found = api._targets = []
    sys.argv = [a.target]
    try:
        if a.module:
            sys.path[:0] = [os.getcwd()]
            file = Path(importlib.import_module(a.target).__file__ or "")
        else:
            sys.path[:0] = [str(file.parent)]
            spec = importlib.util.spec_from_file_location("_funcaway_setup", file)
            assert spec and spec.loader
            module = sys.modules["_funcaway_setup"] = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
    except SystemExit as e:
        sys.exit(f"funcaway: {a.target} exits when imported ({e}); put its main code under __name__ == '__main__'")
    finally:
        api._targets = None
    if not found:
        sys.exit(f"funcaway: nothing in {a.target} uses @remote; name a host to prepare it for `funcaway run`")
    if any(t.connection is None for t in found):
        server.log("skipping functions whose @remote names no host")
    for t in {t.key: t for t in found if t.connection is not None}.values():
        server.prepare(t.connection, t.bundle(file))
        server.log(f"{t.connection.name}: ready")


def _run(c: Connection, a) -> int:
    b = _bundle(a)
    server.prepare(c, b)
    argv = ["-u", *(["-m", a.target] if a.module else [f"./{b.file}"]), *a.args]
    label = f"{b.label} [{uuid.uuid4().hex[:8]}]"
    # With a terminal, the server's own terminal handles Ctrl-C. Without one nothing would tell the
    # program that we are gone, so stop it by hand.
    tty = sys.stdin.isatty() and sys.stdout.isatty()
    script = server.start(c, b, argv, label, "tty" if tty else "plain")
    for name in ("SIGTERM", "SIGHUP"):  # Windows has no SIGHUP
        if s := getattr(signal, name, None):
            signal.signal(s, lambda n, _: sys.exit(128 + n))
    # Without a terminal, Ctrl-C must not end the connection before we have found the program.
    p = subprocess.Popen(c.argv(script, tty), start_new_session=not tty, creationflags=0 if tty else OWN_GROUP)
    try:
        while sys.platform == "win32" and p.poll() is None:  # there Ctrl-C does not end a wait
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(0.2)
        return p.wait()
    except BaseException as e:
        server.stop(c, labels=[label], attached=True)  # not the daemons it may have started
        p.kill()
        if isinstance(e, KeyboardInterrupt):
            return 130
        raise


def main() -> None:
    p = argparse.ArgumentParser(
        prog="funcaway", description="Run Python on a machine you can reach over SSH, or in a container."
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def command(name, help):
        s = sub.add_parser(name, help=help)
        s.add_argument("-i", dest="identity", help="ssh key")
        s.add_argument("-p", dest="port", type=int, help="ssh port of the host; for a container, of --via")
        s.add_argument("--via", metavar="HOST", help="a server to go through; for a container, the one it runs on")
        s.add_argument("--tmp", default="/tmp", help="directory on the server for environments (default: /tmp)")
        s.add_argument("--uv", help='uv on the server: a path, or "bundled"')
        return s

    for name, help in (("run", "run a script or module"), ("setup", "build environments ahead of time")):
        s = command(name, help)
        s.add_argument("--with", dest="deps", action="append", default=[], metavar="PKG", help="extra package")
        s.add_argument("--group", action="append", default=[], help="dependency group from pyproject.toml")
        s.add_argument("--include", action="append", default=[], metavar="GLOB", help="more files to send")
        s.add_argument("--python", help="Python version")
        s.add_argument("-m", dest="module", action="store_true", help="target is a module name")
        if name == "setup":
            s.add_argument("host", nargs="?", help=HOST + "; without one, do what the @remote decorators say")
        else:
            s.add_argument("host", help=HOST)
        s.add_argument("target", help="script or module")
        if name == "run":
            s.add_argument("args", nargs=argparse.REMAINDER)
    command("ps", "list running processes").add_argument("host", help=HOST)
    s = command("stop", "kill processes by pid or script")
    s.add_argument("host", help=HOST)
    s.add_argument("target", nargs="*", help="pid, script or module")
    s.add_argument("--all", action="store_true")
    command("clean", "delete environments and sources not in use").add_argument("host", help=HOST)

    a = p.parse_args()
    if a.host is None:
        if any((a.identity, a.port, a.via, a.uv, a.tmp != "/tmp", a.deps, a.group, a.include, a.python)):
            p.error("setup: options need a host; without one the @remote decorators decide")
        try:
            return _setup(a)
        except (ConnectionError, ValueError, FileNotFoundError, RuntimeError, subprocess.CalledProcessError) as e:
            sys.exit(f"funcaway: {e}")
    c = replace(parse(a.host), tmp=a.tmp, uv=a.uv)
    via = parse(a.via) if a.via else None
    if isinstance(c, ssh):
        c = replace(c, port=a.port, identity=a.identity)
        if isinstance(via, ssh):
            via = replace(via, identity=a.identity)  # often the same; otherwise ssh goes on to its usual keys
    elif isinstance(via, ssh):
        via = replace(via, port=a.port, identity=a.identity)
    elif a.port or a.identity:
        p.error("-i and -p are for ssh only")
    if via:
        try:
            c = replace(c, via=via)
        except TypeError as e:
            p.error(str(e))
    try:
        if a.cmd == "run":
            sys.exit(_run(c, a))
        elif a.cmd == "setup":
            server.prepare(c, _bundle(a))
        elif a.cmd == "ps":
            print(server.ps(c), end="")
        elif a.cmd == "stop":
            if bool(a.target) == a.all:
                p.error("stop: give a script, a pid or --all")
            pids = [int(t) for t in a.target if t.isdecimal()]
            labels = [n for t in a.target if not t.isdecimal() for n in (str(Path(t).resolve()), t)]
            print((server.stop(c) if a.all else server.stop(c, pids, labels)) or "nothing to stop\n", end="")
        else:
            print(server.clean(c), end="")
    except (ConnectionError, ValueError, FileNotFoundError, RuntimeError) as e:
        sys.exit(f"funcaway: {e}")
