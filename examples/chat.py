#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["funcaway"]
# ///
"""./chat.py --host user@gpu-server "Why is the sky blue?" """

import argparse
import functools

from funcaway import remote


@functools.cache
def model():
    from transformers import pipeline  # import heavy modules inside the function

    return pipeline("text-generation", model="Qwen/Qwen2.5-1.5B-Instruct", device_map="cuda")


@remote(deps=["transformers", "torch", "accelerate"])  # installed on the server only
def ask(prompt: str):
    from threading import Thread

    from transformers import TextIteratorStreamer

    pipe = model()
    out = TextIteratorStreamer(pipe.tokenizer, skip_prompt=True, skip_special_tokens=True, timeout=120)
    chat = [{"role": "user", "content": prompt}]
    Thread(target=pipe, args=(chat,), kwargs={"max_new_tokens": 256, "streamer": out}).start()
    yield from out  # arrives here piece by piece


if __name__ == "__main__":  # required
    p = argparse.ArgumentParser()
    p.add_argument("--host", required=True)
    p.add_argument("prompt")
    a = p.parse_args()
    for text in ask.on(a.host)(a.prompt):
        print(text, end="", flush=True)
    print()
