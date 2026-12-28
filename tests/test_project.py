"""What gets sent and which environment is asked for. No server needed."""

import functools
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from funcaway import remote
from funcaway.project import bundle, script_block


def write(d, **files):
    for name, text in files.items():
        f = d / name.replace("__S", "/").replace("_py", ".py").replace("_toml", ".toml")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)


def sent(b):
    return {n for n in b.src if not n.startswith(".funcaway/")}


def test_script_sends_only_imported_files(tmp_path):
    (tmp_path / "pkg").mkdir()
    for n, t in {
        "a.py": "import pkg.x, os\nfrom b import y",
        "b.py": "import a",
        "secret.py": "",
        "note.txt": "",
        "pkg/__init__.py": "",
        "pkg/x.py": "from . import z",
        "pkg/z.py": "",
        "pkg/unused.py": "",
    }.items():
        (tmp_path / n).write_text(t)
    assert sent(bundle(tmp_path / "a.py")) == {"a.py", "b.py", "pkg/__init__.py", "pkg/x.py", "pkg/z.py"}
    assert "note.txt" in sent(bundle(tmp_path / "a.py", include=["*.txt"]))
    with pytest.raises(FileNotFoundError):
        bundle(tmp_path / "a.py", include=["*.nope"])


def test_script_metadata_loses_funcaway_and_gains_deps(tmp_path):
    f = tmp_path / "a.py"
    f.write_text(
        '# /// script\n# requires-python = ">=3.11"\n# dependencies = ["funcaway", "torch==2.10.0"]\n#\n'
        '# [tool.uv.sources]\n# funcaway = { path = "x" }\n'
        '# irodori-tts = { git = "https://e.x/y", rev = "1" }\n# ///\n'
    )
    b = bundle(f, deps=["numpy<3"])
    out = tmp_path / "out.py"
    out.write_bytes(b.spec["_funcaway_env.py"])
    meta = script_block(out)
    assert meta
    assert meta["dependencies"] == ["numpy<3", "torch==2.10.0"]
    assert meta["tool"]["uv"]["sources"] == {"irodori-tts": {"git": "https://e.x/y", "rev": "1"}}
    f.write_text(f.read_text() + "x = 1\n")
    assert bundle(f, deps=["numpy<3"]).env_id == b.env_id  # editing code keeps the environment
    assert bundle(f, deps=["numpy<3"]).src_id != b.src_id


def test_project(tmp_path):
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text('[project]\nname="app"\nversion="1"\ndependencies=["funcaway", "six"]\n')
    (tmp_path / "src/app/__init__.py").write_text("")
    (tmp_path / "src/app/job.py").write_text("from app.util import u")
    (tmp_path / "src/app/util.py").write_text("u = 1")
    b = bundle(tmp_path / "src/app/job.py", groups=["gpu"])
    assert b.module == "app.job" and "--frozen" not in b.sync and "--group=gpu" in b.sync
    assert sent(b) == {"src/app/__init__.py", "src/app/job.py", "src/app/util.py"}
    assert tomllib.loads(b.spec["pyproject.toml"].decode())["project"]["dependencies"] == ["six"]
    (tmp_path / "uv.lock").write_text("version = 1")
    assert "--frozen" in bundle(tmp_path / "src/app/job.py").sync
    with pytest.raises(ValueError):
        bundle(tmp_path / "src/app/job.py", deps=["x"])


def test_login_shell_sees_no_special_characters():
    from funcaway import ssh

    command = ssh("h").argv("echo 'it\\'\"$x\"!\n`id`'")[-1]
    head, tail = """exec sh -c 'eval "$(echo """, """ | base64 -d)"'"""
    assert command.startswith(head) and command.endswith(tail)
    assert re.fullmatch(r"[A-Za-z0-9+/=]+", command[len(head) : -len(tail)])


@pytest.mark.parametrize("init", [True, False])
@pytest.mark.parametrize("block", ["", "# /// script\n# dependencies = []\n# ///\n"])
def test_relative_imports(tmp_path, init, block):
    (tmp_path / "app/hoge").mkdir(parents=True)
    (tmp_path / "app/hoge/fuga.py").write_text("")
    (tmp_path / "app/main.py").write_text(block + "from .hoge import fuga")
    if init:
        (tmp_path / "app/__init__.py").write_text("")
    b = bundle(tmp_path / "app/main.py", name="app.main")
    assert b.module == "app.main" and b.base == tmp_path
    assert {"app/main.py", "app/hoge/fuga.py"} <= sent(b)


PKG = (
    '[project]\nname = "{0}"\nversion = "0.1"\ndependencies = [{1}]\n'
    '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
)


