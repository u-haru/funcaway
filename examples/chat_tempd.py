#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["funcaway", "tempd"]
# [tool.uv.sources]
# funcaway = { path = "..", editable = true }
# ///
"""Keep the model loaded on the server between runs.

./chat_tempd.py "Why is the sky blue?"
./chat_tempd.py --stop  # free the GPU
"""

import functools
import sys

from tempd import tempd

from funcaway import remote


@functools.cache
def model():
    from transformers import pipeline  # import heavy modules inside the function

    return pipeline("text-generation", model="Qwen/Qwen2.5-1.5B-Instruct", device_map="cuda")


@remote("gpu-server", deps=["transformers", "torch", "accelerate"])  # installed on the server only
@tempd(idle=300)  # below @remote, so the daemon runs on the server; exit after 5 min without calls
def ask(prompt: str) -> str:
    out = model()([{"role": "user", "content": prompt}], max_new_tokens=256)
    return out[0]["generated_text"][-1]["content"]


if __name__ == "__main__":  # required
    if sys.argv[1] == "--stop":
        print("stopped" if ask.stop() else "not running")
    else:
        print(ask(sys.argv[1]))
