"""Over SSH: to a container started by conftest.py, or to FUNCAWAY_TEST_HOST=user@host [FUNCAWAY_TEST_IDENTITY=key]."""

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

HOST, KEY = os.environ.get("FUNCAWAY_TEST_HOST", ""), os.environ.get("FUNCAWAY_TEST_IDENTITY")
pytestmark = [
    pytest.mark.skipif(not HOST, reason="needs podman, docker or FUNCAWAY_TEST_HOST"),
    pytest.mark.usefixtures("server"),
]
OPT = ["-i", KEY] if KEY else []


def cli(cmd, *args, cwd=None, **k):
    return subprocess.run([sys.executable, "-m", "funcaway", cmd, *args], cwd=cwd, capture_output=True, text=True, **k)


@pytest.fixture(scope="module")
def tmp(server):
    """A directory on the server of our own, so that cleaning touches nothing else."""
    from funcaway import ssh

    c, d = ssh(HOST, identity=KEY), f"/tmp/funcaway-test-{uuid.uuid4().hex[:8]}"
    c.run(f"mkdir -m 700 {d}")
    yield [*OPT, "--tmp", d], d
    c.run(f"rm -rf {d}")


def test_functions():
    p = subprocess.run([sys.executable, Path(__file__).with_name("app.py")], capture_output=True, text=True)
    assert p.returncode == 0 and p.stdout.endswith("OK\n"), p.stdout + p.stderr


def test_locked_project(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\ndependencies = ["funcaway"]\n'
        '[dependency-groups]\ngpu = ["six==1.16.0"]\n'
        f'[tool.uv.sources]\nfuncaway = {{ path = "{Path(__file__).parents[1]}", editable = true }}\n'
    )
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "src/app/__init__.py").write_text("")
    (tmp_path / "src/app/job.py").write_text(
        "from funcaway import remote, ssh\n"
        f"@remote(ssh({HOST!r}, identity={KEY!r}), groups=['gpu'])\n"
        "def f():\n    import six\n    return six.__version__\n"
    )
    (tmp_path / "main.py").write_text("import sys; sys.path.insert(0, 'src')\nfrom app.job import f\nprint(f())\n")
    subprocess.run(["uv", "lock", "-q"], cwd=tmp_path, check=True)
    p = subprocess.run([sys.executable, "main.py"], cwd=tmp_path, capture_output=True, text=True)
    assert p.stdout == "1.16.0\n", p.stderr


def test_run(tmp, tmp_path):
    (tmp_path / "s.py").write_text("import sys, six; print(sys.argv[1:], sys.stdin.read(), __name__); sys.exit(7)")
    p = cli("run", *tmp[0], "--with", "six", HOST, "s.py", "a b", "--x", cwd=tmp_path, input="in")
    assert (p.returncode, p.stdout) == (7, "['a b', '--x'] in __main__\n"), p.stderr
    p = cli("run", *tmp[0], "-m", HOST, "json.tool", cwd=tmp_path, input="[1]")
    assert p.returncode == 0 and "1" in p.stdout, p.stderr


def test_bundled_uv(tmp, tmp_path):
    (tmp_path / "u.py").write_text("print('hi')")
    p = cli("run", *tmp[0], "--tmp", tmp[1] + "/fresh", "--uv", "bundled", HOST, "u.py", cwd=tmp_path)
    assert p.stdout == "hi\n" and "sending uv" in p.stderr, p.stderr


def test_ps_clean_stop_and_repair(tmp, tmp_path):
    from funcaway import ssh

    (tmp_path / "z.py").write_text("import six, time; print('up', flush=True); time.sleep(60)")
    args = [*tmp[0], "--with", "six", HOST, "z.py"]
    cmd = [sys.executable, "-m", "funcaway", "run", *args]
    p = subprocess.Popen(cmd, cwd=tmp_path, stdout=subprocess.PIPE, text=True)
    assert p.stdout and p.stdout.readline() == "up\n"
    assert "z.py" in cli("ps", *tmp[0], HOST).stdout
    out = cli("clean", *tmp[0], HOST).stdout
    assert out.count("in use") == 2, out
    pid = next(line.split()[0] for line in cli("ps", *tmp[0], HOST).stdout.splitlines() if "z.py" in line)
    assert "stopped" in cli("stop", *tmp[0], HOST, pid).stdout
    assert p.wait(10) != 0

    # a file deleted by a /tmp cleaner is noticed
    ssh(HOST, identity=KEY).run(f"rm {tmp[1]}/funcaway-*/env/*/venv/lib/python*/site-packages/six.py")
    p = subprocess.Popen(cmd, cwd=tmp_path, stdout=subprocess.PIPE, text=True)
    assert p.stdout and p.stdout.readline() == "up\n"
    p.send_signal(signal.SIGTERM)  # killing the client stops the program too
    p.wait(20)
    time.sleep(0.5)
    assert "z.py" not in cli("ps", *tmp[0], HOST).stdout


def test_concurrent_setup(tmp, tmp_path):
    (tmp_path / "c.py").write_text("import idna; print('ok')")
    cmd = [sys.executable, "-m", "funcaway", "run", *tmp[0], "--with", "idna", HOST, "c.py"]
    ps = [
        subprocess.Popen(cmd, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)
    ]
    for p in ps:
        out, err = p.communicate(timeout=60)
        assert out == "ok\n", err