def local_packages(d):
    """app/a.py -> lib one (relative) -> lib two (absolute path), in a directory named like one of ours on the server"""
    for n, deps in ("one", '"two", "six"'), ("two", ""):
        write(
            d,
            **{
                f"tmp/{n}/pyproject.toml": PKG.format(n, deps),
                f"tmp/{n}/src/{n}/__init__.py": "V = 1\n",
                f"tmp/{n}/.venv/x": "",
                f"tmp/{n}/.env": "secret",
            },
        )
    with (d / "tmp/one/pyproject.toml").open("a") as f:
        f.write(f'[tool.uv.sources]\ntwo = {{ path = "{d.as_posix()}/tmp/two" }}\n')
    write(
        d,
        **{
            "my app/a.py": '# /// script\n# requires-python = ">=3.11"\n# dependencies = ["one"]\n# [tool.uv.sources]\n'
            '# one = { path = "../tmp/one", editable = true }\n# ///\n'
        },
    )
    return d / "my app/a.py"


def test_local_packages(tmp_path):
    f = local_packages(tmp_path)
    b = bundle(f)
    assert set(b.spec) == {
        "my app/_funcaway_env.py",
        *(f"tmp/{n}/{x}" for n in ("one", "two") for x in ("pyproject.toml", f"src/{n}/__init__.py")),
    }
    assert 'path = "../two"' in b.spec["tmp/one/pyproject.toml"].decode()
    f.write_text(f.read_text() + "x = 1\n")
    assert bundle(f).env_id == b.env_id
    (tmp_path / "tmp/two/src/two/__init__.py").write_text("V = 2\n")
    assert bundle(f).env_id != b.env_id
    f.write_text(f.read_text().replace("tmp/one", "tmp/none"))
    with pytest.raises(FileNotFoundError, match="none"):
        bundle(f)


def test_local_packages_never_point_at_the_server(tmp_path):
    f = local_packages(tmp_path)
    text, one = f.read_text(), tmp_path / "tmp/one"
    (f.parent / "link").symlink_to(Path("../tmp/two"), target_is_directory=True)
    f.write_text(text.replace("../tmp/one", "link"))
    assert "my app/link/src/two/__init__.py" in bundle(f).spec or "link/src/two/__init__.py" in bundle(f).spec

    f.write_text(text.replace('["one"]', f'["one @ file://{one.as_posix()}"]'))
    with pytest.raises(ValueError, match="on this machine"):
        bundle(f)
    f.write_text(
        text.replace("[tool.uv.sources]", f'[tool.uv]\n# find-links = ["{one.as_posix()}"]\n# [tool.uv.sources]')
    )
    with pytest.raises(ValueError, match="on this machine"):
        bundle(f)

    f.write_text(text)
    project = one / "pyproject.toml"
    two = (tmp_path / "tmp/two").as_posix()
    assert two in project.read_text()
    project.write_text(project.read_text().replace(two, f"\\u{ord(two[0]):04x}" + two[1:]))
    with pytest.raises(ValueError, match="does not lead to a copy"):
        bundle(f)


def test_stacked_remotes_are_refused():
    def outer(f):
        return functools.wraps(f)(lambda: f())

    def f(): ...

    f.__qualname__ = "f"
    inner = remote("b")(f)
    for g in (inner, outer(inner)):
        with pytest.raises(TypeError, match="via="):
            remote("a")(g)


def test_scripts_share_environments(tmp_path):
    def env(listed, tool="", **k):
        f = tmp_path / "a.py"
        f.write_text(f"# /// script\n# requires-python = '>=3.12'\n# dependencies = {listed}\n{tool}# ///\n")
        return bundle(f, **k).env_id

    first = env(["numpy>=2", "six; python_version > '3'"])
    assert first == env(["six ;python_version  > '3'", "funcaway", "numpy >= 2"])
    assert first == env(["six; python_version > '3'"], tool="# [tool.ruff]\n# line-length = 9\n", deps=["numpy>=2"])
    others = [
        env(["numpy>=2.0", "six; python_version > '3'"]),
        env(["numpy>=2", "six"]),
        env(["numpy>=2", "six; python_version > '3'"], python="3.13"),
        env(["numpy>=2", "six; python_version > '3'"], tool="# [tool.uv]\n# prerelease = 'allow'\n"),
    ]
    assert len({first, *others}) == 5


