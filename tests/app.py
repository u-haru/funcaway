# /// script
# requires-python = ">=3.11,<3.13"
# dependencies = ["numpy", "funcaway"]
# [tool.uv.sources]
# funcaway = { path = "..", editable = true }
# ///
"""Runs on this machine and calls functions on the server. Asserts as it goes."""

import dataclasses
import functools
import os
import sys
import time

import helper
import numpy as np

from funcaway import RemoteError, module, remote, ssh

box = os.environ.get("FUNCAWAY_TEST_TARGET") or ssh(
    os.environ.get("FUNCAWAY_TEST_HOST", ""), identity=os.environ.get("FUNCAWAY_TEST_IDENTITY")
)


@dataclasses.dataclass
class Point:
    x: int
    y: np.ndarray


class Boom(Exception):
    pass


@functools.cache
def model():
    time.sleep(1)
    return os.getpid()


@remote(box, env={"FLAG": "on"}, include=["data/*.txt"])
def where():
    return "FUNCAWAY_WORKER" in os.environ, sys.version_info[:2], os.environ["FLAG"], open("data/a.txt").read()


@remote(box)
def pid():
    return model()


@remote(box)
def double(p: Point) -> Point:
    assert isinstance(p, Point)
    return Point(helper.double(p.x), p.y * 2)


@remote(box)
def echo(a):
    return a


@remote(box)
def fail():
    raise Boom("no")


@remote(box)
def count(n):
    try:
        for i in range(n):
            print("item", i)
            yield i
    finally:
        open(f"/tmp/funcaway-closed-{os.getpid()}", "w").close()


@remote(box)
def closed():
    f = f"/tmp/funcaway-closed-{os.getpid()}"
    r = os.path.exists(f)
    if r:
        os.unlink(f)
    return r


@remote(box)
def unpicklable():
    return lambda: 1


@remote(box)
def die():
    os._exit(3)


def raises(kind, f, *a):
    try:
        f(*a)
    except kind as e:
        return e
    raise AssertionError(f"{f} did not raise {kind}")


if __name__ == "__main__":
    there, ver, flag, text = where()
    # either is right: uv may prefer one that another test had it install
    assert there and ver in ((3, 11), (3, 12)) and flag == "on" and text == "hello\n", (there, ver, flag, text)
    first = pid()
    t = time.perf_counter()
    assert pid() == first
    assert time.perf_counter() - t < 0.5
    p = double(Point(2, np.arange(3)))
    assert type(p) is Point and p.x == 4 and p.y.tolist() == [0, 2, 4]
    a = np.random.default_rng(0).random(4_000_000)
    t = time.perf_counter()
    b = echo(a)
    print(f"64MB round trip {time.perf_counter() - t:.2f}s")
    assert (a == b).all() and b.flags.writeable
    t = time.perf_counter()
    [echo(1) for _ in range(100)]
    print(f"call {(time.perf_counter() - t) * 10:.2f}ms")
    e = raises(Boom, fail)
    assert isinstance(e.__cause__, RemoteError) and __file__ in str(e.__cause__), str(e.__cause__)
    assert list(count(3)) == [0, 1, 2] and closed()
    next(iter(count(10**9)))  # abandoned halfway
    import gc

    gc.collect()
    assert closed()
    raises(Exception, unpicklable)
    assert echo(1) == 1
    assert [f.result() for f in [echo.submit(i) for i in range(5)]] == list(range(5))
    assert echo.local(5) == 5
    raises(ConnectionError, die)
    assert pid() != first
    m = module(box, "helper")
    assert m.double(4) == 8
    n = module(box, "numpy")
    assert n.linalg.norm([3, 4]) == 5
    print("OK")