def test_unreachable():
    p = cli("ps", "-p", "1", HOST)
    assert p.returncode == 1 and "Traceback" not in p.stderr


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGKILL])
def test_worker_dies_with_the_client(tmp_path, sig):
    f = tmp_path / f"slow{sig}.py"
    f.write_text(
        "import subprocess, sys\nfrom funcaway import remote, ssh\n"
        f"@remote(ssh({HOST!r}, identity={KEY!r}))\n"
        "def slow():\n    print('started', file=sys.stderr, flush=True)\n    subprocess.run(['sleep', '61.25'])\n"
        "if __name__ == '__main__':\n    slow()\n"
    )
    p = subprocess.Popen([sys.executable, f], stderr=subprocess.PIPE, text=True)
    assert p.stderr
    while "started" not in p.stderr.readline():
        assert p.poll() is None
    p.send_signal(sig)
    p.wait(10)
    time.sleep(1)
    from funcaway import ssh

    assert f.name not in cli("ps", *OPT, HOST).stdout
    assert ssh(HOST, identity=KEY).run("pgrep -x sleep -a || true").count("61.25") == 0  # children too


NASTY = [
    "$(touch /tmp/funcaway-pwned)",
    "`touch /tmp/funcaway-pwned`",
    "a'b\"c",
    "\\'",
    "; touch /tmp/funcaway-pwned #",
    "$HOME",
    "*",
    "",
    "a\nb",
    "日本 語",
    "!!",
]


def test_nothing_is_interpreted_by_a_shell(tmp, tmp_path):
    from funcaway import ssh

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\n')
    d = tmp_path / "x$(touch ${HOME%%home*}tmp${HOME%%home*}funcaway-pwned)`id`'\" $HOME"
    d.mkdir(parents=True)
    (d / "helper.py").write_text("")
    (d / "it's $(id).py").write_text("import helper, json, sys; print(json.dumps(sys.argv[1:]))")
    p = cli("run", *tmp[0], HOST, str(d / "it's $(id).py"), *NASTY)
    assert p.returncode == 0 and json.loads(p.stdout) == NASTY, p.stderr
    assert ssh(HOST, identity=KEY).run("ls /tmp/funcaway-pwned 2>/dev/null || true") == ""


def test_relative_import_without_init(tmp_path):
    (tmp_path / "app/hoge").mkdir(parents=True)
    (tmp_path / "app/hoge/fuga.py").write_text("def hoge(): return 'ok'")
    (tmp_path / "app/main.py").write_text(
        "from funcaway import remote, ssh\nfrom .hoge import fuga\n"
        f"@remote(ssh({HOST!r}, identity={KEY!r}))\ndef fun(): return fuga.hoge()\n"
        "if __name__ == '__main__': print(fun())\n"
    )
    for args in (["-m", "app.main"], ["-c", "from app.main import fun; print(fun())"]):
        p = subprocess.run([sys.executable, *args], cwd=tmp_path, capture_output=True, text=True)
        assert p.stdout == "ok\n", p.stderr


def run_py(f, *args):
    p = subprocess.run([sys.executable, f, *args], capture_output=True, text=True, timeout=50)
    assert p.returncode == 0, p.stderr
    return p


def test_outer_decorators_run_only_here(tmp_path):
    (tmp_path / "outer.py").write_text(
        "import functools, platform, sys\nfrom funcaway import remote, ssh\n"
        "def trace(f):\n    @functools.wraps(f)\n    def w(*a):\n"
        "        print('traced', platform.node(), file=sys.stderr)\n"
        "        return f(*a)\n    return w\n"
        f"@trace\n@remote(ssh({HOST!r}, identity={KEY!r}))\ndef one(): return 1\n"
        "if __name__ == '__main__': print(one())\n"
    )
    p = run_py(tmp_path / "outer.py")
    assert p.stdout == "1\n" and p.stderr.count("traced") == 1, p.stderr


TEMPD = """import functools, os, sys, dataclasses
from tempd import tempd
from funcaway import remote, ssh
@dataclasses.dataclass
class Box: pid: int
@functools.cache
def model(): return Box(os.getpid())
%s
def ask(b: Box): assert type(b) is Box; return model()
if __name__ == "__main__":
    r = ask(Box(0)); assert type(r) is Box; print(r.pid)
"""


def test_tempd_below_keeps_it_on_the_server(tmp, tmp_path):
    f = tmp_path / "below.py"
    f.write_text(TEMPD % f"@remote(ssh({HOST!r}, identity={KEY!r}, tmp={tmp[1]!r}), deps=['tempd'])\n@tempd(idle=40)")
    first = run_py(f).stdout
    assert run_py(f).stdout == first  # another client, same process
    ps = cli("ps", *tmp[0], HOST).stdout
    assert f"{first.strip()}\t" in ps and "(detached)" in ps
    assert cli("clean", *tmp[0], HOST).stdout.count("in use") >= 2
    assert run_py(f).stdout == first
    f.write_text(f.read_text() + "# edited\n")
    second = run_py(f).stdout
    assert second != first
    time.sleep(1)
    ps = cli("ps", *tmp[0], HOST).stdout  # the old one made room
    assert first.strip() not in ps and second.strip() in ps
    assert "stopped" in cli("stop", *tmp[0], HOST, second.strip()).stdout
    assert "below.py" not in cli("ps", *tmp[0], HOST).stdout


