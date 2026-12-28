"""Editors and type checkers must see through @remote."""

import subprocess
import sys

CODE = """from concurrent.futures import Future
from funcaway import remote

@remote("host")
def f(a: int, b: str = "") -> list[int]: return [a]

x: list[int] = f(1, b="x")
y: Future[list[int]] = f.submit(1)
z: list[int] = f.local(1)
f("wrong")

@remote
def g(a: int) -> str: return ""

@remote(deps=["six"])
def h(a: int) -> str: return ""

s: str = g.on("host")(1) + h.on("host")(1)
t: Future[str] = h.on("host").submit(1)
g.on("host")("wrong")

from collections.abc import Generator
from contextlib import contextmanager

@remote
@contextmanager
def c(a: int) -> Generator[str]: yield ""

@remote(isolated=True)
@contextmanager
def d(a: int) -> Generator[str]: yield ""

async def use():
    with c.on("host")(1) as u, d.on("host")(1) as v: w: str = u + v
    async with c.on("host")(1) as u, d.on("host")(1) as v: w: str = u + v
    async with d.on("host")(1) as u: n: int = u
    async with e(1) as u, e.local(1) as v: w: str = u + v

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

@remote(deps=["six"])
@asynccontextmanager
async def e(a: int) -> AsyncGenerator[str]: yield ""

class C:
    @remote
    def m(self, a: int) -> str: return ""

m: str = C().m(1) + C().m.on("host")(1) + C.m.on("host")(C(), 1)
k: int = C().m.on("host")(1)
"""


def test_signature_is_kept(tmp_path):
    (tmp_path / "t.py").write_text(CODE)
    p = subprocess.run(
        [sys.executable, "-m", "ty", "check", "--output-format", "concise", "--python", sys.prefix, "t.py"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    errors = [line for line in p.stdout.splitlines() if line.startswith("t.py:")]
    assert [e.split(":")[1] for e in errors] == ["10", "20", "36", "51"], p.stdout + p.stderr
