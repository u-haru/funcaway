#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["funcaway"]
# [tool.uv.sources]
# funcaway = { path = "..", editable = true }
# ///
"""./chat.py "Why is the sky blue?" """

import functools
import sys

from funcaway import remote


@functools.cache
def model():
    from transformers import pipeline  # import heavy modules inside the function

    return pipeline("text-generation", model="Qwen/Qwen2.5-1.5B-Instruct", device_map="cuda")


@remote("gpu-server", deps=["transformers", "torch", "accelerate"])  # installed on the server only
def ask(prompt: str):
    from threading import Thread

    from transformers import TextIteratorStreamer

    pipe = model()
    out = TextIteratorStreamer(pipe.tokenizer, skip_prompt=True, skip_special_tokens=True, timeout=120)
    chat = [{"role": "user", "content": prompt}]
    Thread(target=pipe, args=(chat,), kwargs={"max_new_tokens": 256, "streamer": out}).start()
    yield from out  # arrives here piece by piece


if __name__ == "__main__":  # required
    for text in ask(sys.argv[1]):
        print(text, end="", flush=True)
    print()