def test_tempd_above_keeps_it_here(tmp_path):
    from tempd.cli import main as tempd_cli

    f = tmp_path / "above.py"
    f.write_text(TEMPD % f"@tempd(idle=30)\n@remote(ssh({HOST!r}, identity={KEY!r}), deps=['tempd'])")
    try:
        assert run_py(f).stdout == run_py(f).stdout
    finally:
        tempd_cli(["stop", str(f)])
    time.sleep(1)
    assert "above.py" not in cli("ps", *OPT, HOST).stdout


def test_edit_updates_files_in_place(tmp_path):
    f = tmp_path / "ed.py"
    code = (
        "import os{0}\nfrom funcaway import remote, ssh\n"
        f"@remote(ssh({HOST!r}, identity={KEY!r}))\n"
        "def f(): return {1!r}, os.path.exists('gone.py'), os.stat('keep.py').st_mtime_ns\n"
        "import keep\nif __name__ == '__main__': print(f())\n"
    )
    (tmp_path / "gone.py").write_text("")
    (tmp_path / "keep.py").write_text("")
    f.write_text(code.replace("{0}", ", gone").replace("{1!r}", "'aa'"))
    a = eval(run_py(f).stdout)
    f.write_text(code.replace("{0}", "      ").replace("{1!r}", "'bb'"))  # same size: must not hit an old .pyc
    b = eval(run_py(f).stdout)
    assert a[:2] == ("aa", True) and b[:2] == ("bb", False) and a[2] == b[2]


def test_stop_by_script_and_from_python(tmp, tmp_path):
    deco = f"@remote(ssh({HOST!r}, identity={KEY!r}, tmp={tmp[1]!r}), deps=['tempd'])\n@tempd(idle=40)"
    a, b = tmp_path / "it's a [x].py", tmp_path / "it's a.py"
    for f in (a, b):
        # plain values: tempd cannot pass a script's own classes when its file name is not importable
        f.write_text(
            (TEMPD % deco)
            .replace("Box(os.getpid())", "os.getpid()")
            .replace("Box(0)", "0")
            .replace("assert type(b) is Box; ", "")
            .replace("assert type(r) is Box; print(r.pid)", "print(r)")
        )
        run_py(f)
    out = cli("stop", *tmp[0], HOST, b.name, cwd=tmp_path).stdout
    assert out.count("stopped") == 1 and "it's a.py" in out
    ps = cli("ps", *tmp[0], HOST).stdout
    assert "it's a [x].py" in ps and "it's a.py" not in ps
    assert cli("stop", *tmp[0], HOST, b.name, cwd=tmp_path).stdout == "nothing to stop\n"
    a.write_text(
        a.read_text() + "    p = r; assert ask.stop() and not ask.stop(); assert ask(0) != p; assert ask.stop()\n"
    )
    run_py(a)
    assert "it's a" not in cli("ps", *tmp[0], HOST).stdout


@pytest.mark.parametrize("kind", ["script", "locked script", "project", "locked project"])
def test_local_packages(tmp_path, kind):
    from test_project import PKG, local_packages

    f = local_packages(tmp_path)
    code = (
        f"import sys; sys.path.insert(0, {str(Path(__file__).parents[1] / 'src')!r})\n"
        f"from funcaway import remote, ssh\n@remote(ssh({HOST!r}, identity={KEY!r}))\n"
        "def f():\n    import one, two, six\n    return one.V + two.V\nif __name__ == '__main__': print(f())\n"
    )
    if "script" in kind:
        f.write_text(f.read_text() + code)
        lock = ["--script", f.name]
    else:
        f.write_text(code)
        (f.parent / "pyproject.toml").write_text(
            PKG.format("app", '"one"') + '[tool.uv.sources]\none = { path = "../tmp/one" }\n'
        )
        lock = []
    if "locked" in kind:
        subprocess.run(["uv", "lock", "-q", *lock], cwd=f.parent, check=True)
    assert run_py(f).stdout == "2\n"
    (tmp_path / "tmp/two/src/two/__init__.py").write_text("V = 5\n")
    assert run_py(f).stdout == "6\n"


def test_version_mismatch_is_explained(tmp_path):
    (tmp_path / "v.py").write_text(
        "# /// script\n# requires-python = '>=3.12,<3.13'\n# dependencies = ['funcaway']\n# ///\n"
        "import time\ntry: import numpy as np\nexcept ImportError: np = None\n"
        "from funcaway import RemoteError, remote, ssh\n"
        f"box = ssh({HOST!r}, identity={KEY!r})\n"
        "@remote(box, deps=['numpy==2.3.5'])\ndef new(n=0):\n    time.sleep(n)\n    return np.arange(3)\n"
        "@remote(box, deps=['numpy==2.3.5'])\ndef items(): yield np.arange(3)\n"
        "@remote(box)\ndef none(a): return 1\n"
        "def error(f):\n    try: f()\n    except RemoteError as e: return str(e)\n"
        "    raise AssertionError('no error')\n"
        "if __name__ == '__main__':\n"
        "    old, both = np.__version__, 'numpy: 1.26.4 here, 2.3.5 on the server'\n"
        "    first = new.submit()\n    busy = new.submit(4)\n    t = time.time()\n"
        "    assert both in error(first.result) and time.time() - t < 3\n"  # though the worker is busy
        "    assert both in error(busy.result) and both in error(new) and both in error(lambda: list(items()))\n"
        "    e = error(lambda: none(np.arange(3)))\n"
        "    assert 'arguments' in e and 'numpy: 1.26.4 here, not installed on the server' in e, e\n"
        "    print(error(new))\n"
    )
    repo = Path(__file__).parents[1]
    cmd = [
        "uv",
        "run",
        "-q",
        "--no-project",
        "--python",
        "3.12",
        "--with",
        "numpy==1.26.4",
        "--with-editable",
        str(repo),
    ]
    # `python v.py`, so that uv does not see the script's own metadata
    p = subprocess.run([*cmd, "python", "v.py"], cwd=tmp_path, capture_output=True, text=True, timeout=90)
    assert p.returncode == 0, p.stderr


