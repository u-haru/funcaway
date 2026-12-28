#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["funcaway", "tempd"]
# ///
"""Keep the model loaded on the server between runs.

./chat_tempd.py --host user@gpu-server "Why is the sky blue?"
./chat_tempd.py --host user@gpu-server --stop  # free the GPU
"""

import argparse
import functools

from tempd import tempd

from funcaway import remote


@functools.cache
def model():
    from transformers import pipeline  # import heavy modules inside the function

    return pipeline("text-generation", model="Qwen/Qwen2.5-1.5B-Instruct", device_map="cuda")


@remote(deps=["transformers", "torch", "accelerate"])  # installed on the server only
@tempd(idle=300)  # below @remote, so the daemon runs on the server; exit after 5 min without calls
def ask(prompt: str) -> str:
    out = model()([{"role": "user", "content": prompt}], max_new_tokens=256)
    return out[0]["generated_text"][-1]["content"]


if __name__ == "__main__":  # required
    p = argparse.ArgumentParser()
    p.add_argument("--host", required=True)
    what = p.add_mutually_exclusive_group(required=True)
    what.add_argument("--stop", action="store_true")
    what.add_argument("prompt", nargs="?")
    a = p.parse_args()
    there = ask.on(a.host)
    if a.stop:
        print("stopped" if there.stop() else "not running")
    else:
        print(there(a.prompt))
