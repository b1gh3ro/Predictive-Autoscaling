"""Prompts with an exact number of tokens.

A trace says "this request had 812 input tokens". To reproduce its cost we
need a prompt that the model's tokenizer turns into exactly 812 tokens. Words
and tokens don't map 1:1 (a rare word can be several tokens), so we build text
from random common words and then check and trim it with the server's own
tokenizer.

Every prompt starts with a unique, random sequence of words, so no two prompts
share a prefix. That matters once prefix caching is on (vLLM enables it by
default): repeated prompts would hit the cache and look unrealistically cheap.
Caveat: the capacity profiler and the session check prepare a fixed number
of prompts and cycle through them if a step needs more (loadgen.closed_loop),
so long steps do repeat prompts. Harmless with llama.cpp's prompt cache off;
on vLLM, generate enough prompts or turn prefix caching off for those steps.
"""

from __future__ import annotations

import random

import httpx

from pas.backends.base import ModelServerBackend
from pas.util import PasError

# Common English words; for Qwen's tokenizer each is one token when preceded by a space.
WORDS = (  # noqa: SIM905 -- one readable string beats a 120-item list literal
    "time year people way day man thing woman life child world school state family student group country "
    "problem hand part place case week company system program question work government number night point "
    "home water room mother area money story fact month lot right study book eye job word business issue "
    "side kind head house service friend father power hour game line end member law car city community name "
    "president team minute idea kid body information back parent face others level office door health person "
    "art war history party result change morning reason research girl guy moment air teacher force education"
).split()


class PromptFactory:
    """Builds unique prompts of exact token lengths, asking the server's tokenizer to check each one."""

    def __init__(self, base_url: str, backend: ModelServerBackend, seed: int):
        self.base_url = base_url
        self.backend = backend
        self.rng = random.Random(seed)   # seeded: the same seed gives the same prompts (reproducible)
        self._cache: dict[str, int] = {}

    def _count(self, client: httpx.Client, text: str) -> int:
        if text not in self._cache:
            path, body = self.backend.tokenize_request(text)
            r = client.post(self.base_url + path, json=body, timeout=30)
            r.raise_for_status()
            self._cache[text] = self.backend.token_count(r.json())
        return self._cache[text]

    def _make(self, client: httpx.Client, n_tokens: int) -> str:
        words = [self.rng.choice(WORDS) for _ in range(n_tokens)]   # ~1 token per word: a close first guess
        n = self._count(client, " ".join(words))
        # Fix the length one word at a time. Each step changes the count by about
        # one token, so this takes a few steps; random new words keep it from
        # oscillating, and the bound turns a tokenizer surprise into a clear error.
        for _ in range(4 * n_tokens + 50):
            if n == n_tokens:
                return " ".join(words)
            if n > n_tokens:
                words.pop()
            else:
                words.append(self.rng.choice(WORDS))
            n = self._count(client, " ".join(words))
        if n == n_tokens:
            return " ".join(words)
        raise PasError(f"could not build a prompt of exactly {n_tokens} tokens (stuck at {n})")

    def make_each(self, lengths: list[int]) -> list[str]:
        """One unique prompt per requested length, in order (one HTTP connection for all of them).

        Built once, before a measurement, so building them isn't timed.
        """
        with httpx.Client() as client:
            return [self._make(client, n) for n in lengths]

    def make_many(self, n_tokens: int, count: int) -> list[str]:
        """`count` distinct prompts of n_tokens each."""
        return self.make_each([n_tokens] * count)

    def make(self, n_tokens: int) -> str:
        """One unique prompt of exactly n_tokens tokens."""
        return self.make_each([n_tokens])[0]