@pytest.mark.parametrize("kind", ["script", "project", "module"])
def test_setup_reads_the_decorators(tmp, tmp_path, kind):
    """Afterwards a call finds everything in place."""
    box = f"ssh({HOST!r}, identity={KEY!r}, tmp={f'{tmp[1]}/{kind}'!r})"
    code = (
        f"from funcaway import remote, ssh\nbox = {box}\n"
        "@remote(box, OPTION)\ndef f():\n    import six\n    return six.__version__\n"
        "@remote(box, OPTION)\ndef g(): return 1\n"
        "@remote(box)\ndef plain(): return 2\n"
        "if __name__ == '__main__': print(f(), g(), plain())\n"
    )
    if kind == "script":
        f = tmp_path / "a.py"
        root = Path(__file__).parents[1]
        f.write_text(
            "# /// script\n# requires-python = '>=3.12,<3.13'\n# dependencies = ['funcaway', 'idna']\n"
            f"# [tool.uv.sources]\n# funcaway = {{ path = '{root}', editable = true }}\n# ///\n"
            "import idna\n" + code.replace("OPTION", "deps=['six==1.16.0']")
        )
        target, run = [str(f)], ["uv", "run", "-q", "--script", str(f)]
    else:
        write = {"pyproject.toml": '[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\n'}
        write["pyproject.toml"] += '[dependency-groups]\ngpu = ["six==1.16.0"]\n'
        write |= {"app/__init__.py": "", "app/x.py": "", "app/job.py": code.replace("OPTION", "groups=['gpu']")}
        (tmp_path / "app").mkdir()
        for name, text in write.items():
            (tmp_path / name).write_text(text)
        target, run = ["app/job.py"], [sys.executable, "app/job.py"]
        if kind == "module":
            (tmp_path / "app/job.py").write_text("from . import x\n" + write["app/job.py"])
            target, run = ["-m", "app.job"], [sys.executable, "-m", "app.job"]
    p = cli("setup", *target, cwd=tmp_path)
    assert p.returncode == 0 and p.stderr.count("building") == 2, p.stderr
    p = subprocess.run(run, cwd=tmp_path, capture_output=True, text=True)
    assert p.stdout == "1.16.0 1 2\n" and "ready in" not in p.stderr, p.stderr


def test_setup_explains(tmp_path):
    (tmp_path / "a.py").write_text("")
    assert "uses @remote" in cli("setup", "a.py", cwd=tmp_path).stderr
    assert "need a host" in cli("setup", "--with", "six", "a.py", cwd=tmp_path).stderr
    (tmp_path / "a.py").write_text("raise SystemExit(3)")
    assert "exits when imported" in cli("setup", "a.py", cwd=tmp_path).stderr


def test_setup_skips_functions_without_a_host(tmp_path):
    (tmp_path / "a.py").write_text("from funcaway import remote\n@remote\ndef f(): pass\n")
    p = cli("setup", "a.py", cwd=tmp_path)
    assert p.returncode == 0 and "names no host" in p.stderr, p.stderr


def test_host_chosen_at_the_call(tmp_path):
    f = tmp_path / "on.py"
    f.write_text(f"""
import os
from funcaway import remote, ssh
box = ssh({HOST!r}, identity={KEY!r})
@remote
def bare(): return "FUNCAWAY_WORKER" in os.environ, os.getpid()
@remote()
def pid(): return bare()[1]  # on the server it just runs, and so does what on() returns
@remote(env={{"FLAG": "on"}})
def flag(): return os.environ["FLAG"], pid.on("elsewhere")() == os.getpid()
@remote("no-such-host.invalid")
def count(n): yield from range(n)

class C:
    def __init__(self, a): self.a = a
    @remote
    def plus(self, x): return self.a + x, "FUNCAWAY_WORKER" in os.environ
    @remote(box)
    def later(self, x): return self.a * x

if __name__ == "__main__":
    there, first = bare.on(box)()
    assert there and first != os.getpid()
    assert pid.on(box)() == pid.on(box).submit().result() == first  # one worker
    assert flag.on(box)() == ("on", True)
    assert list(count.on(box)(3)) == [0, 1, 2]
    assert bare.local() == (False, os.getpid())
    for f in bare, bare.submit, bare.stop:
        try:
            f()
        except TypeError as e:
            assert "bare.on(host)" in str(e)
        else:
            raise AssertionError(f)
    c = C(5)
    assert c.plus.on(box)(1) == c.plus.on(box).submit(1).result() == (6, True)
    assert c.plus.local(1) == (6, False) and C.plus.on(box)(c, 2) == (7, True)
    assert c.later(3) == c.later.submit(3).result() == 15
    assert bare.on(box).stop() and pid.on(box)() != first
    print("OK")
""")
    assert run_py(f).stdout == "OK\n"