@pytest.mark.parametrize("locked", [False, True])
def test_projects_share_environments(tmp_path, locked):
    text = """[project]
name = "app"
version = "1"
requires-python = ">=3.12"
dependencies = ["six"]
[dependency-groups]
a = ["idna"]
b = ["iniconfig"]
"""
    (tmp_path / "a.py").write_text("")

    def env(text, **k):
        (tmp_path / "pyproject.toml").write_text(text)
        if locked:
            subprocess.run(["uv", "lock", "-q"], cwd=tmp_path, check=True)
        return bundle(tmp_path / "a.py", **k).env_id

    first = env(text, groups=["a", "b"])
    cosmetic = text.replace('"1"', '"2"\ndescription = "x"') + "[tool.ruff]\nline-length = 9\n"
    assert first == env(cosmetic, groups=["b", "a"])
    assert first != env(text, groups=["a"])
    assert first != env(text.replace('"six"', '"six<1.17"'), groups=["a", "b"])


def test_definition_suits_the_server(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("# /// script\n# dependencies = ['six']\n# ///\n")
    assert 'requires-python = ">=3.11"' in bundle(f).spec["_funcaway_env.py"].decode().replace(
        '"requires-python"', "requires-python"
    )
    f.write_text("")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "app"\ndescription = "Fast 🚀 app"\ndynamic = ["version"]\nrequires-python = ">=3.9"\n'
        'dependencies = ["six"]\n[tool.uv]\nrequired-version = "==0.1"\nenvironments = ["sys_platform != \'🚀\'"]\n',
        encoding="utf-8",
    )
    meta = tomllib.loads(bundle(f).spec["pyproject.toml"].decode())
    assert meta["project"]["version"] == "0" and meta["project"]["requires-python"] == ">=3.9,>=3.11"
    assert (
        meta["tool"]["uv"]["environments"] == ["sys_platform != '🚀'"] and "required-version" not in meta["tool"]["uv"]
    )
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "app"\nversion = "1"\ndynamic = ["dependencies"]\n')
    with pytest.raises(ValueError, match="uv lock"):
        bundle(f)


