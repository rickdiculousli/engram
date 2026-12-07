"""Pluggable vector embedding adapters (local ONNX, optional HTTP API, or disabled)."""

from __future__ import annotations

import math
import os
import struct
from typing import Protocol

import httpx

from engram.config import EmbeddingsConfig


class Embedder(Protocol):
    @property
    def dimensions(self) -> int: ...

    @property
    def enabled(self) -> bool: ...

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec] if norm > 0 else vec


def pack_f32(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


class NullEmbedder:
    """No-op embedder when vector search is disabled (FTS5-only mode)."""

    def __init__(self, dimensions: int = 0) -> None:
        self._dimensions = dimensions

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def enabled(self) -> bool:
        return False

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[] for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        return []


class LocalOnnxEmbedder:
    """Local CPU ONNX embedder powered by fastembed; 100% private and offline after model cache."""

    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5", dimensions: int = 384) -> None:
        self.model_name = model_name
        self._dimensions = dimensions
        self._model = None

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def enabled(self) -> bool:
        return True

    def _ensure_loaded(self):
        if self._model is None:
            from fastembed import TextEmbedding

            threads = min(8, os.cpu_count() or 4)
            self._model = TextEmbedding(model_name=self.model_name, threads=threads)
        return self._model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        model = self._ensure_loaded()
        # Sort by length so short docs don't pay quadratic padding cost for long docs in the same batch
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        sorted_texts = [texts[i] for i in order]
        sorted_vecs = [_l2_normalize(v.tolist()) for v in model.embed(sorted_texts, batch_size=32)]
        out: list[list[float]] = [[] for _ in texts]
        for pos, orig_idx in enumerate(order):
            out[orig_idx] = sorted_vecs[pos]
        if out:
            self._dimensions = len(out[0])
        return out

    def embed_query(self, text: str) -> list[float]:
        model = self._ensure_loaded()
        vec = next(iter(model.query_embed([text])))
        normed = _l2_normalize(vec.tolist())
        self._dimensions = len(normed)
        return normed


class ApiEmbedder:
    """OpenAI-compatible HTTP embeddings adapter for remote embedding endpoints."""

    def __init__(self, api_url: str, model: str, dimensions: int = 384, api_key_env: str | None = None) -> None:
        self.api_url = api_url
        self.model = model
        self._dimensions = dimensions
        self.api_key_env = api_key_env

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def enabled(self) -> bool:
        return True

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key_env:
            token = os.environ.get(self.api_key_env, "")
            if token:
                headers["Authorization"] = f"Bearer {token}"
        return headers

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        with httpx.Client(timeout=60.0) as client:
            resp = client.post(
                self.api_url,
                headers=self._headers(),
                json={"model": self.model, "input": texts},
            )
            resp.raise_for_status()
            payload = resp.json()
        items = sorted(payload["data"], key=lambda x: x["index"])
        out = [_l2_normalize([float(x) for x in item["embedding"]]) for item in items]
        if out:
            self._dimensions = len(out[0])
        return out

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


def make_embedder(cfg: EmbeddingsConfig) -> Embedder:
    if cfg.mode == "off":
        return NullEmbedder(dimensions=0)
    if cfg.mode == "api":
        if not cfg.api_url:
            raise ValueError("embeddings.api_url is required when embeddings.mode = 'api'")
        return ApiEmbedder(
            api_url=cfg.api_url,
            model=cfg.model,
            dimensions=cfg.dimensions,
            api_key_env=cfg.api_key_env,
        )
    return LocalOnnxEmbedder(model_name=cfg.model, dimensions=cfg.dimensions)