def test_isolated_function(tmp_path):
    f = tmp_path / "iso.py"
    f.write_text(f"""# /// script
# dependencies = ["six==1.16.0"]
# ///
from funcaway import remote, ssh
SECRET = "hunter" + "2"
box = ssh({HOST!r}, identity={KEY!r})

@remote(isolated=True)
def look(a: SECRET = 1):
    import importlib.util, pathlib
    global calls
    try: calls += 1
    except NameError: calls = 1
    files = [p for p in pathlib.Path(__file__).parent.rglob("*.py") if ".funcaway" not in p.parts]
    clean = "hun" + "ter" not in files[0].read_text()
    return calls, a, len(files), clean, importlib.util.find_spec("six") is None

@remote(box, isolated=True, deps=["six==1.17.0"])
def six():
    import six
    return six.__version__

@remote(box, isolated=True)
def fail(): raise ValueError("no")

@remote(box, isolated=True)
def count(n): yield from range(n)

if __name__ == "__main__":
    assert look.on(box)() == (1, 1, 1, True, True)
    assert look.on(box)(a=2)[:2] == (2, 2)
    assert six() == "1.17.0"
    try: fail()
    except ValueError as e:
        line = fail.__wrapped__.__code__.co_firstlineno + 1
        assert __file__ in str(e.__cause__) and f"line {{line}}," in str(e.__cause__), e.__cause__
    assert list(count(3)) == [0, 1, 2]
    print("OK")
""")
    assert run_py(f).stdout == "OK\n"


@pytest.mark.parametrize("options", ["", ", isolated=True"])
def test_context_manager(tmp_path, options):
    f = tmp_path / "with.py"
    f.write_text(f"""
import asyncio, os, time
from contextlib import contextmanager
from funcaway import remote, ssh
box = ssh({HOST!r}, identity={KEY!r})
base = f"/tmp/funcaway-with-{{os.getpid()}}-"

@remote(box{options})
@contextmanager
def serve(path, slow=0.0, bad=""):
    import os, time
    time.sleep(slow)
    if bad == "start": raise ValueError("start")
    open(path, "w").close()
    try:
        yield os.getpid(), 80
        if bad == "twice": yield
    finally:
        time.sleep(0.3)
        os.unlink(path)
        if bad == "end": raise ValueError("end")

@remote(box)
def exists(path): return os.path.exists(path)

def raises(kind, text, f):
    try: f()
    except kind as e: assert text in str(e), e
    else: raise AssertionError(text)

def use(*a, error=None):
    with serve(*a) as (pid, port):
        assert pid != os.getpid() and port == 80 and exists(a[0])
        if error: raise error

async def main():
    exists("")  # connected
    ticks = 0
    async def tick():
        nonlocal ticks
        while True: await asyncio.sleep(0.05); ticks += 1
    t = asyncio.create_task(tick())
    async with serve(base + "a", 0.5) as (pid, port):
        assert ticks >= 5 and exists(base + "a")
        ticks = 0
    assert ticks >= 3 and not exists(base + "a")
    try:
        async with serve(base + "b"): raise KeyError("mine")
    except KeyError: assert not exists(base + "b")
    else: raise AssertionError
    # cancelled while it starts: it gets closed once it has started
    try: await asyncio.wait_for(serve(base + "c", 1.0).__aenter__(), 0.3)
    except TimeoutError: pass
    else: raise AssertionError
    t.cancel()
    await asyncio.sleep(2)
    assert not exists(base + "c")

if __name__ == "__main__":
    x = base + "x"
    use(x)
    assert not exists(x)
    raises(KeyError, "mine", lambda: use(x, error=KeyError("mine")))
    assert not exists(x)
    raises(ValueError, "start", lambda: use(x, 0, "start"))
    raises(ValueError, "end", lambda: use(x, 0, "end"))
    raises(RuntimeError, "didn't stop", lambda: use(x, 0, "twice"))
    assert not exists(x)
    c = serve(x)
    with c: pass
    raises(RuntimeError, "only once", c.__enter__)
    asyncio.run(main())
    # the worker is gone: what happened in the block matters more
    def lost():
        with serve(x): serve.stop(); raise KeyError("mine")
    raises(KeyError, "mine", lost)
    print("OK")
""")
    assert run_py(f).stdout == "OK\n"