def test_files_that_only_look_imported(tmp_path):
    """scripts/a.py imports the standard library and pytest, not what lies in the project's root."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "app"\nversion = "1"\n')
    for n in "random", "pytest", "mine":
        (tmp_path / f"{n}.py").write_text("")
    f = tmp_path / "scripts/a.py"
    f.write_text("import random, pytest, mine")
    assert sent(bundle(f)) == {"scripts/a.py", "mine.py"}
    with pytest.raises(ValueError, match="inside"):
        bundle(f, include=["../x"])


@pytest.mark.parametrize("git", [False, True])
def test_env_files_are_not_sent(tmp_path, git):
    f = local_packages(tmp_path)
    if git:
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    assert not [n for n in bundle(f).spec if ".env" in n.rpartition("/")[2] and "_env.py" not in n]


def test_parent_project_as_dependency(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "app"\nversion = "1"\n')
    (tmp_path / "app.py").write_text("")
    for where, path in ("examples/a.py", ".."), ("a.py", "."):
        f = tmp_path / where
        f.parent.mkdir(exist_ok=True)
        f.write_text(
            f"# /// script\n# dependencies = ['app']\n# [tool.uv.sources]\n# app = {{ path = '{path}' }}\n# ///\n"
        )
        assert {"pyproject.toml", "app.py"} <= {*bundle(f).spec}


def test_what_the_parent_package_imports(tmp_path):
    for name, code in (
        ("__init__", "from . import config"),
        ("config", "from .deep import x"),
        ("deep", ""),
        ("job", ""),
    ):
        (tmp_path / "pkg").mkdir(exist_ok=True)
        (tmp_path / f"pkg/{name}.py").write_text(code)
    b = bundle(tmp_path / "pkg/job.py")
    assert sent(b) == {f"pkg/{n}.py" for n in ("__init__", "config", "deep", "job")} and b.module == "pkg.job"
    assert bundle(tmp_path / "pkg/__init__.py").module == "pkg"


def isolated(tmp_path, code):
    f = tmp_path / "iso.py"
    f.write_text("from funcaway import remote\nimport os\nOUT = 1\n" + code, encoding="utf-8")
    names: dict = {"__name__": "iso"}
    exec(compile(f.read_text(encoding="utf-8"), str(f), "exec"), names)
    return names["f"]._target.bundle(None)


def test_isolated_sends_only_the_function(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "1"\ndependencies = ["numpy"]\n')
    code = (
        'KEY = "secret"\n@remote(isolated=True, env={"K": KEY}, deps=["six"])  # secret\n'
        "def f(x: OUT = 'é'): return [f, x, __file__]  # secret\nafter = KEY\n"
    )
    b = isolated(tmp_path, code)
    assert sent(b) == {"iso.py"} and b.path == [".funcaway"]
    source = b.src["iso.py"].decode()
    assert "secret" not in source and "KEY" not in source and "OUT = 1" not in source
    assert source.splitlines()[5].startswith("def f(")  # tracebacks show the right line
    assert b"six" in b.spec["_funcaway_env.py"] and b"numpy" not in b.spec["_funcaway_env.py"]


@pytest.mark.parametrize(
    "body",
    [
        "    import os\n    return os.sep",
        "    global n\n    n = 1\n    return n",
        "    class A:\n        x = 1\n        y = x\n    return [A.y for _ in range(3) if A]",
        "    x = 1\n    def g(): return x + len('')\n    return g()",
        '    return """\nOUT"""',
    ],
)
def test_isolated_accepts_what_is_complete(tmp_path, body):
    b = isolated(tmp_path, f"@remote(isolated=True)\ndef f():\n{body}\n")
    names: dict = {"__name__": "there"}
    exec(b.src["iso.py"], names)
    names["f"]()
    indented = body.replace("\n    ", "\n        ").replace("    ", "        ", 1)
    b = isolated(tmp_path, f"if True:\n    @remote(isolated=True)\n    def f():\n{indented}\n")
    exec(b.src["iso.py"], names)
    names["f"]()


@pytest.mark.parametrize(
    "code, error",
    [
        ("def f(): return os.sep", "uses os from outside"),
        ("def f(x=OUT): pass", "uses OUT from outside"),
        ("def f():\n    def g(): return [OUT for _ in os.sep]\n    return g", "uses OUT, os from outside"),
        ("def f():\n    class A:\n        x = OUT", "uses OUT from outside"),
        ("@__import__('functools').cache\ndef f(): pass", "sends no decorators"),
    ],
)
def test_isolated_refuses_what_is_not(tmp_path, code, error):
    with pytest.raises(TypeError, match=error):
        isolated(tmp_path, f"@remote(isolated=True)\n{code}\n")
    with pytest.raises(ValueError, match="groups="):
        isolated(tmp_path, "@remote(isolated=True, groups=['x'])\ndef f(): pass\n")


def test_isolated_context_manager(tmp_path):
    code = "import contextlib\n@remote(isolated=True)\n@contextlib.contextmanager\ndef f(): yield 1\n"
    assert "contextlib" not in isolated(tmp_path, code).src["iso.py"].decode()


def test_context_manager_does_nothing_when_called():
    from contextlib import contextmanager

    @contextmanager
    def f():
        yield

    f.__qualname__ = "f"
    c = remote("no-such-host.invalid")(f)
    c()
    with pytest.raises(TypeError, match="async with"):
        c.submit()


@pytest.mark.parametrize(
    "code, error",
    [
        ("from math import fsum as sum\nBODY    return sum([])", "uses sum from outside"),
        ("BODY    return sum([])\ndef sum(x): pass", "uses sum from outside"),  # defined later
        ("__version__ = '1'\nBODY    return __version__", "uses __version__ from outside"),
        ("BODY    return __version__", "uses __version__ from outside"),
        ("BODY    return __doc__", "uses __doc__ from outside"),
        ("n = 0\nBODY    global n\n    n += 1", "uses n from outside"),
        ("from math import prod as sum\nBODY    class A:\n        sum = sum([2, 3])", "uses sum from outside"),
        ("n = 0\nBODY    class A:\n        if f: n = 1\n        m = n", "uses n from outside"),
        ("n = 0\nBODY    class A:\n        try: n = f.x\n        except Exception: pass\n        m = n", "uses n from"),
        ("n = 0\nBODY    class A:\n        n = 1\n        del n\n        m = n", "uses n from outside"),
    ],
)
def test_isolated_refuses_names_with_another_meaning_there(tmp_path, code, error):
    with pytest.raises(TypeError, match=error):
        isolated(tmp_path, code.replace("BODY", "@remote(isolated=True)\ndef f():\n"))


def test_isolated_accepts_builtins_and_module_names(tmp_path):
    body = "    class A:\n        x: int = 1\n    return sum([A.x]), __name__, __file__, f, input"
    isolated(tmp_path, f"input = input\n@remote(isolated=True)\ndef f():\n{body}\n")
    body = "    class A:\n        n = 1\n        m = n\n        sum = sum([m])\n        if m: k = 1\n        j = k"
    isolated(tmp_path, f"n = 0\n@remote(isolated=True)\ndef f():\n{body}\n")


def test_plain_async_functions_are_refused():
    async def f():
        yield

    with pytest.raises(TypeError, match="asynccontextmanager"):
        remote("host")(f)


@remote
def here(x):
    return x


class Thing:
    @remote("host")
    def method(self, x) -> tuple:
        """Doc."""
        return self, x


def test_what_on_returns_can_be_pickled():
    import inspect
    import pickle

    f = pickle.loads(pickle.dumps(here.on("other")))
    assert f._made == (type(here).on, (here, "other")) and f.local(1) == 1
    assert pickle.loads(pickle.dumps(here)) is here
    m = pickle.loads(pickle.dumps(Thing().method.on("other")))
    thing, x = m.local(3)
    assert isinstance(thing, Thing) and x == 3 and m._target.connection.name == "other"
    assert [*inspect.signature(m).parameters] == ["x"] and m.__doc__ == "Doc."
    assert Thing.method.local(thing, 2) == (thing, 2)


@pytest.mark.parametrize("kind", ["contextmanager", "asynccontextmanager"])
def test_context_manager_used_locally(kind):
    """It is what it would be without @remote, but both `with` and `async with` work."""
    import asyncio
    import contextlib

    log = []
    code = """
