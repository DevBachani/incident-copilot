"""Local CPU embeddings via fastembed (ONNX) — no PyTorch, no GPU, no API calls.

A text embedding is a fixed-length vector that places similar meanings near each other,
so "payment returns 500s" and "payment error rate high" land close together.
"""

from __future__ import annotations

from functools import lru_cache

from fastembed import TextEmbedding

MODEL_NAME = "BAAI/bge-small-en-v1.5"
EMBED_DIM = 384  # this model's vector size


@lru_cache(maxsize=1)
def _embedder() -> TextEmbedding:
    # First call downloads the small model (~130 MB) once, then caches it.
    return TextEmbedding(model_name=MODEL_NAME)


def embed(texts: list[str]) -> list[list[float]]:
    return [list(map(float, v)) for v in _embedder().embed(texts)]


def embed_one(text: str) -> list[float]:
    return embed([text])[0]