def test_async_context_manager(tmp_path):
    f = tmp_path / "awith.py"
    f.write_text(f"""
import asyncio, os, socket
from contextlib import asynccontextmanager, contextmanager
from funcaway import remote, ssh
box = ssh({HOST!r}, identity={KEY!r})
path = f"/tmp/funcaway-awith-{{os.getpid()}}"

@remote(box, isolated=True)
@asynccontextmanager
async def serve(path, slow=0.0):
    import asyncio, os
    async def hello(r, w):
        w.write(b"hello"); await w.drain(); w.close()
    server = await asyncio.start_server(hello, "127.0.0.1", 0)
    open(path, "w").close()
    try: yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await asyncio.sleep(slow)
        os.unlink(path)

@remote(box)
def ask(port):
    with socket.create_connection(("127.0.0.1", port), 5) as s: return s.recv(9)
@remote(box)
def exists(path): return os.path.exists(path)

@remote(box)
@contextmanager
def nested():
    yield 1
@remote(box)
@asynccontextmanager
async def inner(): yield 42
@remote(box)
@asynccontextmanager
async def outer():
    with inner() as x: yield x + 1
@remote(box)
def there():  # on the server it is a context manager of either kind too
    async def main():
        async with nested() as x: return x
    return asyncio.run(main())

class C:
    def __init__(self, a): self.a = a
    @remote
    @contextmanager
    def held(self, x): yield self.a - x

async def main():
    async with serve(path) as port:
        assert await asyncio.to_thread(ask, port) == b"hello" and exists(path)
    assert not exists(path)
    # cancelled while it cleans up: that still finishes first
    async def use():
        async with serve(path, 0.7): leaving.set()
    leaving = asyncio.Event()
    t = asyncio.create_task(use())
    await leaving.wait()
    await asyncio.sleep(0.1)
    t.cancel()
    try: await t
    except asyncio.CancelledError: pass
    else: raise AssertionError
    assert not exists(path)

if __name__ == "__main__":
    with serve(path) as port: assert ask(port) == b"hello"
    assert not exists(path)
    asyncio.run(main())
    assert there() == 1
    with outer() as x: assert x == 43
    with C(5).held.on(box)(2) as x: assert x == 3
    print("OK")
""")
    assert run_py(f).stdout == "OK\n"


def remote_script(path, body, options=""):
    path.write_text(
        "import gc, os, signal, subprocess, sys, time\nfrom funcaway import api, remote, ssh, wire\n"
        f"there = remote(ssh({HOST!r}, identity={KEY!r}){options})\n{body}"
    )
    return path