@remote
@DECORATOR
DEF f():
    try: yield 1
    except KeyError as e: log.append(e)
    finally: log.append("done")
""".replace("DECORATOR", kind).replace("DEF", "async def" if kind[0] == "a" else "def")
    names: dict = {"remote": remote, "log": log, kind: getattr(contextlib, kind), "__name__": __name__}
    exec(compile(code, __file__, "exec"), names)
    f, error = names["f"], KeyError("x")
    with f.local() as x:
        assert x == 1
    with f.local():
        raise error

    async def main():
        async with f.local() as x:
            assert x == 1
        async with f.local():
            raise error

    asyncio.run(main())
    assert log == ["done", error, "done"] * 2


def test_steps_run_in_one_task():
    import asyncio

    from funcaway import aio

    async def fails():
        await asyncio.sleep(0.05)
        raise KeyError("background")

    async def group(job):
        async with asyncio.timeout(5), asyncio.TaskGroup() as g:
            task = g.create_task(job)
            yield asyncio.current_task()
            yield asyncio.current_task()
            await task

    g = aio.steps(group(asyncio.sleep(0)))
    assert next(g) is next(g) and list(g) == []
    g = aio.steps(group(fails()))
    next(g)
    import time

    time.sleep(0.2)  # it fails while the generator waits
    with pytest.raises(BaseExceptionGroup) as e:
        next(g)
    assert "background" in str(e.value.exceptions)


LOCAL = """
import asyncio, contextvars, os, sys, time
from contextlib import asynccontextmanager, contextmanager
from funcaway import remote
var = contextvars.ContextVar("var", default="outside")

@remote
@asynccontextmanager
async def inner():
    yield 42

@remote
@asynccontextmanager
async def outer():
    with inner.local() as x: yield x + 1

@remote
@contextmanager
def sets():
    token = var.set("inside")
    try: yield
    finally: var.reset(token)

async def main():
    async with sets.local(): assert var.get() == "inside"
    assert var.get() == "outside"

@remote
@asynccontextmanager
async def exits():
    async def leave(): sys.exit(3)
    task = asyncio.create_task(leave())
    yield 1
    await asyncio.sleep(10)

with outer.local() as x: assert x == 43
asyncio.run(main())
try:
    with exits.local(): time.sleep(0.1)
except BaseException as e: print("ended", type(e).__name__)
if not hasattr(os, 'fork'): sys.exit()  # Windows
with inner.local():
    if not (pid := os.fork()):
        with inner.local() as x: assert x == 42
if pid == 0: os._exit(5)  # got out of the parent's block too
assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 5
"""


def test_local_context_managers_do_not_hang(tmp_path):
    (tmp_path / "a.py").write_text(LOCAL)
    p = subprocess.run([sys.executable, "a.py"], cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert p.returncode == 0 and "ended" in p.stdout, p.stdout + p.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows has backslashes in paths")
def test_backslashes_do_not_reach_the_server(tmp_path):
    f = local_packages(tmp_path)
    f.write_text(f.read_text().replace('"../tmp/one"', "'..\\tmp\\one'"))
    project = tmp_path / "tmp/one/pyproject.toml"
    two = tmp_path / "tmp/two"
    project.write_text(project.read_text().replace(f'"{two.as_posix()}"', f"'{two}'"))
    b = bundle(f)
    assert '"../tmp/one"' in b.spec["my app/_funcaway_env.py"].decode()
    assert 'path = "../two"' in b.spec["tmp/one/pyproject.toml"].decode()