def test_many_clients_at_once(tmp, tmp_path):
    (tmp_path / "data").mkdir()
    for i in range(300):
        (tmp_path / f"data/{i}").write_text(str(i))
    (tmp_path / "m.py").write_text("print('ran')")
    args = [
        sys.executable,
        "-m",
        "funcaway",
        "run",
        *tmp[0],
        "--include",
        "data/*",
        "--with",
        "iniconfig",
        HOST,
        "m.py",
    ]
    ps = []
    for _ in range(6):
        ps.append(subprocess.Popen(args, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        time.sleep(0.1)
    for p in ps:
        out, err = p.communicate(timeout=60)
        assert out == "ran\n" and p.returncode == 0, err


def test_killed_worker_takes_its_children_along(tmp_path):
    f = remote_script(
        tmp_path / "killed.py",
        "@there\ndef f():\n    subprocess.Popen(['sleep', '71.5'])\n    if not os.fork(): time.sleep(71)\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
        "if __name__ == '__main__':\n    try: f()\n    except ConnectionError: print('gone')\n",
    )
    assert run_py(f).stdout == "gone\n"
    assert ssh_run("pgrep -x sleep -a || true").count("71.5") == 0
    assert "killed.py" not in cli("ps", *OPT, HOST).stdout


def ssh_run(script, data=b""):
    from funcaway import ssh

    return ssh(HOST, identity=KEY).run(script, data)


def test_streams_are_closed_safely(tmp_path):
    f = remote_script(
        tmp_path / "streams.py",
        """open_streams = set()
@there
def count(kind):
    open_streams.add(kind)
    try:
        yield 1
        yield (lambda: 0) if kind == "bad" else 2
        yield 3
    finally: open_streams.discard(kind)
@there
def still_open(): return sorted(open_streams)
if __name__ == "__main__":
    g = count("bad"); next(g)
    try: next(g)
    except Exception as e: assert "lambda" in str(e), e
    else: raise AssertionError
    del g, e if "e" in dir() else g
    assert still_open() == []
    # a forked child that ends inside the loop must not close its parent's stream
    g = count("fork"); next(g)
    if not (pid := os.fork()):
        g.close(); os._exit(0)
    os.waitpid(pid, 0)
    assert still_open() == ["fork"] and next(g) == 2
    del g
    # the garbage collector may close a stream while this thread is sending something
    send = wire.send
    def collecting(*a):
        gc.collect(); send(*a)
    for _ in range(3):
        g = count("gc"); next(g)
        cycle = [g]; cycle.append(cycle); del g, cycle
        wire.send = collecting; still_open(); wire.send = send
    assert still_open() == []
    # Ctrl-C halfway through a frame
    def interrupted(f, *a):
        f.write(b"\\0\\0"); raise KeyboardInterrupt
    wire.send = interrupted
    try: still_open()
    except KeyboardInterrupt: pass
    wire.send = send
    assert still_open() == []
    print("OK")
""".replace('    del g, e if "e" in dir() else g\n', "    del g\n"),
    )
    assert run_py(f).stdout == "OK\n"


def test_closing_a_stream_does_not_wait_for_the_next_ping(tmp_path):
    f = remote_script(
        tmp_path / "close.py",
        """done = []
@there
def gen():
    try: yield 1
    finally: done.append(1)
if __name__ == "__main__":
    g = gen(); next(g)
    sent = []
    send = wire.send
    wire.send = lambda f, meta, *a: (sent.append(meta[0]), send(f, meta, *a))
    g.close(); g.close()
    assert sent == ["close", "ping"], sent
    print("OK")
""",
    )
    assert run_py(f).stdout == "OK\n"


def test_executables_stay_executable(tmp, tmp_path):
    (tmp_path / "x.sh").write_text("#!/bin/sh\necho hi\n")
    (tmp_path / "x.sh").chmod(0o755)
    (tmp_path / "e.py").write_text("import subprocess\nsubprocess.run(['./x.sh'], check=True)")
    p = cli("run", *tmp[0], "--include", "x.sh", HOST, "e.py", cwd=tmp_path)
    assert p.stdout == "hi\n", p.stderr


def test_stop_matches_whole_names(tmp, tmp_path):
    (tmp_path / "my b.py").write_text("import time\nprint('up', flush=True)\ntime.sleep(60)")
    cmd = [sys.executable, "-m", "funcaway", "run", *tmp[0], HOST, "my b.py"]
    p = subprocess.Popen(cmd, cwd=tmp_path, stdout=subprocess.PIPE)
    assert p.stdout and p.stdout.readline() == b"up\n"
    assert cli("stop", *tmp[0], HOST, "b.py", cwd=tmp_path).stdout == "nothing to stop\n"
    # its environment is damaged while in use: say so soon
    ssh_run(f"rm {tmp[1]}/funcaway-*/env/*/venv/pyvenv.cfg")
    (tmp_path / "c.py").write_text("")
    start = time.time()
    q = cli("run", *tmp[0], HOST, "c.py", cwd=tmp_path)
    assert "funcaway stop" in q.stderr and time.time() - start < 15, q.stderr
    assert "stopped" in cli("stop", *tmp[0], HOST, "my b.py", cwd=tmp_path).stdout
    assert p.wait(10) == 137


def test_choice_of_uv_and_directory(tmp, tmp_path):
    (tmp_path / "u.py").write_text("print('hi')")
    opt = [*OPT, "--tmp", f"{tmp[1]}/uv"]
    assert "no uv at /nope/uv" in cli("run", *opt, "--uv", "/nope/uv", HOST, "u.py", cwd=tmp_path).stderr
    assert cli("run", *opt, HOST, "u.py", cwd=tmp_path).stdout == "hi\n"  # now there is a Python to go on with
    old = f"{tmp[1]}/old-uv"
    ssh_run(f"printf '#!/bin/sh\\necho uv 0.5.0\\n' > {old}; chmod 755 {old}")
    p = cli("run", *opt, "--uv", old, "--with", "idna", HOST, "u.py", cwd=tmp_path)
    assert "too old" in p.stderr, p.stderr
    home = tmp[1].rpartition("/")[2]
    try:
        assert cli("run", *OPT, "--tmp", f"~/{home}", HOST, "u.py", cwd=tmp_path).stdout == "hi\n"
    finally:
        ssh_run(f"rm -rf ~/{home}")


def test_container_on_a_server(tmp, tmp_path):
    """Through a stand-in for podman there, which checks the container's name and runs the command."""
    ssh_run(
        f"""mkdir {tmp[1]}/bin; cat > {tmp[1]}/bin/podman; chmod 755 {tmp[1]}/bin/podman""",
        b"""#!/bin/sh
[ "$1 $2 $3 $4" = "exec -i -- my box" ] || { echo "got: $*" >&2; exit 9; }
shift 4; IN_BOX=yes exec "$@"
""",
    )
    (tmp_path / "via.py").write_text(
        f"""import os
from funcaway import podman, remote, ssh

class fake(podman):
    command = "{tmp[1]}/bin/podman"

@remote(fake("my box", via=ssh({HOST!r}, identity={KEY!r}), tmp="{tmp[1]}/via"))
def f(x):
    if x == "raise": raise ValueError("it's \\"$HOME\\"")
    return os.environ["IN_BOX"], x

if __name__ == "__main__":
    data = os.urandom(3_000_000)
    assert f(data) == ("yes", data)
    try: f("raise")
    except ValueError as e: print(e)
    print(f.stop(), f.stop())
"""
    )
    p = run_py(tmp_path / "via.py")
    assert p.stdout == 'it\'s "$HOME"\nTrue False\n', p.stderr


@pytest.mark.parametrize("hops", [1, 2])
def test_through_a_server(tmp_path, hops):
    """The server is its own gateway here. Then its connection comes from itself."""
    f = tmp_path / "jump.py"
    f.write_text(
        f"""import os
from funcaway import remote, ssh
gateway = ssh({HOST!r}, identity={KEY!r})
for _ in range({hops}):
    gateway = ssh({HOST!r}, identity={KEY!r}, port=22, via=gateway)
@remote(gateway)
def f(x):
    client, _, server, _ = os.environ["SSH_CONNECTION"].split()
    return client == server, x
if __name__ == "__main__":
    data = os.urandom(3_000_000)
    print(f(data) == (True, data))
"""
    )
    p = run_py(f)
    assert p.stdout == "True\n", p.stderr
    p = cli("ps", *OPT, "-p", "22", "--via", HOST, HOST)
    assert p.returncode == 0 and "jump.py" not in p.stdout, p.stderr


def test_function_in_a_package_that_exports_it(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/config.py").write_text("NUM = 5")
    (tmp_path / "pkg/base.py").write_text("class Point:\n    def __init__(self, x): self.x = x\n")
    (tmp_path / "pkg/__init__.py").write_text(
        f"from funcaway import remote, ssh\nthere = remote(ssh({HOST!r}, identity={KEY!r}))\n"
        "from . import config\nfrom .job import job\n@there\ndef top(): return 'top'\n"
    )
    (tmp_path / "pkg/job.py").write_text(
        "from . import there\nfrom .base import Point\nfrom .config import NUM\n"
        "@there\ndef job(p): return Point(p.x + NUM)\n"
    )
    f = tmp_path / "main.py"
    f.write_text("from pkg import job, top\nfrom pkg.base import Point\nprint(job(Point(1)).x, top())")
    assert run_py(f).stdout == "6 top\n"


def test_script_with_the_name_of_a_standard_module(tmp_path):
    f = remote_script(
        tmp_path / "queue.py",
        "import helper\n@there\ndef f():\n    code = 'import helper; print(helper.X)'\n"
        "    child = subprocess.run([sys.executable, '-c', code], capture_output=True)\n"
        "    return helper.X, int(child.stdout)\nif __name__ == '__main__': print(f())\n",
    )
    (tmp_path / "helper.py").write_text("X = 3")
    assert run_py(f).stdout == "(3, 3)\n"


def test_stop_tells_similar_names_apart(tmp_path):
    files = [tmp_path / name for name in ("a b.py", "a  b.py", "a\nb.py")]
    for f in files:
        remote_script(f, "@there\ndef f(): print('up', flush=True); time.sleep(60)\nif __name__ == '__main__': f()\n")
    ps = [subprocess.Popen([sys.executable, f], stderr=subprocess.PIPE) for f in files]
    for p in ps:
        assert p.stderr and any(line == b"up\n" for line in p.stderr)
    assert r"a\nb.py" in cli("ps", *OPT, HOST).stdout
    for i, f in enumerate(files):
        assert cli("stop", *OPT, HOST, str(f)).stdout.count("stopped") == 1
        ps[i].wait(10)
        assert all(p.poll() is None for p in ps[i + 1 :])


def test_nothing_is_kept_for_longer_than_needed(tmp_path):
    f = remote_script(
        tmp_path / "memory.py",
        """class Big:
    n = 0
    def __setstate__(self, s): Big.n += 1
    def __getstate__(self): return {"x": 1}
    def __del__(self): Big.n -= 1
@there
def gen(b): yield b
@there
def alive():  # some Pythons let a closed generator keep its arguments, so count those as well
    gc.collect()
    return Big.n + len([o for o in gc.get_objects() if type(o) is type(gen(0)) and o.__name__ == "gen"])
@there
def big(): return bytearray(60_000_000)
def held(): return int(open("/proc/self/statm").read().split()[1]) * os.sysconf("SC_PAGESIZE") // 1_000_000
if __name__ == "__main__":
    for _ in range(5):  # generators that never start
        g = gen(Big()); g.close()
        gen(Big())
    print(alive())
    g = gen(Big()); next(g); g.close(); print(alive())
    del g
    before = held()
    for get in big, lambda: big.submit().result():
        x = get(); del x
        for _ in range(50):
            gc.collect(); time.sleep(0.02)
            if held() - before < 30: break
        print(held() - before < 30)
""",
    )
    assert run_py(f).stdout == "0\n" * 2 + "True\nTrue\n"


def test_package_inside_a_namespace(tmp_path):
    """acme/ has no __init__.py, and the function is in the __init__.py of a package in it."""
    (tmp_path / "acme/tasks").mkdir(parents=True)
    (tmp_path / "acme/shared.py").write_text("VALUE = 8")
    remote_script(tmp_path / "acme/tasks/__init__.py", "from ..shared import VALUE\n@there\ndef f(): return VALUE\n")
    f = tmp_path / "main.py"
    f.write_text("from acme.tasks import f\nprint(f(), f.__module__)")
    assert run_py(f).stdout == "8 acme.tasks\n"


def test_files(tmp):
    from funcaway import remote_open, ssh

    c, data = ssh(HOST, identity=KEY), os.urandom(20_000_000)
    for name in ("a", "日本 語", "a'b$(id)\n\\c"):
        with remote_open(c, f"{tmp[1]}/{name}", "wb") as f:
            f.write(data)
        with remote_open(c, f"{tmp[1]}/{name}") as f:
            assert f.read() == data
    with pytest.raises(FileNotFoundError):
        remote_open(c, tmp[1] + "/nope")
    with pytest.raises(ConnectionError):
        remote_open(ssh("127.0.0.1", port=1), "/etc/passwd")

    # the connection breaks: an error, and the old file stays
    f: Any = remote_open(c, tmp[1] + "/a", "wb")
    with pytest.raises(ConnectionError), f:
        f.write(b"x" * 5_000_000)
        f._remote.proc.kill()
        f._remote.proc.wait()
    time.sleep(0.5)
    assert ".funcaway." not in c.run(f"ls -A {tmp[1]}")
    with remote_open(c, tmp[1] + "/a") as f:
        assert f.read(10) == data[:10]
        raw: Any = f.raw
        raw._remote.proc.kill()
        with pytest.raises(ConnectionError):
            while f.read(1 << 20):
                pass
